import hashlib
import json
import re
from datetime import datetime

from services.booking_service import AI_TYPES, _storage_start
from services.lead_service import LeadChangeError
from utils.datetime_utils import from_utc_storage, to_utc_storage
from utils.phone_utils import normalize_egyptian_phone


from services.agent_media import attachment_key
HISTORY_LIMIT = 100
TEXT_LIMIT = 16 * 1024
FIELDS = {"phone_number", "chat_history", "has_previous_booking", "booking_description", "platform",
          "type_booking", "start_time", "date", "source", "conversation_id"}


class InvalidPlatform(ValueError):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def identity(value):
    encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate fields")
    return result


def _text(value):
    if not isinstance(value, str) or len(value.encode("utf-8")) > TEXT_LIMIT:
        raise ValueError("Invalid text")
    return value


def parse_customer(raw):
    payload = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
    if not isinstance(payload, dict) or payload.keys() - FIELDS or payload.get("source", "agent") != "agent":
        raise ValueError("Unsupported customer payload")
    received_platform = payload.get("platform")
    if "platform" in payload:
        if received_platform is None:
            raise InvalidPlatform("null_not_allowed")
        if not isinstance(received_platform, str):
            raise InvalidPlatform("invalid_type")
        platform = "messenger" if received_platform == "Facebook" else received_platform
        if platform not in ("whatsapp", "messenger"):
            raise InvalidPlatform("unsupported_value")
        payload["platform"] = platform
    phone = normalize_egyptian_phone(payload["phone_number"])
    history = payload["chat_history"]
    if not isinstance(history, list) or len(history) > HISTORY_LIMIT:
        raise ValueError("Invalid conversation history")
    conversation_key(payload)
    return payload, phone, history, received_platform


def conversation_key(payload):
    value = payload.get("conversation_id")
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip() or not value.isprintable():
        raise ValueError("Invalid conversation identity")
    encoded = value.encode("utf-8")
    if len(encoded) > 255:
        raise ValueError("Invalid conversation identity")
    return encoded


def parse_exchange(phone, item):
    if not isinstance(item, dict):
        raise ValueError("Invalid exchange")
    if "user" in item and "lead" in item and item["user"] != item["lead"]:
        raise ValueError("Conflicting customer text aliases")
    lead = _text(item.get("user", item.get("lead")))
    bot = item.get("bot")
    if bot is not None:
        bot = _text(bot)
    stamp = item.get("timestamp")
    # The unchanged sender serializes AwareDatetime as an ISO string.
    if not isinstance(stamp, str) or len(stamp) > 45 or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|[+-][0-9]{2}:[0-9]{2})",
        stamp,
    ):
        raise ValueError("Invalid exchange time")
    when = to_utc_storage(datetime.fromisoformat(stamp))
    if when.year < 1000:
        raise ValueError("Invalid exchange time")
    media = media_identity(item.get("attachments")) if not lead else ()
    return when, exchange_identity(phone, when, lead, media), lead, bot


def media_identity(items):
    if not isinstance(items, list):
        return ()
    keys = set()
    for item in items[:32]:
        try:
            keys.add(attachment_key(item))
        except ValueError:
            continue
    return sorted(keys)


def exchange_identity(phone, when, lead, media=()):
    fields = [phone, when.isoformat(), lead]
    return identity(fields + [media] if media else fields)


def parse_context(payload):
    previous, description = payload.get("has_previous_booking"), payload.get("booking_description")
    if type(previous) is not bool or previous != (description is not None):
        raise ValueError("Invalid previous booking context")
    if description is not None:
        description = _text(description).strip()
        if not description:
            raise ValueError("Invalid previous booking context")
    return description


def parse_booking(payload):
    kind, time, day = (payload.get(key) for key in ("type_booking", "start_time", "date"))
    if all(value is None for value in (kind, time, day)):
        return None
    if (kind not in AI_TYPES or not isinstance(time, str) or not isinstance(day, str)
            or not re.fullmatch(r"[0-9]{2}:[0-9]{2}", time)
            or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", day)):
        raise ValueError("Invalid booking fields")
    try:
        start = _storage_start(f"{day}T{time}", local=True)
    except LeadChangeError as exc:
        raise ValueError("Invalid Cairo appointment") from exc
    return kind, from_utc_storage(start).isoformat()
