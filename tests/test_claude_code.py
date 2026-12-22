"""The Claude Code (plan) backend, against a fake `claude` executable, and the
runner's handling of usage limits. No real model is called."""
import json
import os
import stat
import sys
import textwrap

import pytest

from lotmtl.llm import (BackendSetupError, ClaudeCodeBackend, FakeBackend, ModelError, Reply, Request,
                        UnreachableError, UsageLimitError, parse_reset)
from lotmtl.runner import run_direct
from lotmtl.stages import make_stage

FAKE = textwrap.dedent("""\
    #!{python}
    import json, os, sys
    args = sys.argv[1:]
    prompt = sys.stdin.read()
    with open(os.environ["FAKE_CLAUDE_LOG"], "a") as f:
        f.write(json.dumps({{"args": args, "stdin": prompt, "cwd": os.getcwd()}}) + "\\n")
    mode = os.environ.get("FAKE_CLAUDE_MODE", "ok")
    base = {{"type": "result", "subtype": "success", "is_error": False, "stop_reason": "end_turn",
            "usage": {{"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 100,
                      "cache_creation_input_tokens": 0}},
            "modelUsage": {{args[args.index("--model") + 1]: {{}}}}}}
    if mode == "ok":
        base["result"] = "echo: " + prompt
    elif mode == "schema":
        base["result"] = '{{"n": 7}}'
        base["structured_output"] = {{"n": 7}}
    elif mode == "limit":
        base.update(is_error=True, api_error_status=429,
                    result="Claude usage limit reached|1767225600")
    elif mode == "auth":
        base.update(is_error=True, api_error_status=401,
                    result="Invalid API key · Please run /login")
    elif mode == "model":
        base.update(is_error=True, api_error_status=404, result="There's an issue with the model")
    elif mode == "garbage":
        print("something went wrong", file=sys.stderr)
        sys.exit(1)
    print(json.dumps(base))
""")


@pytest.fixture
def fake_claude(tmp_path, monkeypatch):
    path = tmp_path / "claude"
    path.write_text(FAKE.format(python=sys.executable))
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    log = tmp_path / "calls.jsonl"
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(log))

    def calls():
        return [json.loads(line) for line in log.read_text().splitlines()]
    return str(path), calls


def test_request_shape(fake_claude, monkeypatch):
    path, calls = fake_claude
    b = ClaudeCodeBackend(path)
    r = b.complete(Request("claude-opus-5-5", "SYSTEM TEXT", "用户内容 user text", effort="medium"))
    assert r.text == "echo: 用户内容 user text"           # prompt goes in on stdin, UTF-8 intact
    assert r.model == "claude-opus-5-5"
    assert r.usage == {"input": 10, "output": 5, "cache_read": 100, "cache_write": 0}
    c = calls()[0]
    a = c["args"]
    assert a[:4] == ["-p", "--output-format", "json", "--safe-mode"]
    assert a[a.index("--system-prompt") + 1] == "SYSTEM TEXT"
    assert a[a.index("--tools") + 1] == ""                 # no tools: it can only answer
    assert a[a.index("--effort") + 1] == "medium"
    assert "--no-session-persistence" in a and "--json-schema" not in a
    assert c["cwd"] == b.workdir and os.listdir(b.workdir) == []  # an empty scratch folder


def test_structured_output(fake_claude, monkeypatch):
    path, calls = fake_claude
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "schema")
    r = ClaudeCodeBackend(path).complete(Request("m", "s", "u", schema={"type": "object"}))
    assert r.json() == {"n": 7}
    a = calls()[0]["args"]
    assert json.loads(a[a.index("--json-schema") + 1]) == {"type": "object"}


@pytest.mark.parametrize("mode,exc", [("limit", UsageLimitError), ("auth", BackendSetupError),
                                      ("model", BackendSetupError), ("garbage", ModelError)])
def test_errors(fake_claude, monkeypatch, mode, exc):
    path, _ = fake_claude
    monkeypatch.setenv("FAKE_CLAUDE_MODE", mode)
    with pytest.raises(exc) as ei:
        ClaudeCodeBackend(path).complete(Request("m", "s", "u"))
    if mode == "limit":
        assert ei.value.reset_at == 1767225600.0


def test_missing_binary():
    with pytest.raises(BackendSetupError, match="not found"):
        ClaudeCodeBackend("/nonexistent/claude").complete(Request("m", "s", "u"))


def test_no_batches():
    with pytest.raises(BackendSetupError):
        ClaudeCodeBackend("claude").submit_batch([])


def test_parse_reset_clock():
    # 3pm "today" relative to a fixed local time of 10:00
    import time
    base = time.mktime((2026, 1, 5, 10, 0, 0, 0, 0, -1))
    assert parse_reset("limit reached · resets 3pm", base) == base + 5 * 3600
    assert parse_reset("resets 9am", base) == base + 23 * 3600   # already past: tomorrow
    assert parse_reset("nothing here", base) is None


# --------------------------------------------------------------- runner and limits

def translator(limit_after: int, reset_at=2000.0):
    """A fake that translates, but reports a usage limit after `limit_after` calls
    until the clock passes `reset_at`."""
    from tests.test_pipeline import handler
    state = {"calls": 0, "clock": 1000.0}

    def h(req):
        state["calls"] += 1
        if state["calls"] > limit_after and state["clock"] < reset_at:
            raise UsageLimitError("usage limit reached", reset_at)
        return handler(req)
    return h, state


def test_limit_waits_and_resumes(cfg, store):
    h, state = translator(limit_after=2)
    slept = []

    def sleep(sec):
        slept.append(sec)
        state["clock"] += sec
    stats = run_direct(make_stage("translate", cfg, store), store.chapters(), FakeBackend(h),
                       log=lambda *a: None, sleep=sleep, now=lambda: state["clock"])
    assert stats.done == 5 and not stats.failed and stats.waits == 1
    assert slept == [1060.0]   # until the reset, plus a minute's margin
    assert len(store.outputs("translate")) == 5


def test_limit_without_waiting_leaves_rest_pending(cfg, store):
    h, _ = translator(limit_after=2)
    tr = make_stage("translate", cfg, store)
    stats = run_direct(tr, store.chapters(), FakeBackend(h), log=lambda *a: None,
                       wait_on_limit=False)
    assert stats.done == 2 and not stats.failed and "usage limit" in stats.stopped
    assert stats.later.reset_at == 2000.0
    assert len(tr.pending(store.chapters())) == 3        # same command picks these up later


def test_should_stop_pauses_between_chapters(cfg, store):
    from tests.test_pipeline import handler
    calls = []

    def h(req):
        calls.append(1)
        return handler(req)
    tr = make_stage("translate", cfg, store)
    stats = run_direct(tr, store.chapters(), FakeBackend(h), log=lambda *a: None,
                       should_stop=lambda: len(calls) >= 2)
    assert stats.done == 2 and stats.stopped.startswith("stopped")
    assert len(tr.pending(store.chapters())) == 3


def test_setup_error_stops_the_run(cfg, store):
    calls = []

    def h(req):
        calls.append(1)
        raise BackendSetupError("not signed in")
    with pytest.raises(BackendSetupError):
        run_direct(make_stage("translate", cfg, store), store.chapters(), FakeBackend(h),
                   log=lambda *a: None)
    assert len(calls) == 1 and store.outputs("translate") == {}


def test_cli_refuses_batch_on_plan(tmp_path, monkeypatch, epub):
    from lotmtl import cli
    monkeypatch.chdir(tmp_path)
    cli.main(["init", "--no-seed"])
    cli.main(["ingest", epub])
    with pytest.raises(SystemExit, match="--batch needs the API backend"):
        cli.main(["translate", "--range", "1", "--batch"])
    with pytest.raises(SystemExit, match="Message Batches need the API backend"):
        cli.main(["batch", "status"])


@pytest.mark.parametrize("d,answered", [
    ({"result": "API Error: Connection refused (ECONNREFUSED)", "api_error_status": None}, False),
    ({"result": "API Error: Unable to connect to API (ENOTFOUND)"}, False),
    ({"result": "API Error: 529 overloaded_error", "api_error_status": 529}, True),
    ({"result": "API Error: 500 Internal server error"}, True)])
def test_no_connection_is_not_the_chapters_fault(d, answered):
    with pytest.raises(UnreachableError) as ei:
        ClaudeCodeBackend.parse(json.dumps({"is_error": True, **d}), "", 1, "m")
    assert ei.value.answered is answered


def test_a_bad_request_is_still_a_failure():
    with pytest.raises(ModelError) as ei:
        ClaudeCodeBackend.parse(json.dumps({"is_error": True, "result": "API Error: 400 prompt is too long",
                                            "api_error_status": 400}), "", 1, "m")
    assert not isinstance(ei.value, UnreachableError)


def test_json_reply():
    assert Reply('{"n": 1}', "m").json() == {"n": 1}
    for text in ("not json", "[1]", ""):
        with pytest.raises(ModelError):
            Reply(text, "m").json()
