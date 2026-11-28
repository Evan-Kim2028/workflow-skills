#!/usr/bin/env python3
"""Run one pi (``@mariozechner/pi-coding-agent``) headless worker.

Usage: launch_pi.py <label> <workspace> <prompt_file> <outdir> [--model M] [--tier T] [--max-seconds N]

Runs one labelled ``pi -p --mode json`` worker on the given model
(default ``river/deepseek-ai/DeepSeek-V4.1-Flash``) and reports it to
the dashboard. The label is validated with the label library and
refused with the exact fix on a bad one, and the prompt gets a
``[label: <label>]`` first line when it lacks one (the prompt is copied
to ``<outdir>/prompt-<label>.md`` with the prefix, so the original is
never modified). ``stdin`` is closed: pi hangs otherwise.

``run_worker.py`` (``kind: pi``) passes the registry tier name with
``--tier``, so a DeepSeek run reads ``pi-deepseek-flash`` instead of
the bare harness name. Without ``--tier`` the tier comes from the
model family.

The brief goes in the system prompt: the launcher passes the local prompt
file with ``--append-system-prompt``, and pi reads that file's contents.
Pi rebuilds the system prompt every turn and compaction never summarises
it, so a long run keeps its scope rules and verdict format. The only user
message points at the brief.

Writes, in ``outdir``:

  <outdir>/pi-sessions.tsv          label, session_id, start epoch, model, tier
  <outdir>/stream-<label>.ndjson    raw NDJSON event stream
  <outdir>/out-<label>.md           final assistant text
  <outdir>/err-<label>.log          stderr
  <outdir>/running/<label>          "<pid>\\t<model>" while the run is live
  <outdir>/QUOTA-<label>            only on quota/credit exhaustion
  <state-dir>/generic.jsonl         one start, one usage per assistant
                                    message, one finish line (run id
                                    ``pi:<session>:<label>``)

Quota/credit exhaustion (an HTTP 402 with a JSON error body, or a
rate-limit 429 the run never recovered from) finishes ``died_early``
with verdict ``BLOCKED`` and writes ``QUOTA-<label>`` naming the model
and label, so the lead knows to swap the API key. A transient 429 pi
auto-retried past is not quota: the summary line records it as
``rate_limit_retries=<n>``. ``outdir`` is registered in
``run-dirs.txt`` like ``run_worker.py`` does.

Every run is wall-clock bounded (default 3600 s, ``--max-seconds`` wins
over ``PI_MAX_SECONDS`` wins over the default; ``run_worker.py``
forwards the tier's ``max_seconds`` field as ``--max-seconds``). Past
the deadline the child's process group is killed (SIGTERM, then SIGKILL
for survivors) and a ``TIMEOUT`` line goes to the err log; the status
is ``died_early``. The pi CLI has no turn-cap flag (checked
``pi --help``), so the wall clock is the only bound: it also ends a
compaction loop that never finishes a turn.

Stdout is the worker's final assistant text (its first line is the
PASS/PARTIAL/BLOCKED verdict), so the ``out-<label>.md`` file
``run_worker.py`` captures from stdout is the real report and
``dispatch.verdict_of`` reads the true verdict. The one-line launcher
summary goes to stderr, like ``launch_codex.py``.

The manifest's fifth cell is the tier: ``run_worker.py`` passes the
registry tier name with ``--tier``, so the dashboard reads the tier
instead of the bare harness name.
"""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve()
ROOT = HERE.parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from dash import labels as label_lib  # noqa: E402
from dash import logfilter  # noqa: E402
from dash.sources import pi as pi_source  # noqa: E402
from dash.sources.manifests import parent_session_from_pad  # noqa: E402

DEFAULT_MODEL = "river/deepseek-ai/DeepSeek-V4.1-Flash"
#: Wall-clock bound for a pi run when neither ``--max-seconds`` nor
#: ``PI_MAX_SECONDS`` says otherwise. The pi CLI has no turn-cap flag,
#: so this deadline is the only bound on a looping or compacting run.
DEFAULT_MAX_SECONDS = 3600
#: Env override for the wall-clock bound. ``--max-seconds`` wins over it.
PI_MAX_SECONDS_ENV = "PI_MAX_SECONDS"
#: Grace between the SIGTERM and the SIGKILL of an over-deadline group.
_KILL_GRACE_S = 5.0
BRIEF_MESSAGE = (
    "Do the task described in the Task brief in your system prompt. Your final message is the report."
)
USAGE = "usage: launch_pi.py <label> <workspace> <prompt_file> <outdir> [--model M] [--tier T] [--max-seconds N]"


def _positive_seconds(raw, source: str) -> int:
    """Whole positive seconds from a ``--max-seconds`` or env value, else ValueError."""
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        raise ValueError(f"{source} {raw!r} is not a number of seconds")
    if value <= 0:
        raise ValueError(f"{source} {raw!r} is not a positive number of seconds")
    return value


def max_seconds_of(flag_value=None, environ=None) -> int:
    """Wall-clock budget for one run: ``--max-seconds``, else ``PI_MAX_SECONDS``, else 3600.

    Garbage in the flag or the env raises ValueError naming the source;
    an empty env value is the same as unset.
    """
    if flag_value is not None:
        return _positive_seconds(flag_value, "--max-seconds")
    env = (environ if environ is not None else os.environ).get(PI_MAX_SECONDS_ENV, "")
    if (env or "").strip():
        return _positive_seconds(env.strip(), PI_MAX_SECONDS_ENV)
    return DEFAULT_MAX_SECONDS


def kill_process_group(pid, se, max_seconds) -> bool:
    """SIGTERM the child's process group, SIGKILL what survives; every step is a ``TIMEOUT`` line on ``se``.

    Returns True when the group is confirmed gone. The child must be a
    group leader (``run_pi`` starts it with ``new_session=True``), so this
    never signals the launcher itself. The detached filter lives in its
    own session and survives to flush the stream.
    """
    try:
        pgid = os.getpgid(pid)
    except (OSError, TypeError) as exc:
        se.write(
            f"TIMEOUT after {max_seconds} seconds: "
            f"no process group for pid {pid} ({exc}); assuming it already exited\n"
        )
        se.flush()
        return False
    se.write(f"TIMEOUT after {max_seconds} seconds: sent SIGTERM to process group {pgid}\n")
    se.flush()
    try:
        os.killpg(pgid, signal.SIGTERM)
    except OSError as exc:
        se.write(f"TIMEOUT after {max_seconds} seconds: SIGTERM to process group {pgid} failed ({exc})\n")
        se.flush()
        return False
    deadline = time.monotonic() + _KILL_GRACE_S
    while time.monotonic() < deadline:
        try:
            os.killpg(pgid, 0)
        except OSError:
            se.write(f"TIMEOUT after {max_seconds} seconds: killed the pi process group\n")
            se.flush()
            return True
        time.sleep(0.2)
    se.write(
        f"TIMEOUT after {max_seconds} seconds: "
        f"process group {pgid} survived SIGTERM; sent SIGKILL\n"
    )
    se.flush()
    try:
        os.killpg(pgid, signal.SIGKILL)
    except OSError as exc:
        se.write(f"TIMEOUT after {max_seconds} seconds: SIGKILL to process group {pgid} failed ({exc})\n")
        se.flush()
        return False
    deadline = time.monotonic() + _KILL_GRACE_S
    while time.monotonic() < deadline:
        try:
            os.killpg(pgid, 0)
        except OSError:
            se.write(f"TIMEOUT after {max_seconds} seconds: killed the pi process group\n")
            se.flush()
            return True
        time.sleep(0.2)
    se.write(
        f"TIMEOUT after {max_seconds} seconds: "
        f"process group {pgid} still present after SIGKILL\n"
    )
    se.flush()
    return False

_UUID = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)

#: A provider status code of 402 or 429 in an assistant ``errorMessage``:
#: ``HTTP 429``, ``status 402``, ``"status": 429``, ``code 429``, or a leading
#: ``429:`` (River's form). Lowercased text; a bare number elsewhere is not a status.
_STATUS_CODE = re.compile(r'(?:^|\bhttp[ /]?|\bstatus"?\s*[:=]?\s*|\bcode"?\s*[:=]?\s*)(402|429)\b')

#: A JSON object body (``{"message": ...``), the structured half of a provider error.
_JSON_BODY = re.compile(r'\{\s*"[^"]+"\s*:')

#: Morph's rate-limit text, returned as a plain error line with no JSON body.
_MORPH_RATE_LIMIT = "rate limit exceeded"


def _status_with_body(text: str, code: str) -> bool:
    """True when the text names HTTP ``code`` and carries a JSON error body."""
    return any(m.group(1) == code for m in _STATUS_CODE.finditer(text)) and bool(_JSON_BODY.search(text))


def tier_of(model: str | None) -> str:
    """Tier for a pi model: deepseek for DeepSeek, glm for GLM, beam for Reflection Beam.

    ``run_worker.py`` passes the registry tier and that wins; this is
    the fallback for a direct launch.
    """
    text = (model or "").lower()
    if "glm" in text:
        return "glm"
    if "beam" in text:
        return "beam"
    return "deepseek"


def validate_label(label: str) -> str | None:
    """Return a one-line fix when ``label`` is weak, else None."""
    try:
        verdict = label_lib.check(label)
    except Exception:
        return None
    if verdict.get("ok"):
        return None
    return verdict.get("fix") or "use a ws<N>-<plan|exec|review|coord>-<slug> label"


def ensure_label_prefix(prompt: str, label: str) -> str:
    """Prepend ``[label: <label>]`` when the prompt lacks it."""
    if prompt.startswith(f"[label: {label}]"):
        return prompt
    return f"[label: {label}]\n{prompt}"


def _event_text(ev) -> str:
    """Lowercased error text of one assistant message_end summary."""
    return (str(ev.get("error") or "") + " " + str(ev.get("stop") or "")).lower()


def _credit_hit(text: str) -> bool:
    """HTTP 402 with a JSON error body: credit or quota exhausted, never transient."""
    return _status_with_body(text, "402")


def _rate_limit_hit(text: str) -> bool:
    """HTTP 429 with a JSON error body, or Morph's ``Rate limit exceeded`` text."""
    return _status_with_body(text, "429") or _MORPH_RATE_LIMIT in text


def _recovered(events: list[dict], index: int) -> bool:
    """A successful assistant message_end follows ``events[index]``."""
    return any(not str(later.get("error") or "") for later in events[index + 1 :])


def quota_hit(events) -> bool:
    """Quota/credit exhaustion from the ordered assistant message_end events.

    Credit exhaustion is an HTTP 402 with a JSON error body: an immediate
    quota hit, even when a later message recovered. A rate-limit 429 (with
    a JSON error body, or Morph's ``rate limit exceeded`` text) counts
    only when the run never recovered: it is the last assistant
    message_end, or no successful assistant message_end follows it, which
    is the empty-final-text case. pi auto-retries a transient 429 and
    finishes normally, so a 429 with a later successful message is a
    retry (``rate_limit_retries``), not quota.
    """
    events = list(events)
    for index, ev in enumerate(events):
        text = _event_text(ev)
        if _credit_hit(text):
            return True
        if _rate_limit_hit(text) and not _recovered(events, index):
            return True
    return False


def rate_limit_retries(events) -> int:
    """Transient rate-limit 429s pi auto-retried past (recovered runs)."""
    events = list(events)
    return sum(
        1
        for index, ev in enumerate(events)
        if _rate_limit_hit(_event_text(ev)) and _recovered(events, index)
    )


def assistant_events(raw: bytes) -> list[dict]:
    """Every assistant ``message_end`` in stream order, errors included.

    Each item is ``{"error": errorMessage-or-None, "stop": stopReason}``;
    an empty ``error`` marks a successful message, the recovery signal
    that separates a transient auto-retried 429 from quota exhaustion.
    """
    out = []
    for line in (raw or b"").split(b"\n"):
        if not line.strip():
            continue
        try:
            obj = json.loads(line.decode("utf-8", "replace"))
        except ValueError:
            continue
        if not isinstance(obj, dict) or obj.get("type") != "message_end":
            continue
        message = obj.get("message") if isinstance(obj.get("message"), dict) else {}
        if message.get("role") != "assistant":
            continue
        out.append(
            {
                "error": message.get("errorMessage"),
                "stop": message.get("stopReason"),
            }
        )
    return out


#: Longest first: the alternation must try ``APPROVE_WITH_CHANGES`` before
#: ``APPROVE``, or the shorter word would win the match.
VERDICT_WORDS = (
    "APPROVE_WITH_CHANGES",
    "APPROVE_WITH_NITS",
    "REQUEST_CHANGES",
    "APPROVE",
    "REJECT",
    "PASS",
    "PARTIAL",
    "BLOCKED",
)
#: A line that opens with a verdict word, after any non-word prefix (``**``,
#: ``- ``, ``## ``) and an optional ``verdict`` label.
VERDICT_LINE = re.compile(
    r"^\W*(?:verdict\W*)?(" + "|".join(VERDICT_WORDS) + r")\b",
    re.IGNORECASE,
)


def _verdict_word(text: str) -> str | None:
    """The first verdict word in ``text``, uppercased; None when there is none.

    A report opens with its verdict line. The line may carry markdown
    emphasis, a ``Verdict:`` label and trailing prose. A work report ends
    ``PASS``, ``PARTIAL`` or ``BLOCKED``; a review report ends ``APPROVE``,
    ``APPROVE_WITH_CHANGES`` (``APPROVE_WITH_NITS`` is the same word),
    ``REQUEST_CHANGES`` or ``REJECT``.
    """
    for line in (text or "").splitlines():
        match = VERDICT_LINE.match(line.strip())
        if match:
            return match.group(1).upper()
    return None


def verdict_of(text: str) -> str:
    """Worker verdict from the first verdict line of the final text, else ``PARTIAL``."""
    return _verdict_word(text) or "PARTIAL"


def session_id_of(raw: bytes) -> str | None:
    """Session id from the stream's ``session`` event, or None."""
    for line in (raw or b"").split(b"\n")[:8]:
        if b'"session"' not in line:
            continue
        try:
            obj = json.loads(line.decode("utf-8", "replace"))
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("type") == "session":
            sid = obj.get("id")
            if isinstance(sid, str) and sid:
                return sid
    return None


def state_dir() -> Path:
    from dash.locate import expand

    env = os.environ.get("AGENT_DASH_STATE_DIR")
    if env:
        return Path(expand(env))
    return Path.home() / ".local" / "share" / "agent-dash"


def register_run_dir(run_dir: Path) -> None:
    """Best effort: registration must never break a launch."""
    try:
        from dash.rundirs import register_run_dir as register

        register(state_dir(), run_dir)
    except Exception:
        pass


def parent_session_of(outdir) -> str | None:
    """Lead Claude session that launched this worker, or None.

    The outdir under a session scratchpad encodes it
    (``.../<session>/scratchpad/pi``); otherwise the launcher's own
    session env (``CLAUDE_SESSION_ID``, else ``CLAUDE_CODE_SESSION_ID``)
    names the launching session. Only a uuid-shaped value is ever
    returned, so a stray env value never misattributes the run.
    """
    try:
        parent = parent_session_from_pad(str(outdir))
    except Exception:
        parent = None
    if parent:
        return parent
    for env in ("CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID"):
        value = (os.environ.get(env) or "").strip()
        if value and _UUID.match(value):
            return value
    return None


def usage_line(ev, sid, label, model, ended):
    """One generic.jsonl usage line for one assistant message (no prompt text)."""
    return {
        "type": "usage",
        "session_id": sid,
        "run_id": f"pi:{sid}:{label}",
        "model": model,
        "tool": "pi",
        "message_id": ev["message_id"],
        "ts": float(ended),
        "input": ev["input"],
        "output": ev["output"],
        "cache_read": ev["cache_read"],
        "cache_write": ev["cache_write"],
        "cache_write_5m": ev["cache_write_5m"],
        "cache_write_1h": ev["cache_write_1h"],
        "reasoning": 0,
    }


def report_lines(state: Path, lines) -> None:
    """Append generic.jsonl lines. Best effort; never stores prompts."""
    try:
        state.mkdir(parents=True, exist_ok=True)
        with open(state / "generic.jsonl", "a", encoding="utf-8") as fh:
            for line in lines:
                fh.write(json.dumps(line, separators=(",", ":"), ensure_ascii=True) + "\n")
    except OSError:
        pass


def brief_args(prompt_file):
    """Carry the brief in the system prompt. ``prompt_file`` must be an absolute path."""
    return ["--append-system-prompt", str(prompt_file)]


def extension_args(extension):
    """``-e <path>`` for an extension, nothing without one."""
    return ["-e", str(extension)] if extension else []


SKILLS_ENV = "AGENTQ_PI_SKILLS"


def skills_args(environ=None):
    """``--no-skills`` unless ``AGENTQ_PI_SKILLS=1``.

    pi lists every discovered skill in the system prompt, and that list
    rides every request of every worker. Workers can still read a skill
    file by path.
    """
    environ = os.environ if environ is None else environ
    return [] if (environ.get(SKILLS_ENV) or "").strip() == "1" else ["--no-skills"]


def build_argv(label, workspace, prompt_file, outdir, model, extension=None):
    """The exact pi command line. ``stdin`` is closed by the caller."""
    return [
        "pi",
        "-p",
        "--mode",
        "json",
        "--session-dir",
        str(Path(outdir) / "sessions"),
        "--model",
        model,
        *skills_args(),
        *extension_args(extension),
        *brief_args(prompt_file),
        BRIEF_MESSAGE,
    ]


def run_pi(argv, stream, workspace, se, max_seconds=DEFAULT_MAX_SECONDS):
    """Run one pi command through the base64 filter into ``stream``.

    Returns ``(exit code, timed_out)``. Past ``max_seconds`` the child's
    process group is killed and a ``TIMEOUT`` line goes to ``se``; the
    exit code is then whatever ``wait`` reaped. The child starts in its
    own session, so the kill never signals the launcher itself.
    """
    run = logfilter.start_filtered(
        argv,
        stream,
        cwd=str(Path(workspace).expanduser()),
        stderr=se,
        stdin=subprocess.DEVNULL,
        warn=logfilter.warn_to(se),
        detached=True,
        new_session=True,
    )
    proc = run.proc
    deadline = time.monotonic() + max_seconds
    timed_out = False
    while True:
        try:
            proc.wait(timeout=max(0.0, deadline - time.monotonic()))
            break
        except subprocess.TimeoutExpired:
            if time.monotonic() >= deadline:
                kill_process_group(proc.pid, se, max_seconds)
                timed_out = True
                break
    rc = run.wait()
    return rc, timed_out


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    model = DEFAULT_MODEL
    tier = None
    max_seconds_flag = None
    for flag in ("--model", "--tier", "--max-seconds"):
        if flag not in argv:
            continue
        at = argv.index(flag)
        if at + 1 >= len(argv):
            print(USAGE, file=sys.stderr)
            return 2
        if flag == "--model":
            model = argv[at + 1]
        elif flag == "--tier":
            tier = argv[at + 1].strip() or None
        else:
            max_seconds_flag = argv[at + 1]
        del argv[at : at + 2]
    if len(argv) != 4:
        if len(argv) > 4:
            print(
                f"unsupported extra args: {' '.join(argv[4:])}; "
                "launch_pi.py takes only --model, --tier and --max-seconds",
                file=sys.stderr,
            )
        else:
            print(USAGE, file=sys.stderr)
        return 2
    label, workspace, prompt_file, outdir = argv
    try:
        max_seconds = max_seconds_of(max_seconds_flag)
    except ValueError as exc:
        print(f"bad wall-clock bound: {exc}", file=sys.stderr)
        return 2
    tier = tier or tier_of(model)
    fix = validate_label(label)
    if fix is not None:
        print(f"label refused: {fix}", file=sys.stderr)
        return 2

    for key in ("PYTEST_XDIST_AUTO_NUM_WORKERS", "LOR_CI_XDIST"):
        if not (os.environ.get(key) or "").strip():
            os.environ[key] = "2"
    out = Path(outdir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "running").mkdir(parents=True, exist_ok=True)
    register_run_dir(out)

    prompt_text = Path(prompt_file).read_text(encoding="utf-8")
    local_prompt = (out / f"prompt-{label}.md").resolve()
    local_prompt.write_text(ensure_label_prefix(prompt_text, label), encoding="utf-8")

    stream = out / f"stream-{label}.ndjson"
    err = out / f"err-{label}.log"
    started = int(time.time())
    run_id = f"running/{label}"
    (out / run_id).write_text(f"{os.getpid()}\t{model}", encoding="utf-8")
    rc = 0
    timed_out = False
    with open(err, "a") as se:
        se.write(f"--- pi launch label {label} model {model} at {started}\n")
        se.flush()
        rc, timed_out = run_pi(
            build_argv(label, workspace, local_prompt, out, model),
            stream,
            workspace,
            se,
            max_seconds,
        )
    try:
        os.unlink(out / run_id)
    except FileNotFoundError:
        pass

    raw = stream.read_bytes() if stream.exists() else b""
    assistant = assistant_events(raw)
    quota = quota_hit(assistant)
    retries = rate_limit_retries(assistant)
    sid = session_id_of(raw) or str(uuid.uuid4())
    events = pi_source.parse_stream(raw, sid, default_model=model)
    text = pi_source.final_text(raw)
    ended = int(time.time())

    (out / f"out-{label}.md").write_text(text if text.strip() else "", encoding="utf-8")
    manifest = out / "pi-sessions.tsv"
    with open(manifest, "a", encoding="utf-8") as fh:
        if manifest.stat().st_size == 0:
            fh.write("label\tsession_id\tstarted_epoch\tmodel\ttier\n")
        fh.write(f"{label}\t{sid}\t{started}\t{model}\t{tier}\n")

    if quota:
        (out / f"QUOTA-{label}").write_text(f"model\t{model}\nlabel\t{label}\n", encoding="utf-8")
        verdict, status = "BLOCKED", "died_early"
    else:
        verdict = verdict_of(text)
        status = "done" if rc == 0 and text.strip() and not timed_out else "died_early"

    parent = parent_session_of(out)
    lines = [
        {
            "type": "run",
            "label": label,
            "run_id": f"pi:{sid}:{label}",
            "model": model,
            "tier": tier,
            "harness": "pi",
            "session_id": sid,
            "parent_session_id": parent,
            "status": "running",
            "started_at": float(started),
        }
    ]
    for ev in events:
        lines.append(usage_line(ev, sid, label, model, ended))
    lines.append(
        {
            "type": "run",
            "label": label,
            "run_id": f"pi:{sid}:{label}",
            "model": model,
            "tier": tier,
            "harness": "pi",
            "session_id": sid,
            "parent_session_id": parent,
            "status": status,
            "verdict": verdict,
            "ended_at": float(ended),
            "resumed_from": None,
        }
    )
    report_lines(state_dir(), lines)
    summary = (
        f"launched pi {label} model {model} status {status} verdict {verdict}"
        f" rate_limit_retries={retries}"
    )
    if timed_out:
        summary += f" timeout_after_s={max_seconds}"
    print(summary, file=sys.stderr)
    if text.strip():
        sys.stdout.write(text if text.endswith("\n") else text + "\n")
    return 0 if status == "done" and rc == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
