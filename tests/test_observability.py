"""Langfuse tracing is opt-in, fail-open, and masks content by default."""
import json
from types import SimpleNamespace

from backend.config import settings
from backend.observability import langfuse as lf


def _disable(monkeypatch):
    monkeypatch.setattr(settings, "langfuse_enabled", True)
    monkeypatch.setattr(settings, "langfuse_public_key", "")
    monkeypatch.setattr(settings, "langfuse_secret_key", "")
    monkeypatch.setattr(settings, "langfuse_log_content", False)
    lf.reset()


def test_disabled_without_keys(monkeypatch):
    _disable(monkeypatch)
    assert lf.get_client() is None
    assert lf.get_langchain_handler() is None
    with lf.trace("xrag-query", input=lf.query_input("secret")) as root:
        assert root is None
    with lf.stage("retrieve-context", as_type="retriever") as span:
        assert span is None


def test_startup_is_noop_without_keys(monkeypatch):
    _disable(monkeypatch)
    assert lf.startup() is None


def test_startup_initializes_client(monkeypatch):
    _disable(monkeypatch)
    monkeypatch.setattr(settings, "langfuse_public_key", "pk-lf-test")
    monkeypatch.setattr(settings, "langfuse_secret_key", "sk-lf-test")
    sentinel = object()
    monkeypatch.setattr("langfuse.Langfuse", lambda **kwargs: sentinel)
    assert lf.startup() is sentinel
    lf.reset()


def test_content_is_hashed_by_default(monkeypatch):
    _disable(monkeypatch)
    redacted = lf.safe_text("secret query")
    assert redacted["redacted"] is True
    assert redacted["chars"] == len("secret query")
    assert "secret" not in json.dumps(redacted)

    monkeypatch.setattr(settings, "langfuse_log_content", True)
    assert lf.safe_text("secret query") == "secret query"


def test_mask_otel_spans_hashes_content_attributes(monkeypatch):
    _disable(monkeypatch)
    span = SimpleNamespace(attributes={
        "langfuse.observation.input": '{"query":"secret"}',
        "langfuse.observation.output": "the answer",
        "gen_ai.prompt.0.content": "secret",
        "gen_ai.request.model": "llama-3",
        "langfuse.observation.metadata.mode": '"quick"',
    })
    result = lf._mask_otel_spans(params=SimpleNamespace(spans={("t", "s"): span}))
    patch = result.span_patches[("t", "s")]
    masked = json.dumps(patch.set_attributes)
    assert "langfuse.observation.input" in patch.set_attributes
    assert "gen_ai.prompt.0.content" in patch.set_attributes
    assert "gen_ai.request.model" not in patch.set_attributes
    assert "the answer" not in masked
    assert "secret" not in masked


def test_client_init_failure_is_fail_open(monkeypatch):
    _disable(monkeypatch)
    monkeypatch.setattr(settings, "langfuse_public_key", "pk-lf-test")
    monkeypatch.setattr(settings, "langfuse_secret_key", "sk-lf-test")

    def boom(*args, **kwargs):
        raise RuntimeError("no langfuse")

    monkeypatch.setattr("langfuse.Langfuse", boom)
    assert lf.get_client() is None
    assert lf.get_langchain_handler() is None
    lf.reset()
