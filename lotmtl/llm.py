"""The model layer: one request shape, two ways to send it, and a fake for tests.

Every stage builds a `Request`: a static system prompt, one user message, and
optionally a JSON schema for structured output. It can go

* through Claude Code on your Claude plan (`ClaudeCodeBackend`, the default), or
* through the Claude API, billed per token (`ClaudeBackend`), where it can also
  be queued in a Message Batch at half price.
"""
from __future__ import annotations

import json
import re
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from typing import Callable, Iterator, Protocol

# Models that accept the server-side refusal fallback (beta). On a policy decline
# the API re-runs the request on a fallback model it picks, inside the same call.
_FALLBACK_MODELS = ("claude-opus-5-6", "claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5",
                    "claude-fable-5-2", "claude-fable-5-1")
_FALLBACK_BETA = "server-side-fallback-2026-07-01"


class ModelError(RuntimeError):
    """A request that came back unusable (refusal, truncation, empty)."""


class RetryLater(ModelError):
    """The request itself was fine, but can't be served now. `reset_at` is the Unix time to try
    again, if known. Never a failure of the chapter it was for."""

    def __init__(self, message: str, reset_at: float | None = None):
        super().__init__(message)
        self.reset_at = reset_at


class UsageLimitError(RetryLater):
    """The plan's usage limit was reached; `reset_at` is when it resets."""


class UnreachableError(RetryLater):
    """Claude couldn't be reached: no connection, or (`answered`) a fault at its end."""

    def __init__(self, message: str, reset_at: float | None = None, answered: bool = False):
        super().__init__(message, reset_at)
        self.answered = answered


class BackendSetupError(ModelError):
    """Every request will fail the same way (not signed in, unknown model, no
    `claude` command): stop the run instead of failing each chapter."""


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

    def json(self) -> dict:
        try:
            data = json.loads(self.text)
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise ModelError(f"the reply wasn't in the form asked for: {self.text.strip()[:80]!r}")
        return data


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
    """Claude through the Claude API, with the official Anthropic SDK.

    Credentials come from the environment the usual way: `ant auth login`, or
    ANTHROPIC_API_KEY. Requests stream, because a chapter's translation is long.
    """

    def __init__(self, refusal_fallback: bool = True):
        import anthropic  # imported here so tests and dry runs don't need it

        self.anthropic = anthropic
        self.client = anthropic.Anthropic()
        self.refusal_fallback = refusal_fallback

    def complete(self, req: Request) -> Reply:
        try:
            return self._complete(req)
        except self.anthropic.APIConnectionError as e:
            raise UnreachableError(f"Claude couldn't be reached: {e}") from None
        except self.anthropic.InternalServerError as e:
            raise UnreachableError(f"Claude had a fault: {e}", answered=True) from None

    def _complete(self, req: Request) -> Reply:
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


_RESET_EPOCH = re.compile(r"\|(\d{10})\b")
_RESET_CLOCK = re.compile(r"resets?\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)", re.I)
_LIMIT_TEXT = re.compile(r"usage limit|rate limit|limit reached|hit your limit|out of (?:extra )?usage", re.I)
_AUTH_TEXT = re.compile(r"/login|not logged in|log ?in again|authenticat|invalid api key|oauth", re.I)

_DOWN_TEXT = re.compile(r"ECONN[A-Z]+|ENOTFOUND|ETIMEDOUT|EAI_AGAIN|ENETUNREACH|EHOSTUNREACH|fetch failed|socket hang up"
                        r"|connection (?:error|refused|reset|closed|timed out)|unable to connect|request timed out"
                        r"|overloaded|API Error: 5\d\d", re.I)


def parse_reset(text: str, now: float | None = None) -> float | None:
    """Best guess at when a usage limit resets, from the limit message."""
    m = _RESET_EPOCH.search(text)
    if m:
        return float(m.group(1))
    m = _RESET_CLOCK.search(text)
    if m:
        now = time.time() if now is None else now
        hour = int(m.group(1)) % 12 + (12 if m.group(3).lower() == "pm" else 0)
        lt = time.localtime(now)
        target = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, hour,
                              int(m.group(2) or 0), 0, 0, 0, -1))
        return target + 86400 if target <= now else target
    return None


class ClaudeCodeBackend:
    """Claude through the Claude Code CLI (`claude -p`), on a Claude plan.

    Each request is one non-interactive Claude Code call, signed in the way Claude
    Code on this computer is signed in (normally your Claude plan), so it counts
    against the plan's usage instead of being billed per token. Each call runs:

    * with the stage's own system prompt in place of Claude Code's,
    * with no tools, so the model can only answer,
    * in --safe-mode, so your CLAUDE.md files, plugins, hooks and MCP servers stay
      out of the prompt (sign-in and model selection work as usual; --bare would
      also strip them but only accepts an API key),
    * in an empty scratch directory, without saving a session.

    The prompt goes in on stdin; the reply comes back as JSON. There are no
    Message Batches on a plan, so `submit_batch` refuses.
    """

    def __init__(self, claude_bin: str = "claude", timeout: float = 1800, extra_args=()):
        self.claude_bin = claude_bin
        self.timeout = timeout
        self.extra_args = list(extra_args)
        self.workdir = tempfile.mkdtemp(prefix="lotmtl-claude-")

    def command(self, req: Request) -> list[str]:
        cmd = [self.claude_bin, "-p", "--output-format", "json", "--safe-mode",
               "--model", req.model, "--system-prompt", req.system,
               "--tools", "", "--no-session-persistence"]
        if req.effort:
            cmd += ["--effort", req.effort]
        if req.schema:
            cmd += ["--json-schema", json.dumps(req.schema)]
        return cmd + self.extra_args

    def complete(self, req: Request) -> Reply:
        try:
            proc = subprocess.run(self.command(req), input=req.user, capture_output=True,
                                  text=True, timeout=self.timeout, cwd=self.workdir)
        except FileNotFoundError:
            raise BackendSetupError(
                f"`{self.claude_bin}` not found; install Claude Code and sign in with `claude`, "
                "or set claude_bin in project.toml") from None
        except subprocess.TimeoutExpired:
            raise ModelError(f"claude -p took longer than {self.timeout:.0f}s") from None
        return self.parse(proc.stdout, proc.stderr, proc.returncode, req.model)

    @staticmethod
    def parse(stdout: str, stderr: str, returncode: int, model: str) -> Reply:
        try:
            d = json.loads(stdout)
        except json.JSONDecodeError:
            tail = (stderr or stdout).strip()[-400:]
            if _LIMIT_TEXT.search(tail):
                raise UsageLimitError(tail, parse_reset(tail)) from None
            if _AUTH_TEXT.search(tail):
                raise BackendSetupError(f"Claude Code isn't signed in: {tail}") from None
            if _DOWN_TEXT.search(tail):
                raise UnreachableError(tail) from None
            raise ModelError(f"claude -p exited {returncode} without a JSON result: {tail}") from None
        text = d.get("result") or ""
        status = d.get("api_error_status")
        if d.get("is_error"):
            if status == 429 or _LIMIT_TEXT.search(text):
                raise UsageLimitError(text or "usage limit reached", parse_reset(text))
            if status in (401, 403) or _AUTH_TEXT.search(text):
                raise BackendSetupError(f"Claude Code isn't signed in or allowed: {text}")
            if status == 404:
                raise BackendSetupError(text or f"unknown model {model}")
            if (status or 0) >= 500 or (not status and _DOWN_TEXT.search(text)):
                raise UnreachableError(text or f"error {status}",
                                       answered=bool(status) or bool(re.search(r"API Error: 5\d\d|overloaded", text, re.I)))
            raise ModelError(text or f"claude -p error ({d.get('subtype')})")
        if d.get("stop_reason") == "refusal":
            raise ModelError("model declined the request")
        if d.get("stop_reason") == "max_tokens":
            raise ModelError("output hit the length limit before finishing")
        if d.get("structured_output") is not None:
            text = json.dumps(d["structured_output"], ensure_ascii=False)
        if not text.strip():
            raise ModelError("empty reply from claude -p")
        used = next(iter(d.get("modelUsage") or {}), model)
        return Reply(text=text, model=used, usage=_usage_dict(d.get("usage") or {}))

    def submit_batch(self, items):
        raise BackendSetupError("Message Batches need the API backend; on a Claude plan, "
                                "run without --batch")

    def batch_state(self, batch_id):
        raise BackendSetupError("Message Batches need the API backend")

    def batch_results(self, batch_id):
        raise BackendSetupError("Message Batches need the API backend")


def _usage_dict(u: dict) -> dict:
    return {"input": u.get("input_tokens", 0) or 0, "output": u.get("output_tokens", 0) or 0,
            "cache_read": u.get("cache_read_input_tokens", 0) or 0,
            "cache_write": u.get("cache_creation_input_tokens", 0) or 0}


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
