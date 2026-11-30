import logging
import os
import re
import sys
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from time import perf_counter
from traceback import walk_tb
from uuid import uuid4

from flask import Flask, has_request_context, request

from utils.datetime_utils import CAIRO


LOGGER = logging.getLogger("revy.integration")
TRACE_KEY = "revy.integration.trace"
API_PATH = "/api/v1/agent"


@dataclass
class Trace:
    id: str = field(default_factory=lambda: uuid4().hex)
    started: float = field(default_factory=perf_counter)
    receipt_id: int | None = None
    stage: str = "request"


def current_trace():
    if has_request_context():
        return request.environ.get(TRACE_KEY)
    return None


def set_stage(stage, *, receipt_id=None):
    trace = current_trace()
    if trace:
        trace.stage = stage
        if receipt_id is not None:
            trace.receipt_id = receipt_id


def event(component, name, *, level=logging.INFO, **fields):
    """Record fixed labels and safe metadata supplied by integration call sites."""
    if not LOGGER.isEnabledFor(level):
        return
    parts = [f"[{component}]"]
    trace = current_trace()
    if trace:
        parts.append(f"trace={trace.id}")
        fields.setdefault("receipt_id", trace.receipt_id)
    parts.extend(f"{key}={value}" for key, value in fields.items() if value is not None)
    parts.append(f"event={name}")
    LOGGER.log(level, " | ".join(parts))


def exception_event(component, name, exc, **fields):
    frames = deque(walk_tb(exc.__traceback__), maxlen=8)
    locations = ">".join(f"{Path(frame.f_code.co_filename).name}:{frame.f_code.co_name}:{line}"
                         for frame, line in frames)
    trace = current_trace()
    event(component, name, level=fields.pop("level", logging.ERROR),
          stage=trace.stage if trace else None, exception=type(exc).__name__,
          frames=locations or None, **fields)


class CairoFormatter(logging.Formatter):
    def formatTime(self, record, datefmt=None):
        return datetime.fromtimestamp(record.created, CAIRO).strftime("%Y-%m-%d %H:%M:%S %z")


class AccessFilter(logging.Filter):
    _ansi = re.compile(r"\x1b\[[0-9;]*m")
    _prefix = re.compile(r"^\S+ - - \[[^\]]+\] ")
    _access = re.compile(r'^"(.*)" (\d{3})(?: |$)')
    _request = re.compile(r"^([A-Z]{1,12}) (.+) HTTP/\d(?:\.\d)?$")
    _quiet = {"/health", "/workspace/updates", "/workspace/updates/due"}

    def filter(self, record):
        if record.name != "werkzeug":
            return True
        message = self._ansi.sub("", record.getMessage())
        prefix = self._prefix.match(message)
        if not prefix:
            return True
        match = self._access.match(message[prefix.end():])
        if not match:
            record.msg, record.args = "[HTTP] | event=request_diagnostic", ()
            return True
        request_line, status = match.groups()
        parsed = self._request.fullmatch(request_line)
        method, target = parsed.groups() if parsed else ("other", "")
        if method not in {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"}:
            method = "other"
        path = target.split("?", 1)[0]
        if path in self._quiet or path.startswith("/static/"):
            if 200 <= int(status) < 400:
                return False
        label = path if path in self._quiet | {API_PATH, "/login", "/"} else (
            "/static/*" if path.startswith("/static/") else "other"
        )
        record.msg = "[HTTP] | method=%s | path=%s | http=%s | event=access"
        record.args = (method, label, status)
        return True


class IntegrationFlask(Flask):
    def log_exception(self, exc_info):
        if current_trace():
            exception_event("AGENT", "unhandled_exception", exc_info[1], category="INTERNAL_ERROR")
            return
        super().log_exception(exc_info)


def configure_logging(app):
    level = str(app.config.get("CRM_LOG_LEVEL", os.getenv("CRM_LOG_LEVEL", "INFO"))).strip().upper()
    LOGGER.setLevel({"DEBUG": logging.DEBUG, "INFO": logging.INFO,
                     "WARNING": logging.WARNING, "ERROR": logging.ERROR}.get(level, logging.INFO))
    access_logger = logging.getLogger("werkzeug")
    if access_logger.level == logging.NOTSET:
        access_logger.setLevel(logging.INFO)
    for logger in (LOGGER, access_logger):
        logger.propagate = False
        if not any(isinstance(handler.formatter, CairoFormatter) for handler in logger.handlers):
            handler = logging.StreamHandler(sys.stdout)
            handler.setFormatter(CairoFormatter("%(asctime)s | %(levelname)s | %(message)s"))
            handler.addFilter(AccessFilter())
            logger.addHandler(handler)

    @app.before_request
    def start_trace():
        if request.path == API_PATH or request.endpoint in {"agent.reprocess", "agent.verify_customer_identity"}:
            request.environ[TRACE_KEY] = Trace()
            event("AGENT", "request_received")

    @app.after_request
    def finish_trace(response):
        trace = current_trace()
        if trace is None:
            return response
        if request.path == API_PATH:
            response.headers["X-Request-ID"] = trace.id
        body = response.get_json() if request.path == API_PATH and response.is_json else {}
        level = logging.ERROR if response.status_code >= 500 else (
            logging.WARNING if response.status_code >= 400 else logging.INFO
        )
        event("RESPONSE", "request_finished", level=level, http=response.status_code,
              status=body.get("status"), code=body.get("code") or body.get("media_error"),
              duration_ms=round((perf_counter() - trace.started) * 1000, 2))
        return response

    @app.teardown_request
    def clear_trace(error):
        request.environ.pop(TRACE_KEY, None)
