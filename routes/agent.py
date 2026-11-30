from hmac import compare_digest
import logging

from flask import Blueprint, abort, current_app, flash, jsonify, redirect, request, send_file, url_for
from flask_login import current_user
from sqlalchemy.exc import SQLAlchemyError
from werkzeug.exceptions import BadRequest, RequestEntityTooLarge

from extensions import csrf, db
from models import AgentExchange, AgentMedia, AgentMediaLink, AgentReceipt, Lead
from routes.dashboard import render_workspace
from services.agent_media import BODY_LIMIT, INLINE
from services.agent_files import file_path, media_available
from services.agent_service import ERRORS, approve_identity, process_safely, save_receipt
from services.agent_identity import IdentityError
from utils.datetime_utils import from_utc_storage
from utils.permissions import require_roles, workspace_lead_query
from utils.trace_logger import event, exception_event, set_stage


agent = Blueprint("agent", __name__)


def api_error(code, message, status):
    return jsonify(status="error", code=code, message=message), status


@agent.after_request
def no_store(response):
    response.headers.setdefault("Cache-Control", "no-store")
    return response


@agent.post("/api/v1/agent")
@csrf.exempt
def ingest():
    set_stage("authentication")
    key = current_app.config.get("CRM_AGENT_API_KEY", "").encode("utf-8")
    if not key.strip():
        event("AGENT", "integration_unavailable", level=logging.ERROR, category="CONFIGURATION")
        return api_error("integration_unavailable", "Agent integration is unavailable.", 503)
    scheme, _, supplied = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not compare_digest(key, supplied.encode("utf-8")):
        event("AGENT", "authentication_failed", level=logging.WARNING, category="AUTHENTICATION")
        return api_error("unauthorized", "Valid Bearer authentication is required.", 401)
    event("AGENT", "authentication_succeeded")
    set_stage("request_body")
    if not request.is_json:
        event("AGENT", "unsupported_content_type", level=logging.WARNING, category="PAYLOAD_VALIDATION")
        return api_error("unsupported_media_type", "Send a JSON request.", 415)
    request.max_content_length = BODY_LIMIT
    try:
        raw = request.get_data(cache=False)
    except RequestEntityTooLarge:
        event("AGENT", "request_size_rejected", level=logging.WARNING, category="PAYLOAD_VALIDATION")
        return api_error("request_too_large", "The request exceeds the allowed size.", 413)
    except BadRequest:
        event("AGENT", "request_body_read_failed", level=logging.WARNING, category="PAYLOAD_VALIDATION")
        return api_error("invalid_request", "The request body could not be read.", 400)
    if key in raw:
        event("AGENT", "credential_in_payload", level=logging.WARNING, category="PAYLOAD_VALIDATION")
        return api_error("invalid_request", "The request contains integration credentials.", 400)
    try:
        receipt_id = save_receipt(raw)
    except (SQLAlchemyError, OSError) as exc:
        exception_event("RECEIPT", "receipt_save_failed", exc, code="receipt_unavailable",
                        category="STORAGE_ERROR" if isinstance(exc, OSError) else "DATABASE_ERROR")
        db.session.rollback()
        return api_error("receipt_unavailable", "The request could not be durably recorded.", 503)
    body, status = process_safely(receipt_id)
    return jsonify(body), status


@agent.get("/workspace/integration")
@require_roles("admin")
def monitor():
    state = request.args.get("state", "")
    query = db.select(AgentReceipt)
    if state:
        if state not in AgentReceipt.state.type.enums:
            return redirect(url_for(".monitor"), code=303)
        query = query.where(AgentReceipt.state == state)
    page = db.paginate(query.order_by(AgentReceipt.id.desc()), per_page=25, max_per_page=25)
    lead_ids = {row.lead_id for row in page.items if row.lead_id is not None}
    sources = dict(db.session.execute(db.select(Lead.id, Lead.source).where(Lead.id.in_(lead_ids))).all())
    return render_workspace("agent/monitor.html", "integration", "Agent integration",
                            page=page, state=state, errors=ERRORS, cairo=from_utc_storage, sources=sources)


@agent.post("/workspace/integration/<int:receipt_id>/reprocess")
@require_roles("admin")
def reprocess(receipt_id):
    db.get_or_404(AgentReceipt, receipt_id)
    process_safely(receipt_id, reprocess=True)
    return redirect(url_for(".monitor"), code=303)


@agent.get("/workspace/attachments/<int:media_id>")
@require_roles("admin", "manager", "salesperson")
def attachment(media_id):
    permitted = workspace_lead_query(current_user).with_only_columns(Lead.id)
    retained = db.select(AgentMediaLink.media_id).join(AgentExchange).where(
        AgentMediaLink.media_id == AgentMedia.id, AgentExchange.lead_id == AgentMedia.lead_id,
        AgentExchange.lead_text.is_not(None),
    ).exists()
    media = db.session.scalar(db.select(AgentMedia).where(
        AgentMedia.id == media_id, AgentMedia.lead_id.in_(permitted), retained,
    ))
    if media is None or not media_available(media):
        abort(404)
    path = file_path("media", media.checksum)
    download = request.args.get("download") == "1" or media.mime_type not in INLINE
    response = send_file(path, mimetype=media.mime_type if not download else "application/octet-stream",
                         download_name=media.filename, as_attachment=download, conditional=True)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
    response.headers["Cache-Control"] = "private, no-store"
    return response

@agent.post("/workspace/integration/<int:receipt_id>/verify-identity")
@require_roles("admin")
def verify_customer_identity(receipt_id):
    try:
        approved = approve_identity(receipt_id)
    except (IdentityError, SQLAlchemyError, OSError, ValueError) as exc:
        if isinstance(exc, IdentityError):
            event("IDENTITY", "approval_conflict", level=logging.WARNING,
                  code="identity_conflict", category="IDENTITY_CONFLICT", lead_id=exc.lead_id)
        else:
            exception_event("IDENTITY", "approval_failed", exc,
                            category="DATABASE_ERROR" if isinstance(exc, SQLAlchemyError) else
                            "STORAGE_ERROR" if isinstance(exc, OSError) else "PAYLOAD_VALIDATION")
        approved = False
    if not approved:
        db.session.rollback()
        flash("This conversation could not be linked. Check the customer and current phone.", "error")
    else:
        process_safely(receipt_id, reprocess=True)
    return redirect(url_for(".monitor"), code=303)
