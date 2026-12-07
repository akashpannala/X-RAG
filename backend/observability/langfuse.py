"""Optional Langfuse tracing for the RAG pipeline (fail-open, no-op without keys)."""
from __future__ import annotations

import hashlib
import json
import logging
import threading
from contextlib import ExitStack, contextmanager
from typing import Any, Iterator

from backend.config import settings

_log = logging.getLogger(__name__)
_lock = threading.Lock()
_client: Any | None = None
_handler: Any | None = None
_init_failed = False
_CONTENT_KEY_SUFFIXES = (".input", ".output")
_CONTENT_KEY_EXACT = {"input", "output", "input.value", "output.value"}


def _configured() -> bool:
    return bool(
        settings.langfuse_enabled
        and settings.langfuse_public_key
        and settings.langfuse_secret_key
    )


def _raw(value: Any) -> str:
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False, default=str)
    except Exception:
        return str(value)


def _digest(value: Any) -> str:
    return hashlib.sha256(_raw(value).encode("utf-8")).hexdigest()[:16]


def safe_text(value: Any) -> Any:
    """Return traceable text verbatim only when content logging is opted in."""
    if value is None or settings.langfuse_log_content:
        return value
    raw = _raw(value)
    return {"redacted": True, "sha256": _digest(raw), "chars": len(raw)}


def query_input(query: str) -> dict[str, Any]:
    return {"query": safe_text(query)}


def answer_output(answer: str, citations: list[str] | None = None,
                  cache_hit: bool = False) -> dict[str, Any]:
    return {"answer": safe_text(answer), "citations": citations or [],
            "cache_hit": cache_hit}


def prompt_input(prompt: str) -> dict[str, Any]:
    return {"prompt": safe_text(prompt)}


def _is_content_attr(key: str) -> bool:
    lowered = key.lower()
    return (
        lowered in _CONTENT_KEY_EXACT
        or lowered.endswith(_CONTENT_KEY_SUFFIXES)
        or lowered.startswith("gen_ai.prompt")
        or lowered.startswith("gen_ai.completion")
        or lowered.startswith("llm.prompts")
        or lowered.startswith("llm.completions")
    )


def _mask_otel_spans(*, params: Any) -> Any:
    from langfuse.types import MaskOtelSpansResult, OtelSpanPatch

    patches = {}
    for identifier, span in params.spans.items():
        replacements = {}
        for key, value in span.attributes.items():
            if not isinstance(value, str) or not _is_content_attr(key):
                continue
            replacements[key] = json.dumps(safe_text(value), ensure_ascii=False)
        if replacements:
            patches[identifier] = OtelSpanPatch(set_attributes=replacements)
    return MaskOtelSpansResult(span_patches=patches)


def get_client() -> Any | None:
    """Return the configured Langfuse client, or None when tracing is disabled."""
    global _client, _init_failed
    if _client is not None:
        return _client
    if not _configured():
        return None
    with _lock:
        if _client is not None:
            return _client
        if _init_failed:
            return None
        try:
            from langfuse import Langfuse

            _client = Langfuse(
                public_key=settings.langfuse_public_key,
                secret_key=settings.langfuse_secret_key,
                base_url=settings.langfuse_base_url or None,
                environment=settings.langfuse_environment or None,
                mask_otel_spans=None if settings.langfuse_log_content else _mask_otel_spans,
            )
        except Exception as exc:
            _init_failed = True
            _log.warning("Langfuse tracing disabled (init failed): %s", exc)
            return None
        return _client


def startup() -> Any | None:
    """Initialize tracing when the API process starts; disabled is a no-op."""
    client = get_client()
    if client is None:
        _log.info("Langfuse tracing disabled")
    else:
        _log.info("Langfuse tracing enabled (environment=%s, base_url=%s)",
                  settings.langfuse_environment, settings.langfuse_base_url)
    return client


def get_langchain_handler() -> Any | None:
    """Return a LangChain CallbackHandler bound to the configured client."""
    global _handler
    if _handler is not None:
        return _handler
    if get_client() is None:
        return None
    with _lock:
        if _handler is None:
            try:
                from langfuse.langchain import CallbackHandler

                _handler = CallbackHandler()
            except Exception as exc:
                _log.warning("Langfuse LangChain callback unavailable: %s", exc)
        return _handler


@contextmanager
def stage(name: str, *, as_type: str = "span", input: Any | None = None,
          metadata: dict[str, Any] | None = None) -> Iterator[Any | None]:
    """Create a nested observation; yields None when tracing is disabled."""
    client = get_client()
    if client is None:
        yield None
        return
    stack = ExitStack()
    try:
        span = stack.enter_context(
            client.start_as_current_observation(
                as_type=as_type, name=name, input=input, metadata=metadata))
    except Exception as exc:
        stack.close()
        _log.warning("Langfuse %s span skipped: %s", name, exc)
        yield None
        return
    with stack:
        yield span


@contextmanager
def trace(name: str, *, user_id: str | None = None, session_id: str | None = None,
          metadata: dict[str, Any] | None = None, input: Any | None = None,
          tags: list[str] | None = None) -> Iterator[Any | None]:
    """Start one root trace; yields None when tracing is disabled."""
    client = get_client()
    if client is None:
        yield None
        return
    from langfuse import propagate_attributes

    stack = ExitStack()
    try:
        root = stack.enter_context(
            client.start_as_current_observation(
                as_type="span", name=name, input=input, metadata=metadata))
        stack.enter_context(
            propagate_attributes(
                user_id=user_id,
                session_id=session_id,
                metadata=metadata,
                tags=tags,
                trace_name=name,
                environment=settings.langfuse_environment or None,
            ))
    except Exception as exc:
        stack.close()
        _log.warning("Langfuse trace %s skipped: %s", name, exc)
        yield None
        return
    with stack:
        yield root


def update(span: Any | None, **fields: Any) -> None:
    if span is None:
        return
    try:
        span.update(**fields)
    except Exception as exc:
        _log.debug("Langfuse span update skipped: %s", exc)


def record_error(span: Any | None, exc: BaseException) -> None:
    update(span, level="ERROR", status_message=str(exc)[:500])


def shutdown() -> None:
    client = _client
    if client is None:
        return
    try:
        client.shutdown()
    except Exception as exc:
        _log.warning("Langfuse shutdown failed: %s", exc)


def reset() -> None:
    """Test seam: clear client/handler memoization."""
    global _client, _handler, _init_failed
    with _lock:
        _client = None
        _handler = None
        _init_failed = False
