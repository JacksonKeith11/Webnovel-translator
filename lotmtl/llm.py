"""The model layer: one request shape, a Claude backend, and a fake for tests.

Every stage builds a `Request`: a static system prompt (cached), one user
message, and optionally a JSON schema for structured output. The same request
can be sent now (`complete`) or queued in a Message Batch at half price.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Callable, Iterator, Protocol

# Models that accept the server-side refusal fallback (beta). On a policy decline
# the API re-runs the request on a fallback model it picks, inside the same call.
_FALLBACK_MODELS = ("claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5",
                    "claude-fable-5-2", "claude-fable-5-1")
_FALLBACK_BETA = "server-side-fallback-2026-07-01"


class ModelError(RuntimeError):
    """A request that came back unusable (refusal, truncation, empty)."""


@dataclass
class Request:
    model: str
    system: str
    user: str
    max_tokens: int = 32000
    effort: str | None = None
    schema: dict | None = None     # JSON schema for structured output

    def params(self) -> dict:
        p: dict = {
            "model": self.model,
            "max_tokens": self.max_tokens,
            # The system prompt is the same for every chapter of a stage, so it is
            # marked for caching; the per-chapter material comes after it.
            "system": [{"type": "text", "text": self.system,
                        "cache_control": {"type": "ephemeral"}}],
            "messages": [{"role": "user", "content": self.user}],
        }
        oc: dict = {}
        if self.effort:
            oc["effort"] = self.effort
        if self.schema:
            oc["format"] = {"type": "json_schema", "schema": self.schema}
        if oc:
            p["output_config"] = oc
        return p


@dataclass
class Reply:
    text: str
    model: str
    usage: dict = field(default_factory=dict)  # input, output, cache_read, cache_write

    def json(self):
        return json.loads(self.text)


def _usage(u) -> dict:
    if u is None:
        return {}
    return {
        "input": getattr(u, "input_tokens", 0) or 0,
        "output": getattr(u, "output_tokens", 0) or 0,
        "cache_read": getattr(u, "cache_read_input_tokens", 0) or 0,
        "cache_write": getattr(u, "cache_creation_input_tokens", 0) or 0,
    }


def reply_from_message(msg) -> Reply:
    """Turn an API message into a Reply, refusing anything that isn't a full answer."""
    if msg.stop_reason == "refusal":
        details = getattr(msg, "stop_details", None)
        cat = getattr(details, "category", None) if details else None
        raise ModelError(f"model declined the request (category: {cat})")
    if msg.stop_reason == "max_tokens":
        raise ModelError("output hit max_tokens before finishing")
    text = "".join(b.text for b in msg.content if getattr(b, "type", "") == "text")
    if not text.strip():
        raise ModelError(f"empty reply (stop_reason: {msg.stop_reason})")
    return Reply(text=text, model=getattr(msg, "model", ""), usage=_usage(msg.usage))


class Backend(Protocol):
    def complete(self, req: Request) -> Reply: ...
    def submit_batch(self, items: list[tuple[str, Request]]) -> str: ...
    def batch_state(self, batch_id: str) -> tuple[str, dict]: ...
    def batch_results(self, batch_id: str) -> Iterator[tuple[str, Reply | Exception]]: ...


class ClaudeBackend:
    """Claude through the official Anthropic SDK.

    Credentials come from the environment the usual way: `ant auth login`, or
    ANTHROPIC_API_KEY. Requests stream, because a chapter's translation is long.
    """

    def __init__(self, refusal_fallback: bool = True):
        import anthropic  # imported here so tests and dry runs don't need it

        self.anthropic = anthropic
        self.client = anthropic.Anthropic()
        self.refusal_fallback = refusal_fallback

    def complete(self, req: Request) -> Reply:
        params = req.params()
        if self.refusal_fallback and req.model in _FALLBACK_MODELS:
            with self.client.beta.messages.stream(
                **params, betas=[_FALLBACK_BETA], fallbacks="default"
            ) as stream:
                msg = stream.get_final_message()
        else:
            with self.client.messages.stream(**params) as stream:
                msg = stream.get_final_message()
        return reply_from_message(msg)

    def submit_batch(self, items: list[tuple[str, Request]]) -> str:
        from anthropic.types.message_create_params import MessageCreateParamsNonStreaming
        from anthropic.types.messages.batch_create_params import Request as BatchRequest

        # Batches take neither streaming nor the refusal fallback; a refused item
        # is reported on collect and can be re-run directly.
        batch = self.client.messages.batches.create(requests=[
            BatchRequest(custom_id=cid, params=MessageCreateParamsNonStreaming(**r.params()))
            for cid, r in items
        ])
        return batch.id

    def batch_state(self, batch_id: str) -> tuple[str, dict]:
        b = self.client.messages.batches.retrieve(batch_id)
        c = b.request_counts
        return b.processing_status, {
            "processing": c.processing, "succeeded": c.succeeded, "errored": c.errored,
            "canceled": c.canceled, "expired": c.expired,
        }

    def batch_results(self, batch_id: str) -> Iterator[tuple[str, Reply | Exception]]:
        for r in self.client.messages.batches.results(batch_id):
            kind = r.result.type
            if kind == "succeeded":
                try:
                    yield r.custom_id, reply_from_message(r.result.message)
                except ModelError as e:
                    yield r.custom_id, e
            elif kind == "errored":
                err = r.result.error.error
                yield r.custom_id, ModelError(f"{err.type}: {getattr(err, 'message', '')}")
            else:
                yield r.custom_id, ModelError(f"batch item {kind}")


class FakeBackend:
    """A scripted backend for tests: `handler(request) -> text`."""

    def __init__(self, handler: Callable[[Request], str]):
        self.handler = handler
        self.requests: list[Request] = []
        self._batches: dict[str, list[tuple[str, Request]]] = {}

    def complete(self, req: Request) -> Reply:
        self.requests.append(req)
        text = self.handler(req)
        return Reply(text=text, model=req.model,
                     usage={"input": len(req.user), "output": len(text)})

    def submit_batch(self, items):
        bid = f"fakebatch_{len(self._batches) + 1}"
        self._batches[bid] = list(items)
        return bid

    def batch_state(self, batch_id):
        return "ended", {"succeeded": len(self._batches[batch_id])}

    def batch_results(self, batch_id):
        for cid, req in self._batches[batch_id]:
            try:
                yield cid, self.complete(req)
            except Exception as e:  # noqa: BLE001 - passed through like the API does
                yield cid, e
