"""Optional DEBUG traces with document context and credential redaction."""

from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
import inspect
import logging
import re
import time
from urllib.parse import urlsplit


_context = ContextVar("ingestion_trace_context", default={})
_IDENTIFIERS = ("project_id", "doc_id", "expected_status", "new_status")
logger = logging.getLogger(__name__)


def _safe(value):
    """Keep log lines bounded; strip signed URL queries and common credentials."""
    value = str(value)
    value = re.sub(
        r"https?://[^\s\"'<>]+",
        lambda match: _endpoint(match.group(0)),
        value,
    )
    value = re.sub(
        r"(?i)(authorization|api[_-]?key|token|password|secret)([\s=:]+)[^\s,;]+",
        r"\1\2[REDACTED]",
        value,
    )
    return value[:1500]


def _endpoint(value):
    try:
        parts = urlsplit(str(value))
        port = f":{parts.port}" if parts.port is not None else ""
        return f"{parts.scheme}://{parts.hostname}{port}{parts.path}"
    except Exception:
        return "[unparseable URL]"


def trace_event(stage, event, *, level=logging.DEBUG, **fields):
    """Emit a bounded diagnostic without changing application behaviour."""
    if not logger.isEnabledFor(level):
        return
    try:
        fields = {**_context.get(), **fields}
        details = " ".join(f"{key}={_safe(value)!r}" for key, value in fields.items())
        logger.log(level, "stage=%s event=%s %s", stage, event, details)
    except Exception:
        pass


def trace_error(stage, error):
    """Add socket/TLS and endpoint details when DEBUG diagnostics are enabled.

    The caller handling the failure logs its traceback at ERROR or WARNING;
    nested tracing must not duplicate that traceback in normal operation.
    """
    if not logger.isEnabledFor(logging.DEBUG):
        return
    try:
        seen = set()
        current = error
        depth = 0
        while current is not None and id(current) not in seen:
            seen.add(id(current))
            fields = {
                "cause_depth": depth,
                "error_type": f"{type(current).__module__}.{type(current).__name__}",
                "message": str(current),
            }
            for name in ("errno", "winerror", "reason", "verify_code", "verify_message"):
                value = getattr(current, name, None)
                if value is not None:
                    fields[name] = value
            try:
                request = getattr(current, "request", None)
            except Exception:
                request = None
            if request is not None:
                fields["endpoint"] = _endpoint(request.url)
            response = getattr(current, "response", None)
            if isinstance(response, dict):
                fields["aws_error_code"] = response.get("Error", {}).get("Code")
                fields["aws_request_id"] = response.get("ResponseMetadata", {}).get("RequestId")
                fields["http_status"] = response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            elif response is not None:
                fields["http_status"] = getattr(response, "status_code", None)
            trace_event(stage, "ERROR_CAUSE", **fields)
            current = current.__cause__ or (
                None if current.__suppress_context__ else current.__context__
            )
            depth += 1
    except Exception:
        pass


@contextmanager
def trace_stage(stage, **fields):
    """Observe a block without changing its return values or exceptions."""
    started = time.perf_counter()
    token = _context.set({**_context.get(), **fields})
    trace_event(stage, "START")
    try:
        yield
    except Exception as error:
        trace_event(stage, "FAIL", elapsed_seconds=f"{time.perf_counter() - started:.3f}")
        trace_error(stage, error)
        raise
    else:
        trace_event(stage, "OK", elapsed_seconds=f"{time.perf_counter() - started:.3f}")
    finally:
        _context.reset(token)


def trace_function(stage):
    """Carry document identifiers into nested DEBUG diagnostics."""
    def decorate(function):
        signature = inspect.signature(function)

        @wraps(function)
        def wrapped(*args, **kwargs):
            bound = signature.bind(*args, **kwargs).arguments
            fields = {name: bound[name] for name in _IDENTIFIERS if name in bound}
            with trace_stage(stage, **fields):
                return function(*args, **kwargs)

        return wrapped

    return decorate
