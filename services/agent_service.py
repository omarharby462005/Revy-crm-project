from hashlib import sha256
from json import JSONDecodeError
import logging
from secrets import token_hex

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, OperationalError, SQLAlchemyError

from extensions import db
from models import AgentReceipt, Booking
from models.base import utc_storage_now
from services.agent_conversation import phone_history, reconcile
from services.agent_identity import IdentityError, resolve_identity, verify_identity
from services.agent_files import file_path, release_receipt, store_file
from services.agent_media import attach_media
from services.agent_payload import InvalidPlatform, conversation_key, exchange_identity, identity, media_identity, parse_booking, parse_context, parse_customer, parse_exchange
from services.booking_service import BookingOwnerError, ingest_ai_booking
from services.lead_service import LeadChangeError
from utils.trace_logger import event, exception_event, set_stage


ERRORS = {
    "invalid_attachment": (422, "An attachment was malformed, over limit, or unsupported."),
    "attachment_storage_unavailable": (503, "An attachment could not be saved. Reprocess after checking private storage."),
    "receipt_file_missing": (503, "The private receipt file is missing or unreadable. Check the volume or restore it."),
    "identity_unverified": (409, "Verify this conversation belongs to the existing customer before reprocessing."),
    "identity_conflict": (409, "The supplied identity or phone is already linked to another customer."),
    "phone_change_unverified": (409, "The snapshot does not establish a fresh phone change. The current number was kept."),
    "invalid_request": (400, "The customer request is invalid."),
    "invalid_conversation": (422, "Some conversation entries are invalid."),
    "conversation_conflict": (409, "A supplied reply conflicts with an accepted reply."),
    "invalid_booking": (422, "The booking fields or Cairo appointment are invalid."),
    "booking_owner_attention": (409, "Administrator ownership correction is required before retrying."),
    "booking_failed": (503, "Booking processing is temporarily unavailable."),
    "processing_failed": (503, "Processing is temporarily unavailable."),
}

ERROR_CATEGORIES = {
    "invalid_attachment": "PAYLOAD_VALIDATION",
    "attachment_storage_unavailable": "STORAGE_ERROR",
    "receipt_file_missing": "STORAGE_ERROR",
    "identity_unverified": "IDENTITY_CONFLICT",
    "identity_conflict": "IDENTITY_CONFLICT",
    "phone_change_unverified": "IDENTITY_CONFLICT",
    "invalid_request": "PAYLOAD_VALIDATION",
    "invalid_conversation": "PAYLOAD_VALIDATION",
    "conversation_conflict": "CONVERSATION_CONFLICT",
    "invalid_booking": "BOOKING_VALIDATION",
    "booking_owner_attention": "OWNERSHIP_ATTENTION",
    "booking_failed": "INTERNAL_ERROR",
}


def save_receipt(raw):
    set_stage("save_receipt")
    fingerprint = sha256(raw).hexdigest()
    spooled = token_hex(32) if len(raw) > 128 * 1024 else None
    if spooled:
        store_file("receipts", spooled, raw)
    receipt = AgentReceipt(fingerprint=fingerprint, payload=None if spooled else raw, payload_file=spooled)
    db.session.add(receipt)
    try:
        db.session.flush()
    except IntegrityError as exc:
        db.session.rollback()
        release_receipt(spooled)
        if exc.orig.args[0] != 1062:
            raise
        key = db.session.scalar(select(AgentReceipt.id).where(AgentReceipt.fingerprint == fingerprint))
        set_stage("save_receipt", receipt_id=key)
        event("RECEIPT", "receipt_recognized", receipt_id=key)
        return key
    key = receipt.id
    set_stage("save_receipt", receipt_id=key)
    db.session.commit()
    event("RECEIPT", "receipt_saved", receipt_id=key)
    return key


def _finish(receipt, state, error=None, created=False, *, booking_outcome=None, lead=None, platform=None):
    set_stage("finish_receipt")
    receipt.state, receipt.error_code = state, error
    receipt.processed_at = utc_storage_now()
    spool = None
    if state == "processed":
        spool = receipt.payload_file
        receipt.payload = receipt.payload_file = None
    receipt_id, lead_id, booking_id = receipt.id, receipt.lead_id, receipt.booking_id
    platform_event = None
    if state == "processed" and lead is not None and platform is not None:
        if lead.source == "agent":
            lead.source = platform
            platform_event = "acquisition_platform_set"
        else:
            platform_event = "acquisition_platform_preserved"
        acquisition_platform = lead.source
    db.session.commit()
    release_receipt(spool)
    if platform_event:
        event("IDENTITY", platform_event, lead_id=lead_id, platform=platform,
              acquisition_platform=acquisition_platform)
    level = logging.INFO
    if error:
        level = logging.ERROR if ERRORS[error][0] >= 500 else logging.WARNING
    event("RECEIPT", "receipt_finished", level=level, receipt_id=receipt_id, lead_id=lead_id,
          booking_id=booking_id, state=state, code=error, category=ERROR_CATEGORIES.get(error),
          booking_outcome=booking_outcome)
    if booking_outcome:
        event("BOOKING", "booking_" + booking_outcome, receipt_id=receipt_id, lead_id=lead_id,
              booking_id=booking_id)
    if booking_id is not None and error in ("invalid_attachment", "attachment_storage_unavailable"):
        return {"status": "scheduled", "id": booking_id, "media_error": error}, 201 if created else 200
    if error:
        status, message = ERRORS[error]
        return {"status": "error", "code": error, "message": message}, status
    if booking_id is None:
        return {"status": "accepted"}, 200
    return {"status": "scheduled", "id": booking_id}, 201 if created else 200


def _locked(key):
    return db.session.scalar(select(AgentReceipt).where(AgentReceipt.id == key).with_for_update()
                             .execution_options(populate_existing=True))


def _receipt_payload(receipt):
    raw = file_path("receipts", receipt.payload_file).read_bytes() if receipt.payload_file else receipt.payload
    return parse_customer(raw)


def approve_identity(receipt_id):
    set_stage("approve_identity", receipt_id=receipt_id)
    receipt = _locked(receipt_id)
    if receipt is None or receipt.error_code != "identity_unverified" or receipt.lead_id is None:
        event("IDENTITY", "approval_ineligible", level=logging.WARNING)
        return False
    payload, phone, _, _ = _receipt_payload(receipt)
    key = conversation_key(payload)
    if key is None:
        event("IDENTITY", "approval_identity_missing", level=logging.WARNING)
        return False
    lead_id = receipt.lead_id
    verify_identity(key, phone, lead_id)
    db.session.commit()
    event("IDENTITY", "identity_approved", lead_id=lead_id)
    return True


def process_receipt(key, *, reprocess=False):
    set_stage("lock_receipt", receipt_id=key)
    receipt = _locked(key)
    if receipt.state == "processed":
        event("RECEIPT", "receipt_replayed", receipt_id=key)
        return _finish(receipt, "processed", booking_outcome="replayed" if receipt.booking_id else None)
    if reprocess or receipt.state != "pending":
        event("RECEIPT", "receipt_reprocessing", receipt_id=key, previous_state=receipt.state)
    set_stage("customer_payload")
    try:
        payload, phone, history, received_platform = _receipt_payload(receipt)
    except OSError:
        return _finish(receipt, "partial" if receipt.lead_id else "failed", "receipt_file_missing")
    except InvalidPlatform as exc:
        event("PAYLOAD", "platform_rejected", level=logging.WARNING, category="PAYLOAD_VALIDATION",
              reason=exc.reason)
        return _finish(receipt, "failed", "invalid_request")
    except (JSONDecodeError, UnicodeDecodeError) as exc:
        event("PAYLOAD", "json_parse_failed", level=logging.WARNING, category="PAYLOAD_VALIDATION",
              reason="malformed_json" if isinstance(exc, JSONDecodeError) else "invalid_utf8")
        return _finish(receipt, "failed", "invalid_request")
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
        event("PAYLOAD", "customer_payload_rejected", level=logging.WARNING, category="PAYLOAD_VALIDATION")
        return _finish(receipt, "failed", "invalid_request")
    event("PAYLOAD", "customer_payload_accepted", level=logging.DEBUG)
    platform = payload.get("platform")
    if platform is None:
        event("PAYLOAD", "legacy_platform_omitted")
    else:
        event("PAYLOAD", "platform_accepted", received_platform=received_platform, platform=platform)
    set_stage("conversation_validation")
    exchanges, uploads = [], []
    media = {}
    invalid = False
    for item in history:
        try:
            exchange = parse_exchange(phone, item)
            exchanges.append(exchange)
            uploads.append(item.get("attachments"))
            if not exchange[2]:
                evidence = media_identity(uploads[-1])
                if evidence:
                    media[exchange[1]] = evidence
        except (ValueError, OverflowError):
            invalid = True
    event("PAYLOAD", "conversation_entries_validated", level=logging.WARNING if invalid else logging.DEBUG,
          supplied=len(history), valid=len(exchanges), code="invalid_conversation" if invalid else None,
          category="PAYLOAD_VALIDATION" if invalid else None)
    options = {"allow_alignment": False} if invalid else {}
    if media:
        options["media_evidence"] = media
    set_stage("resolve_identity")
    conversation = conversation_key(payload)
    if conversation is not None:
        try:
            options["resolved_lead"] = resolve_identity(
                conversation, phone, exchanges, media, receipt.received_at,
                allow_change=not reprocess and receipt.state == "pending" and not invalid,
            )
        except IdentityError as exc:
            receipt.lead_id = exc.lead_id
            return _finish(receipt, "partial", str(exc))
        event("IDENTITY", "stable_identity_resolved", level=logging.DEBUG, lead_id=options["resolved_lead"].id)
    set_stage("reconcile_conversation")
    event("CONVERSATION", "reconciliation_started", level=logging.DEBUG)
    lead, conflict, snapshot = reconcile(phone, exchanges, **options)
    event("CONVERSATION", "reconciliation_finished", level=logging.WARNING if conflict else logging.DEBUG,
          lead_id=lead.id, snapshot_entries=len(snapshot), code="conversation_conflict" if conflict else None,
          category="CONVERSATION_CONFLICT" if conflict else None)
    set_stage("attach_media")
    media_error = attach_media(lead.id, snapshot, uploads)
    if any(uploads) or media_error:
        event("MEDIA", "attachment_processing_finished", level=logging.WARNING if media_error else logging.DEBUG,
              lead_id=lead.id, code=media_error, category=ERROR_CATEGORIES.get(media_error))
    if not invalid and not conflict:
        receipt.conversation_snapshot = snapshot
    receipt.lead_id = lead.id
    set_stage("validate_booking")
    try:
        context = parse_context(payload)
        receipt.booking_context = context
        booking = parse_booking(payload)
    except ValueError:
        return _finish(receipt, "partial", "invalid_booking")
    if booking is None:
        event("BOOKING", "no_booking_requested", level=logging.DEBUG, lead_id=lead.id)
    else:
        event("BOOKING", "booking_payload_accepted", level=logging.DEBUG, lead_id=lead.id,
              kind=booking[0], cairo_start=booking[1])
    if invalid or conflict:
        return _finish(receipt, "partial", "conversation_conflict" if conflict else "invalid_conversation")
    if booking is None:
        return _finish(receipt, "partial" if media_error else "processed", media_error,
                       lead=lead, platform=platform)
    kind, start = booking
    set_stage("process_booking")
    # Keep the original booking identity algorithm independent of canonical conversation aliases.
    def booking_key(scope, prefix):
        ordered = sorted((when, exchange_identity(scope, when, customer), bot is not None, bot or "")
                         for when, _, customer, bot in exchanges)
        context_key = [[key, identity(bot) if has_reply else None] for _, key, has_reply, bot in ordered]
        return prefix + identity([scope, kind, start, context, context_key])

    external = booking_key(["lead", lead.id], "agent:v2:")
    legacy = {booking_key(number, "agent:") for number in phone_history(lead)}
    prior = db.session.scalars(select(Booking.external_booking_id).where(
        Booking.lead_id == lead.id, Booking.external_booking_id.in_(legacy | {external}),
    ).with_for_update()).all()
    if len(prior) > 1:
        return _finish(receipt, "partial", "identity_conflict")
    if prior:
        external = prior[0]
    try:
        with db.session.begin_nested():
            item, created = ingest_ai_booking(phone, external, kind, start)
            receipt.booking_id = item.id
    except BookingOwnerError:
        return _finish(receipt, "partial", "booking_owner_attention")
    except LeadChangeError:
        return _finish(receipt, "partial", "booking_failed")
    outcome = "created" if created else "replayed"
    return _finish(receipt, "partial" if media_error else "processed", media_error,
                   created=created, booking_outcome=outcome, lead=lead, platform=platform)


def _rollback_processing(key):
    try:
        db.session.rollback()
    except Exception as exc:
        exception_event("RECEIPT", "rollback_failed", exc, receipt_id=key, category="DATABASE_ERROR")
        raise
    event("RECEIPT", "rollback_completed", receipt_id=key)


def process_safely(key, *, reprocess=False):
    for attempt in range(3):
        try:
            return process_receipt(key, reprocess=reprocess)
        except OperationalError as exc:
            args = getattr(exc.orig, "args", ())
            number = args[0] if args and type(args[0]) is int else None
            retryable = number in (1205, 1213)
            exception_event("RECEIPT", "database_operation_failed", exc,
                            level=logging.WARNING if retryable and attempt < 2 else logging.ERROR,
                            receipt_id=key, category="DATABASE_ERROR", attempt=attempt + 1,
                            db_errno=number, retryable=retryable, exhausted=retryable and attempt == 2)
            _rollback_processing(key)
            if attempt == 2 or not retryable:
                break
        except Exception as exc:
            exception_event("RECEIPT", "processing_exception", exc, receipt_id=key,
                            category="INTERNAL_ERROR")
            _rollback_processing(key)
            break
    set_stage("recover_receipt", receipt_id=key)
    try:
        receipt = _locked(key)
        if receipt.state != "processed":
            state = "partial" if receipt.lead_id is not None else "failed"
            return _finish(receipt, state, "processing_failed")
        return _finish(receipt, "processed")
    except SQLAlchemyError as exc:
        exception_event("RECEIPT", "recovery_failed", exc, receipt_id=key,
                        category="DATABASE_ERROR", code="processing_failed")
        _rollback_processing(key)
        return {"status": "error", "code": "processing_failed",
                "message": ERRORS["processing_failed"][1]}, 503


def booking_contexts(lead_id):
    return db.session.scalars(select(AgentReceipt).where(
        AgentReceipt.lead_id == lead_id, AgentReceipt.booking_context.is_not(None),
    ).order_by(AgentReceipt.id.desc()).limit(10)).all()
