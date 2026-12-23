"""Request ids and structured logs.

A streamed answer leaves lines all over the log: the request arrives, the model
is called, tools run, the turn is saved in another database session, and the
client may leave halfway. With several interviews at once those lines mix. An id
on every line turns finding one request into a filter.

A caller may send its own `X-Request-ID`, so a trace can cross services. That
is text from outside going into the logs, and a newline in it could forge a
line, so anything but a short plain id is replaced.
"""

from __future__ import annotations

import contextvars
import json
import logging
import time
import uuid

from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

HEADER = "X-Request-ID"

request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar(
    "request_id", default="-"
)

access_log = logging.getLogger("cadence.access")

_SAFE = set(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_.:"
)
_MAX_LEN = 64

# Asked every few seconds for as long as the service runs.
_PROBES = ("/health", "/ready")


def clean_incoming(raw: str | None) -> str | None:
    """The caller's id if it is safe to log, else None."""
    raw = (raw or "").strip()
    if not raw or len(raw) > _MAX_LEN or not set(raw) <= _SAFE:
        return None
    return raw


class RequestIdFilter(logging.Filter):
    """Puts the current request id on every record, including library ones."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id_var.get()
        return True


class JsonFormatter(logging.Formatter):
    """One JSON object per line, for a log service. `debug` gives plain text."""

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created))
            + f".{int(record.msecs):03d}Z",
            "level": record.levelname,
            "logger": record.name,
            "request_id": getattr(record, "request_id", "-"),
            "message": record.getMessage(),
        }
        for key in ("method", "path", "status", "duration_ms"):
            value = getattr(record, key, None)
            if value is not None:
                payload[key] = value
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


class RequestIdMiddleware:
    """Gives the request an id, logs it when it ends, and answers its crashes.

    An exception nobody handled is answered here rather than in an exception
    handler. Starlette runs the handler for `Exception` outside every other
    middleware, so that 500 had no request id and no CORS headers: the browser
    could neither read it nor say which request it was.

    Plain ASGI, not `BaseHTTPMiddleware`: that one returns when the headers are
    sent, and a streamed question is only over when its last byte is.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        rid = clean_incoming(Headers(scope=scope).get(HEADER)) or uuid.uuid4().hex[:16]
        token = request_id_var.set(rid)
        started = time.perf_counter()
        status: int | None = None

        async def send_with_id(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                MutableHeaders(scope=message)[HEADER] = rid
            await send(message)

        try:
            try:
                await self.app(scope, receive, send_with_id)
            except Exception:
                logging.getLogger("cadence").exception("unhandled error")
                if status is not None:
                    raise  # the answer is already on its way
                # The detail is in the log. Stack traces are not for strangers.
                response = JSONResponse(
                    {"detail": "Something went wrong on our side."}, status_code=500
                )
                await response(scope, receive, send_with_id)
        finally:
            method, path = scope["method"], scope["path"]
            access_log.log(
                logging.DEBUG if path in _PROBES else logging.INFO,
                "%s %s -> %s",
                method,
                path,
                # Nothing was sent: the client left first.
                status or 499,
                extra={
                    "method": method,
                    "path": path,
                    "status": status or 499,
                    "duration_ms": round((time.perf_counter() - started) * 1000, 1),
                },
            )
            request_id_var.reset(token)


def configure_logging(*, debug: bool) -> None:
    """Set up the root logger, so SQLAlchemy and uvicorn carry the id as well."""
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if debug else logging.INFO)

    for existing in list(root.handlers):
        root.removeHandler(existing)

    handler = logging.StreamHandler()
    handler.addFilter(RequestIdFilter())
    if debug:
        handler.setFormatter(
            logging.Formatter(
                "%(asctime)s %(levelname)-8s [%(request_id)s] %(name)s: %(message)s"
            )
        )
    else:
        handler.setFormatter(JsonFormatter())
    root.addHandler(handler)
