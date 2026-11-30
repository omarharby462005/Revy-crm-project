import os
import re
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile

from flask import current_app

from extensions import db


def file_path(category, key):
    if not re.fullmatch(r"[a-f0-9]{64}", key):
        raise ValueError("Invalid private file identifier")
    namespace = sha256(db.engine.url.database.encode()).hexdigest()
    root = Path(current_app.config.get("AGENT_FILE_ROOT", "/var/lib/revy-agent"))
    return root / namespace / category / key


def store_file(category, key, content):
    path = file_path(category, key)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_file() and category == "media":
        with path.open("rb") as existing:
            if sha256(existing.read()).hexdigest() == key:
                return
    temporary = None
    try:
        with NamedTemporaryFile(dir=path.parent, delete=False) as output:
            temporary = Path(output.name)
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
        temporary.replace(path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def media_available(media):
    if not media.checksum:
        return False
    try:
        return file_path("media", media.checksum).stat().st_size == media.size
    except OSError:
        return False


def release_receipt(key):
    if key:
        try:
            file_path("receipts", key).unlink(missing_ok=True)
        except OSError:
            # A successful receipt no longer depends on this file.
            pass
