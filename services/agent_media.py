import base64
import re
from hashlib import sha256

from sqlalchemy import delete, select

from extensions import db
from models import AgentExchange, AgentMedia, AgentMediaLink
from services.agent_files import store_file


FILE_LIMIT = 20 * 1024 * 1024
BODY_LIMIT = 58 * 1024 * 1024
ATTACHMENT_LIMIT = 32
AGGREGATE_LIMIT = 40 * 1024 * 1024
INLINE = {
    "image/jpeg", "image/png", "image/webp", "image/gif",
    "audio/ogg", "audio/mpeg", "audio/wav", "audio/mp4", "audio/webm", "audio/flac",
}
EXTENSIONS = {
    "image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif",
    "image/heic": "heic", "image/heif": "heif", "audio/ogg": "ogg", "audio/mpeg": "mp3",
    "audio/wav": "wav", "audio/mp4": "m4a", "audio/webm": "webm", "audio/aac": "aac",
    "audio/amr": "amr", "audio/flac": "flac",
}
MIME_ALIASES = {"audio/x-wav": "audio/wav", "audio/mp3": "audio/mpeg", "audio/opus": "audio/ogg"}


def attachment_key(item):
    key = item.get("media_id") if isinstance(item, dict) else None
    kind = item.get("type") if isinstance(item, dict) else None
    if (not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", key)
            or kind not in ("image", "audio")):
        raise ValueError("Invalid media identifier or type")
    return kind, key


def _actual_mime(data):
    if data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n") and data[12:16] == b"IHDR" and b"IEND" in data[-16:]:
        return "image/png"
    if data.startswith((b"GIF87a", b"GIF89a")) and len(data) > 13 and data.endswith(b";"):
        return "image/gif"
    if data.startswith(b"RIFF") and len(data) >= 16 and int.from_bytes(data[4:8], "little") + 8 == len(data):
        if data[8:16] in (b"WEBPVP8 ", b"WEBPVP8L", b"WEBPVP8X"):
            return "image/webp"
        if data[8:12] == b"WAVE" and b"fmt " in data[:512] and b"data" in data:
            return "audio/wav"
    if data.startswith(b"OggS") and (b"OpusHead" in data[:512] or b"\x01vorbis" in data[:512]):
        return "audio/ogg"
    if len(data) >= 16 and data[4:8] == b"ftyp":
        brands = data[8:min(int.from_bytes(data[:4], "big"), 128)]
        if any(brand in brands for brand in (b"heic", b"heix", b"hevc", b"hevx")):
            return "image/heic"
        if b"mif1" in brands or b"msf1" in brands:
            return "image/heif"
        if b"soun" in data and b"vide" not in data:
            return "audio/mp4"
    if data.startswith(b"\x1a\x45\xdf\xa3") and b"webm" in data[:256] and (
        b"A_OPUS" in data[:65536] or b"A_VORBIS" in data[:65536]
    ) and b"V_" not in data[:65536]:
        return "audio/webm"
    if data.startswith((b"#!AMR\n", b"#!AMR-WB\n")) and len(data) > 10:
        return "audio/amr"
    if len(data) > 42 and data[:4] == b"fLaC" and data[4] & 0x7f == 0 and data[5:8] == b"\x00\x00\x22":
        return "audio/flac"
    frame = data
    if data.startswith(b"ID3") and len(data) >= 10 and all(value < 128 for value in data[6:10]):
        size = sum(value << shift for value, shift in zip(data[6:10], (21, 14, 7, 0)))
        frame = data[10 + size:]
    if len(frame) >= 7 and frame[0] == 255 and frame[1] & 0xe0 == 0xe0:
        if frame[1] & 6 and frame[2] >> 4 not in (0, 15):
            return "audio/mpeg"
        if frame[1] & 0xf6 == 0xf0:
            return "audio/aac"
    raise ValueError("Unsupported media content")


def _decode(item, kind, remaining):
    values = [item.get(field) for field in ("filename", "mime_type", "data")]
    if all(value is None for value in values):
        return None
    if not all(isinstance(value, str) and value for value in values):
        raise ValueError("Incomplete inline attachment")
    filename, mime, encoded = values
    if len(filename) > 255 or len(mime) > 64 or len(encoded) > 4 * ((FILE_LIMIT+2)//3):
        raise ValueError("Attachment exceeds limits")
    try:
        data = base64.b64decode(encoded, validate=True)
    except ValueError:
        raise ValueError("Invalid Base64") from None
    if not 0 < len(data) <= min(FILE_LIMIT, remaining):
        raise ValueError("Attachment exceeds limits")
    actual = _actual_mime(data)
    claim = MIME_ALIASES.get(mime.strip().lower(), mime.strip().lower())
    if not actual.startswith(kind + "/") or claim not in (actual, "application/octet-stream"):
        raise ValueError("Attachment format mismatch")
    return data, actual


def attach_media(lead_id, snapshot, uploads):
    """Register individual files without rolling back independently valid exchanges."""
    error = None
    remaining, count = AGGREGATE_LIMIT, ATTACHMENT_LIMIT
    for entry, attachments in zip(snapshot, uploads):
        if attachments is None:
            continue
        if not isinstance(attachments, list):
            error = error or "invalid_attachment"
            continue
        for item in attachments:
            if not count:
                error = error or "invalid_attachment"
                break
            count -= 1
            try:
                kind, key = attachment_key(item)
                inline = _decode(item, kind, remaining)
                if inline:
                    remaining -= len(inline[0])
                with db.session.begin_nested():
                    _attach(lead_id, entry["id"], kind, key, inline)
            except ValueError:
                error = error or "invalid_attachment"
            except OSError:
                error = "attachment_storage_unavailable"
    return error


def _attach(lead_id, exchange_id, kind, key, inline):
    media = db.session.scalar(select(AgentMedia).where(
        AgentMedia.lead_id == lead_id, AgentMedia.media_id == key,
    ).with_for_update())
    if media is not None and media.kind != kind:
        raise ValueError("Media type conflict")
    if media is None:
        media = AgentMedia(lead_id=lead_id, kind=kind, media_id=key)
        db.session.add(media)
    if inline:
        data, mime = inline
        checksum = sha256(data).hexdigest()
        if media.checksum and media.checksum != checksum:
            raise ValueError("Media identifier already refers to different content")
        store_file("media", checksum, data)
        media.checksum, media.mime_type, media.size = checksum, mime, len(data)
        media.filename = f"attachment.{EXTENSIONS[mime]}"
    db.session.flush()
    exchange = db.session.get(AgentExchange, exchange_id)
    if exchange.lead_text is not None and db.session.get(AgentMediaLink, (exchange_id, media.id)) is None:
        db.session.add(AgentMediaLink(exchange_id=exchange_id, media_id=media.id))


def remove_pruned_links(lead_id):
    pruned = select(AgentExchange.id).where(AgentExchange.lead_id == lead_id, AgentExchange.lead_text.is_(None))
    db.session.execute(delete(AgentMediaLink).where(AgentMediaLink.exchange_id.in_(pruned)))
