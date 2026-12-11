"""Scratchpad manifest source.

Scans ``<scratch-root>/<encoded-cwd>/<session>/scratchpad``. A root that is
already the encoded-cwd directory counts too: a uuid child with ``scratchpad/``
is a session pad. Manifest rows become runs. A manifest TSV nested one level
under the pad (a lead child folder such as ``grokb/``) reads too, with the
pid file and the logs beside it the way a flat run folder holds them; when
the pad top and a child name the same run, the copy with the newer out file
wins. Stdout, stderr, and report files are
opened only by constructed name (``out-<label>.md``, ``err-<label>.log``,
``report-<label>.md``) inside ``muse/``, ``glm/``, ``grok/``, and ``cursor/``.
``exec/`` has no manifest; each ``out-`` / ``err-`` / ``report-`` file there
becomes a ``shell`` run. Prompt files and anything nested under worktrees are
not opened.

``cursor-sessions.tsv`` is source ``grok`` (cursor-agent). Its run id third
component is ``cursor/<label>`` so it does not collide with ``grok-sessions.tsv``.

Status uses file evidence. ``store.live_labels()`` or ``store.process_samples()``
supplies the live-process bit when core has one. Without that, an empty out
file and a non-SIGTERM error stay ``unknown`` so process.py can decide.
``out`` growth is ``size >`` the offset stored on the previous poll. The
offset slot for these paths is the last observed size, not a read cursor;
verdict text is always read from the start of the file.

``cfg`` keys match ``claude.py``: ``roots.scratchpads`` / ``scratch_root`` (default none),
``read_budgets``, ``live_window_s``, ``dir_scan_s``, ``backfill_session``,
and ``process_ttl_s`` (default 30).
"""

from __future__ import annotations

import json
import logging
import os
import re
import stat

from dash.liveness import file_shows_quota, read_pid_file
from dash.sources import realpath_memo

NAME = "manifests"
INTERVAL_S = 2

FILE_BUDGET = 4 * 1024 * 1024
TICK_BUDGET = 8 * 1024 * 1024
LIVE_WINDOW_S = 36 * 3600
DIR_SCAN_S = 3
SCAN_CAP = 64 * 1024
ERR_TAIL = 8 * 1024
TSV_CAP = 1024 * 1024
PROCESS_TTL_S = 30

# filename, source, directory, default tier
# ``grok-build-sessions.tsv`` is the registry manifest name a
# ``grok-build`` worker entry declares (e.g. ``grok-build-47``): those rows
# are Grok CLI runs too, so they read source ``glm`` and merge with the
# ``grok_cli`` source's row on ``glm:<session>:<label>``. In a registered
# flat run folder the out/err/pid files sit beside the TSV, which is how
# finished runs keep their recorded tier and out-file verdict.
_MANIFESTS = (
    ("muse-sessions.tsv", "muse", "muse", "muse"),
    ("glm-sessions.tsv", "glm", "glm", "glm"),
    ("grok-build-sessions.tsv", "glm", "glm", "glm"),
    ("grok-sessions.tsv", "grok", "grok", "grok"),
    ("cursor-sessions.tsv", "grok", "cursor", "grok"),
    ("codex-sessions.tsv", "codex", "codex", "codex"),
)
MANIFEST_NAMES = tuple(dict.fromkeys(entry[0] for entry in _MANIFESTS))
_UUID = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_VERDICT_RE = re.compile(r"^(PASS|PARTIAL|BLOCKED|VERDICT: (\w+))")
#: Mid-text Grok verdict: the token opens on a sentence-ish boundary and
#: closes on one, so ``.PASS``, ``**PASS**`` and ``verdict: PARTIAL``
#: match while lowercase prose, hyphenated words, and backticked output
#: never do.
_GROK_VERDICT_RE = re.compile(
    r"(?:^|(?<=[.!?;:\s(\[\"']))\*{0,2}(PASS|PARTIAL|BLOCKED)\*{0,2}(?=$|[\s.!?,;:)\]\"'])"
)
_GROK_WORD_RE = re.compile(r"[A-Za-z]+$")
_OUT_RE = re.compile(r"^out-(.+)\.md$")
_ERR_RE = re.compile(r"^err-(.+)\.log$")
_REPORT_RE = re.compile(r"^report-(.+)\.md$")
_CLOCK_RANK = {"mtime": 0, "manifest": 1, "muse_log": 2, "transcript": 3}

_log = logging.getLogger("agent_dash.manifests")

_scan_cache: dict = {}
_tsv_cache: dict = {}
_text_cache: dict = {}
_meta_cache: dict = {}
_runs: dict = {}
_emit_sig: dict = {}
_dir_cache: dict = {}
#: folder -> (stamp, state): see ``_folder_state``. Re-checked only when the
#: folder's own (inode, mtime) changes, so a settled folder costs one stat.
_folder_cache: dict = {}
FOLDER_CACHE_MAX = 20000
DIR_LIST_CAP = 500
#: (roots tuple, time bucket) -> [(root realpath, path, realpath)]: see
#: ``_flat_run_dirs``. A bundle root's children are listed once per bucket;
#: a manual run folder is only ever checked at its own path.
_flat_cache: dict = {}
FLAT_CACHE_MAX = 64
FLAT_SCAN_S = DIR_SCAN_S


def reset_state() -> None:
    _scan_cache.clear()
    _tsv_cache.clear()
    _text_cache.clear()
    _meta_cache.clear()
    _runs.clear()
    _emit_sig.clear()
    _dir_cache.clear()
    _folder_cache.clear()
    _flat_cache.clear()


def _folder_stamp(path):
    """(inode, mtime_ns) of a directory, or None when it is not one."""
    st = _stat(path)
    if st is None or not stat.S_ISDIR(st.st_mode):
        return None
    return (st.st_ino, st.st_mtime_ns)


def _folder_state(folder):
    """(manifest TSV names present, is_nested_checkout) for one folder.

    A file or folder appears, disappears or is renamed only by changing its
    directory's mtime, so the answer is recomputed only when that stamp moves.
    An in-place rewrite of a TSV leaves the stamp alone; ``_load_tsv`` stats
    the TSV itself on every poll for that. ``None`` when ``folder`` is not a
    directory. Stamp first: a change racing the checks makes the next call
    recheck.
    """
    stamp = _folder_stamp(folder)
    if stamp is None:
        _folder_cache.pop(folder, None)
        return None
    hit = _folder_cache.get(folder)
    if hit is not None and hit[0] == stamp:
        return hit[1]
    present = frozenset(
        name for name in MANIFEST_NAMES if _is_file(os.path.join(folder, name))
    )
    try:
        checkout = os.path.exists(os.path.join(folder, ".git"))
    except (OSError, ValueError):
        checkout = True
    state = (present, checkout)
    if len(_folder_cache) >= FOLDER_CACHE_MAX:
        _folder_cache.clear()
    _folder_cache[folder] = (stamp, state)
    return state


def _children_dirs(path, cap):
    """Cached directory listing, or None when deferred by ``cap``."""
    from dash.sources import list_dir_cached

    entries, _listed = list_dir_cached(path, _dir_cache, cap=cap)
    return entries


def _nested_tsv_dirs(scratch) -> list:
    """Single-level child dirs of a session pad (their paths).

    A lead child folder (``grokb/``) holds its own manifest TSV with the
    logs beside it. Only the TSV check in ``poll`` opens a child: listing
    names here never reads file contents, and children without a TSV are
    skipped there, so prompt nests and nested checkouts stay unread.
    ``None`` (deferred listing) reads as no nested dirs.
    """
    try:
        entries = _children_dirs(scratch, [DIR_LIST_CAP])
    except Exception:
        return []
    if not entries:
        return []
    found = []
    for _name, ent_path, is_file, is_dir in entries:
        if is_file or not is_dir:
            continue
        # A nested checkout is a worktree, never a lead child folder:
        # nothing under one is opened.
        state = _folder_state(ent_path)
        if state is None or state[1]:
            continue
        found.append(ent_path)
    return found


def tier_of(model: str | None) -> str | None:
    if not model or not isinstance(model, str):
        return None
    text = model.lower()
    for name in ("opus", "sonnet", "haiku", "muse", "glm", "grok", "codex", "gpt"):
        if name in text:
            return "codex" if name in ("codex", "gpt") else name
    return None


def parse_manifest_text(text: str) -> list[dict]:
    """Parse a sessions TSV. A header row (non-numeric epoch) is skipped."""
    rows = []
    if not text:
        return rows
    for raw in text.splitlines():
        line = raw.strip().lstrip("\ufeff")
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        label = _safe_label(parts[0])
        if not label:
            continue
        try:
            started = float(parts[2].strip())
        except ValueError:
            continue
        sid = parts[1].strip()
        session_uuid = None if sid in {"", "-"} else sid
        model = parts[3].strip() if len(parts) > 3 and parts[3].strip() else None
        tier = parts[4].strip() if len(parts) > 4 and parts[4].strip() else None
        rows.append(
            {
                "label": label,
                "session_uuid": session_uuid,
                "started_at": started,
                "model": model,
                "tier": tier,
            }
        )
    return rows


def verdict_of(text: str, grok_style: bool = False) -> str | None:
    """First verdict in the text.

    The anchored contract pattern wins wherever it appears; with
    ``grok_style`` a second pass accepts a Grok-style mid-text verdict
    (``.PASS``, ``**PASS**`` after narration). Other harnesses keep the
    anchored contract only, so their narration never gains a verdict.
    """
    if not text:
        return None
    lines = text.splitlines()
    for line in lines:
        found = _verdict_line(line)
        if found:
            return found
    if grok_style:
        for line in lines:
            found = _grok_verdict_line(line)
            if found:
                return found
    return None


def _is_grok_row(source, tier, model) -> bool:
    """True when the row's report comes from a Grok model.

    The rambling mid-text verdict is a property of Grok reports (Grok
    Build and cursor-agent alike), so the check reads the model key,
    with the grok tiers covering a report whose model was never recorded.
    """
    from dash.models import model_key

    try:
        hint = " ".join(str(value or "") for value in (tier, source))
        key = model_key(model, hint)[1]
    except Exception:
        key = ""
    if isinstance(key, str) and key.startswith("grok"):
        return True
    return str(tier or "").strip().lower() in ("grok", "grok-build-47")


def _grok_verdict_line(line: str):
    """Mid-text verdict token on one line, or None.

    An uppercase word directly before the token (``REVIEW PASS``,
    ``GATE PASS``) quotes another check's remark, never this run's
    verdict, so it is skipped.
    """
    if not line:
        return None
    for match in _GROK_VERDICT_RE.finditer(line):
        head = line[: match.start(1)].rstrip(" *")
        word = _GROK_WORD_RE.search(head)
        if word and len(word.group(0)) > 1 and word.group(0).isupper():
            continue
        return match.group(1)
    return None


def classify_status(
    *,
    out_bytes: int,
    prev_out_bytes: int | None,
    err_has_sigterm: bool,
    err_nonempty: bool,
    label_alive: bool | None,
    err_known: bool = True,
) -> str:
    """Map file evidence and an optional process bit to a run status.

    ``label_alive`` is None when the store has no process sample to read.
    ``prev_out_bytes`` is None the first time the out file is seen.
    """
    grew = prev_out_bytes is not None and out_bytes > prev_out_bytes
    if grew or label_alive is True:
        return "running"
    if not err_known:
        return "unknown"
    if err_has_sigterm:
        return "killed"
    if out_bytes == 0 and err_nonempty and label_alive is False:
        return "died_early"
    if label_alive is None and out_bytes == 0:
        return "unknown"
    return "done"


def poll(store, cfg, now: float) -> None:
    try:
        if not isinstance(cfg, dict):
            cfg = {}
        now = float(now)
        per_file, per_tick = _budgets(cfg)
        window = float(cfg.get("live_window_s", LIVE_WINDOW_S))
        scan_s = float(cfg.get("dir_scan_s", DIR_SCAN_S))
        ttl = float(cfg.get("process_ttl_s", PROCESS_TTL_S))
        backfill = _backfill(cfg)
        left = per_tick
        list_cap = [DIR_LIST_CAP]
        live = _live_labels(store, now, ttl)
        pads = []
        for root in _scratch_roots(cfg):
            pads.extend(_scratchpads(root, now, backfill, scan_s))
        flat_pads = _flat_run_dirs(cfg, now, [scratch for _, scratch in pads])
        pads.extend(flat_pads)
        flat = set()
        for _, scratch in flat_pads:
            try:
                flat.add(os.path.realpath(scratch))
            except OSError:
                flat.add(scratch)
        pending = []
        nested_rows = False
        for parent, scratch in pads:
            try:
                is_flat = os.path.realpath(scratch) in flat
            except OSError:
                is_flat = scratch in flat
            present = (_folder_state(scratch) or (frozenset(), False))[0]
            for filename, source, directory, default_tier in _MANIFESTS:
                if filename not in present:
                    continue
                path = os.path.join(scratch, filename)
                try:
                    rows, left = _load_tsv(path, left)
                except OSError as exc:
                    _log.warning("manifests tsv %s: %s", filename, type(exc).__name__)
                    continue
                for row in rows:
                    pending.append((parent, scratch, source, directory, default_tier, row, is_flat))
            if not is_flat:
                # A lead child folder (e.g. ``grokb/``) holds its own
                # manifest TSV with the pid file and the logs beside it,
                # the way a flat run folder does. Children without a TSV
                # are never opened, so prompt nests and worktree checkouts
                # stay out.
                for child in _nested_tsv_dirs(scratch):
                    child_present = (_folder_state(child) or (frozenset(), False))[0]
                    for filename, source, directory, default_tier in _MANIFESTS:
                        if filename not in child_present:
                            continue
                        path = os.path.join(child, filename)
                        try:
                            rows, left = _load_tsv(path, left)
                        except OSError as exc:
                            _log.warning("manifests tsv %s: %s", filename, type(exc).__name__)
                            continue
                        for row in rows:
                            pending.append((parent, child, source, directory, default_tier, row, True))
                            nested_rows = True
        if nested_rows:
            # One row wins per run id: the copy with the newer out file,
            # so a pad-top row never downgrades the nested copy's file
            # evidence (status, verdict, byte counts) when both name the
            # same run. Ties keep pad-top order, the behavior before
            # nested rows existed. Pads without nested rows skip this, so
            # their emit order is exactly what it was.
            winners: dict = {}
            for item in pending:
                _parent, _scratch, _source, _directory, _tier, _row, _flat = item
                rid = _run_id(
                    _source, _directory, _row["session_uuid"], _parent, _row["label"], _row["started_at"]
                )
                prev = winners.get(rid)
                if prev is None or _out_mtime(item[1], item[3], item[5]["label"]) > _out_mtime(
                    prev[1], prev[3], prev[5]["label"]
                ):
                    winners[rid] = item
            pending = list(winners.values())
        pending.sort(key=lambda item: -_out_mtime(item[1], item[3], item[5]["label"]))
        for parent, scratch, source, directory, default_tier, row, is_flat in pending:
            try:
                left = _emit_manifest(
                    store,
                    parent,
                    scratch,
                    source,
                    directory,
                    default_tier,
                    row,
                    now,
                    left,
                    per_file,
                    live,
                    flat=is_flat,
                    ttl=ttl,
                )
            except Exception as exc:
                _log.warning("manifests row: %s", type(exc).__name__)
        for parent, scratch in pads:
            try:
                left = _emit_exec(
                    store, parent, scratch, now, window, backfill, left, per_file, live, ttl,
                    cap=list_cap,
                )
            except Exception as exc:
                _log.warning("manifests exec: %s", type(exc).__name__)
    except Exception as exc:
        _log.warning("manifests poll: %s", type(exc).__name__)


def _pid_file_for(scratch, base, label):
    """Authoritative pid for ``label`` from its ``run_worker.py`` pid file.

    ``run_worker.py`` writes ``<run-dir>/<label>.pid`` beside the manifest
    TSV. A flat run folder holds it next to the TSV (``scratch``); a
    session pad holds it next to the tool out files (``base``). The first
    hit wins; a missing or unreadable file reads as None.
    """
    for directory in (scratch, base):
        if not directory:
            continue
        try:
            candidate = os.path.join(directory, f"{label}.pid")
        except (TypeError, ValueError):
            continue
        pid = read_pid_file(candidate)
        if pid is not None:
            return pid
    return None


def _quota_hit_for(source, err_path, out_path) -> bool:
    """True when a grok-build or codex run's logs show a quota/rate-limit failure.

    Only grok-build rows (sources ``glm``/``grok``) and codex rows
    (source ``codex``) are scanned: other families never print these
    patterns, and the scan stays bounded to one small tail read per log.
    Errors read as False, never an exception.
    """
    if source not in ("glm", "grok", "codex"):
        return False
    try:
        if err_path and file_shows_quota(err_path):
            return True
    except Exception:
        pass
    try:
        if out_path and file_shows_quota(out_path):
            return True
    except Exception:
        return False
    return False


def _superseded(store, source, run_id, label, started_at) -> bool:
    """True when a newer open row owns this label now.

    Retries reuse the label under a new session id while the TSV keeps
    every attempt: the shared out file keeps growing and the live label
    stays lit for the newest attempt. Without this, every older attempt
    with the same label re-reads ``running`` off the newer's evidence.
    A session match is exact and never superseded here; only the label
    leg loses to a newer open row (mirrors ``process._vetoed``).
    """
    if not label or not source or not run_id:
        return False
    finder = getattr(store, "newer_open_label_row", None)
    if not callable(finder):
        return False
    try:
        return finder(label, source, started_at, run_id) is not None
    except Exception:
        return False


def _meta_model(scratch, label):
    """Model from ``<label>.meta.json`` beside the TSV, or None. Never raises."""
    if not scratch or not label:
        return None
    path = os.path.join(scratch, "%s.meta.json" % label)
    try:
        st = os.stat(path)
    except OSError:
        return None
    sig = (st.st_size, st.st_mtime_ns)
    hit = _meta_cache.get(path)
    if hit and hit[0] == sig:
        return hit[1]
    try:
        with open(path, "rb") as fh:
            data = json.loads(fh.read(SCAN_CAP).decode("utf-8", "replace"))
    except (OSError, ValueError):
        return None
    model = data.get("model") if isinstance(data, dict) else None
    model = model.strip() if isinstance(model, str) and model.strip() else None
    if model is not None and model.lower() == "muse":
        model = None
    _meta_cache[path] = (sig, model)
    return model


def _emit_manifest(
    store, parent, scratch, source, directory, default_tier, row, now, left, per_file, live,
    flat: bool = False,
    ttl: float = PROCESS_TTL_S,
) -> int:
    label = row["label"]
    base = scratch if flat else os.path.join(scratch, directory)
    out_path = os.path.join(base, f"out-{label}.md")
    err_path = os.path.join(base, f"err-{label}.log")
    report_path = os.path.join(base, f"report-{label}.md")
    run_id = _run_id(source, directory, row["session_uuid"], parent, label, row["started_at"])
    model = row["model"]
    if source == "muse":
        # Older muse rows hold the tier (bare ``muse``) in the model slot;
        # the meta file beside the TSV names the real model. Never emit
        # the placeholder over the muse source's resolved model.
        meta_model = _meta_model(scratch, label)
        if meta_model:
            model = meta_model
        elif not model or model.strip().lower() == "muse":
            model = None
    # The recorded tier (fifth cell) is what run_worker launched; the model
    # map and the directory default are fallbacks for older rows.
    tier = row.get("tier") or tier_of(model) or default_tier
    pid_file = _pid_file_for(scratch, base, label)
    quota_hit = _quota_hit_for(source, err_path, out_path)
    superseded = _superseded(store, source, run_id, label, row["started_at"])
    left = _emit_files(
        store,
        run_id=run_id,
        source=source,
        tier=tier,
        model=model,
        label=label,
        session_id=row["session_uuid"],
        parent=parent,
        started_at=row["started_at"],
        clock="manifest",
        out_path=out_path,
        err_path=err_path,
        report_path=        report_path,
        left=left,
        per_file=per_file,
        live=live,
        now=now,
        ttl=ttl,
        pid_file=pid_file,
        quota_hit=quota_hit,
        superseded=superseded,
    )
    return left


def _emit_exec(store, parent, scratch, now, window, backfill, left, per_file, live, ttl=PROCESS_TTL_S, cap=None) -> int:
    exec_dir = os.path.join(scratch, "exec")
    if cap is None:
        cap = [DIR_LIST_CAP]
    entries = _children_dirs(exec_dir, cap)
    if not entries:
        return left
    grouped: dict = {}
    for name, ent_path, is_file, _is_dir in entries:
        if not is_file:
            continue
        try:
            st = os.stat(ent_path, follow_symlinks=False)
        except OSError:
            continue
        kind, label = _exec_name(name)
        if not kind or not label:
            continue
        bucket = grouped.setdefault(label, {})
        bucket[kind] = ent_path
        bucket.setdefault("mtimes", []).append(st.st_mtime)
    for label, bucket in grouped.items():
        if not backfill:
            newest = max(bucket.get("mtimes") or [0])
            if newest < now - window:
                continue
        mtimes = bucket.get("mtimes") or []
        started = min(mtimes) if mtimes else now
        try:
            left = _emit_files(
                store,
                run_id=f"shell:{parent}:{label}",
                source="shell",
                tier=None,
                model=None,
                label=label,
                session_id=None,
                parent=parent,
                started_at=started,
                clock="mtime",
                out_path=bucket.get("out"),
                err_path=bucket.get("err"),
                report_path=bucket.get("report"),
                left=left,
                per_file=per_file,
                live=live,
                now=now,
                ttl=ttl,
            )
        except Exception as exc:
            _log.warning("manifests exec %s: %s", label, type(exc).__name__)
    return left


def _emit_files(
    store,
    *,
    run_id,
    source,
    tier,
    model,
    label,
    session_id,
    parent,
    started_at,
    clock,
    out_path,
    err_path,
    report_path,
    left,
    per_file,
    live,
    now,
    ttl,
    pid_file=None,
    quota_hit=False,
    superseded=False,
) -> int:
    out_st = _stat(out_path) if out_path else None
    err_st = _stat(err_path) if err_path else None
    report_st = _stat(report_path) if report_path else None
    out_bytes = out_st.st_size if out_st else 0
    err_bytes = err_st.st_size if err_st else 0
    prev_out = _prev_size(store, out_path, out_st) if out_st else None

    verdict = None
    out_settled = out_st is None or out_bytes == 0
    grok_style = _is_grok_row(source, tier, model)
    if out_st is not None and out_bytes > 0:
        verdict, out_settled, left = _cached_verdict(
            out_path, out_st, left, per_file, grok_style=grok_style
        )
    if verdict is None and out_settled and report_st is not None and report_st.st_size > 0:
        report_verdict, report_settled, left = _cached_verdict(
            report_path, report_st, left, per_file, grok_style=grok_style
        )
        if report_settled or report_verdict:
            verdict = report_verdict

    if err_st is None or err_bytes == 0:
        err_sig, err_nonempty, err_known = False, False, True
    else:
        err_sig, err_nonempty, err_known, left = _cached_err(err_path, err_st, left, per_file)

    if live is None:
        # No process-label listing (the real store has no label reader):
        # fall back to the last time this run was seen alive. A quiet
        # output file must not flip a live worker to done while the tool
        # sources still match its process.
        alive = None
        seen_at = _last_seen(store, run_id)
        if seen_at is not None and now - seen_at <= ttl:
            alive = True
    else:
        alive = label in live
    status = classify_status(
        out_bytes=out_bytes,
        prev_out_bytes=prev_out,
        err_has_sigterm=err_sig,
        err_nonempty=err_nonempty,
        label_alive=alive,
        err_known=err_known,
    )
    if quota_hit and not superseded:
        # A quota/rate-limit failure ends the run even while the label is
        # still lit by a relaunch or the out file is still growing: the
        # log names the failure, and died_early keeps it out of PASS
        # counts. The session died without a verdict, so it reads died
        # (red), never blocked (orange): QUOTA names the reason.
        status = "died_early"
        verdict = "QUOTA"
    elif superseded and status in ("running", "unknown"):
        # An older attempt sharing the label/out file with a newer open
        # row: the growth and the live label belong to the newer attempt.
        status = "done"
    if (
        source in ("muse", "glm", "grok")
        and not model
        and verdict is None
        and not out_bytes
        and not err_nonempty
        and not err_sig
        and alive is not True
    ):
        # Zero-evidence worker row: no output, no error content, no live
        # process, no model, no verdict. A launch that never produced
        # anything must not open a placeholder run: while live it would
        # invent a "<family>-unknown" ("model not recorded") bucket, and
        # once quiet it would count as a finished agent. The row is
        # created when evidence arrives instead; a live label still
        # reaches the page through the tool sources' own liveness. Sizes
        # are still remembered so a later growth reads as running.
        _remember_size(store, out_path, out_st)
        _remember_size(store, err_path, err_st)
        return left
    ended = None
    if status in ("done", "killed", "died_early"):
        mtimes = [st.st_mtime for st in (out_st, err_st, report_st) if st is not None]
        if mtimes:
            ended = max(mtimes)
        seen = _last_seen(store, run_id)
        if seen is not None and (ended is None or seen > ended):
            ended = seen
    # The run_worker's pid file names the label's latest process. Adopt it
    # only on the newest attempt: older attempts sharing the label must
    # not claim the newer's pid, and a dead pid on the row lets the stale
    # check close it on the fast dead-pid path instead of the 6 h idle one.
    pid = pid_file if (pid_file is not None and not superseded) else None
    patch = {
        "run_id": run_id,
        "source": source,
        "tier": tier,
        "model": model,
        "label": label,
        "session_id": session_id,
        "parent_session_id": parent,
        "status": status,
        "verdict": verdict,
        "started_at": started_at,
        "clock_source": clock,
        "out_bytes": out_bytes,
        "err_bytes": err_bytes,
        "pid": pid,
        "out_path": out_path if out_st is not None else None,
    }
    clear = ()
    if status in ("running", "unknown"):
        clear = ("ended_at",)
    else:
        patch["ended_at"] = ended
    _remember_size(store, out_path, out_st)
    _remember_size(store, err_path, err_st)
    _upsert(store, patch, clear=clear)
    return left


def _cached_verdict(path, st, left, per_file, grok_style: bool = False):
    stamp = (st.st_ino, st.st_size, st.st_mtime_ns)
    slot = ("v", path, grok_style)
    cached = _text_cache.get(slot)
    if cached and cached[0] == stamp:
        return cached[1], True, left
    cap = min(SCAN_CAP, per_file)
    if left <= 0:
        return None, False, left
    try:
        data, n = _read_prefix(path, st.st_size, left, cap)
    except OSError as exc:
        _log.warning("manifests read: %s", type(exc).__name__)
        return None, False, left
    left -= n
    verdict, settled = _scan_verdict(data, st.st_size, cap, grok_style=grok_style)
    if settled:
        _text_cache[slot] = (stamp, verdict)
    return verdict, settled, left


def _cached_err(path, st, left, per_file):
    stamp = (st.st_ino, st.st_size, st.st_mtime_ns)
    cached = _text_cache.get(("e", path))
    if cached and cached[0] == stamp:
        sig, nonempty = cached[1]
        return sig, nonempty, True, left
    if left <= 0:
        return False, False, False, left
    try:
        sig, nonempty, settled, n = _read_err(path, st.st_size, left, per_file)
    except OSError as exc:
        _log.warning("manifests err: %s", type(exc).__name__)
        return False, False, False, left
    left -= n
    if settled:
        _text_cache[("e", path)] = (stamp, (sig, nonempty))
    return sig, nonempty, settled, left


def _scan_verdict(data: bytes, size: int, cap: int, grok_style: bool = False):
    if not data and size > 0:
        return None, False
    saw_all = len(data) >= size
    hit_cap = len(data) >= cap and size > len(data)
    if saw_all or data.endswith(b"\n"):
        text = data.decode("utf-8", "replace")
    else:
        nl = data.rfind(b"\n")
        if nl < 0:
            if saw_all or hit_cap:
                text = data.decode("utf-8", "replace")
                return verdict_of(text, grok_style=grok_style), True
            return None, False
        text = data[:nl].decode("utf-8", "replace")
    found = verdict_of(text, grok_style=grok_style)
    if found:
        return found, True
    settled = saw_all or hit_cap or (data.endswith(b"\n") and saw_all)
    # A complete file, or a full scan window, is settled. A budget cut that
    # still saw a newline but not the rest of the file is not.
    if saw_all or hit_cap:
        settled = True
    elif data.endswith(b"\n") and len(data) < size:
        settled = False
    return found, settled


def _read_err(path, size, left, per_file):
    cap = min(SCAN_CAP, per_file, left)
    n = min(size, cap)
    with open(path, "rb") as fh:
        head = fh.read(n) if n else b""
        tail = b""
        remain = left - len(head)
        if size > len(head) and remain > 0:
            back = min(ERR_TAIL, size, remain)
            fh.seek(max(0, size - back))
            tail = fh.read(back)
    data = head + tail
    charged = len(head) + len(tail)
    sig = b"SIGTERM" in data
    nonempty = bool(data.strip())
    if len(head) >= size:
        settled = True
    elif tail and (len(head) >= cap or len(head) + len(tail) >= size):
        settled = True
    else:
        settled = False
    if sig:
        settled = True
    return sig, nonempty, settled, charged


def _read_prefix(path, size, left, cap):
    n = min(size, left, cap)
    if n <= 0:
        return b"", 0
    with open(path, "rb") as fh:
        data = fh.read(n)
    return data, len(data)


def _load_tsv(path, left):
    st = _stat(path)
    if st is None:
        return [], left
    stamp = (st.st_ino, st.st_size, st.st_mtime_ns)
    cached = _tsv_cache.get(path)
    if cached and cached[0] == stamp:
        return cached[1], left
    if left <= 0 or st.st_size <= 0:
        return [], left
    n = min(st.st_size, left, TSV_CAP)
    with open(path, "rb") as fh:
        data = fh.read(n)
    left -= len(data)
    if len(data) < st.st_size and not data.endswith(b"\n"):
        nl = data.rfind(b"\n")
        if nl < 0:
            return [], left
        data = data[: nl + 1]
        rows = parse_manifest_text(data.decode("utf-8", "replace"))
        return rows, left
    rows = parse_manifest_text(data.decode("utf-8", "replace"))
    if n >= st.st_size:
        _tsv_cache[path] = (stamp, rows)
    return rows, left


def parent_session_from_pad(pad) -> str | None:
    """Lead Claude session owning a worker outdir, or None.

    Worker outdirs live under a session scratchpad
    (``<tmp>/claude-<uid>/<project>/<session>/scratchpad/<harness>/``):
    the uuid directory above ``scratchpad`` is the lead session that
    launched the worker. Anything else (a flat run dir, the state dir)
    has no parent. Only path segments are inspected, never file
    contents.
    """
    if not isinstance(pad, str) or not pad:
        return None
    try:
        parts = os.path.abspath(pad).split(os.sep)
    except (OSError, ValueError):
        return None
    for index in range(len(parts) - 1, 0, -1):
        if parts[index] == "scratchpad" and _UUID.match(parts[index - 1]):
            return parts[index - 1]
    return None


def _scratchpads(root, now, backfill, scan_s):
    key = (root, backfill or "")
    hit = _scan_cache.get(key)
    if hit and now - hit[0] < scan_s:
        return hit[1]
    found = []
    seen = set()
    cap = [DIR_LIST_CAP]

    def consider(path, name):
        if not _UUID.match(name):
            return
        if backfill and name != backfill:
            return
        scratch = os.path.join(path, "scratchpad")
        if not _is_dir(scratch):
            return
        try:
            real = os.path.realpath(scratch)
        except OSError:
            return
        if real in seen:
            return
        seen.add(real)
        found.append((name, scratch))

    encoded = _children_dirs(root, cap)
    if encoded is None:
        _scan_cache[key] = (now, found)
        return found
    for _ename, enc_path, _efile, is_dir in encoded:
        if not is_dir:
            continue
        consider(enc_path, os.path.basename(enc_path))
        sessions = _children_dirs(enc_path, cap)
        if not sessions:
            continue
        for _sname, sess_path, _sfile, sess_dir in sessions:
            if not sess_dir:
                continue
            consider(sess_path, os.path.basename(sess_path))
    _scan_cache[key] = (now, found)
    return found


def _live_labels(store, now, ttl):
    fn = getattr(store, "live_labels", None)
    if callable(fn):
        try:
            values = fn()
        except Exception as exc:
            _log.warning("manifests live_labels: %s", type(exc).__name__)
            return None
        if values is None:
            return None
        return {item for item in values if isinstance(item, str)}
    fn = getattr(store, "process_samples", None)
    if not callable(fn):
        return None
    try:
        rows = fn()
    except Exception as exc:
        _log.warning("manifests process_samples: %s", type(exc).__name__)
        return None
    if rows is None:
        return None
    labels = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        label = row.get("label")
        if not isinstance(label, str) or not label:
            continue
        ts = row.get("ts")
        if isinstance(ts, bool):
            continue
        if ts is None or (
            isinstance(ts, (int, float)) and now - float(ts) <= ttl
        ):
            labels.add(label)
    return labels


def _upsert(store, patch, clear=()) -> None:
    rid = patch["run_id"]
    sig = (
        patch.get("status"),
        patch.get("verdict"),
        patch.get("out_bytes"),
        patch.get("err_bytes"),
        patch.get("ended_at"),
        patch.get("model"),
        patch.get("label"),
        tuple(clear),
    )
    if _emit_sig.get(rid) == sig:
        return
    _emit_sig[rid] = sig
    merged = dict(_runs.get(rid, {}))
    for key, value in patch.items():
        if key in ("session_id", "parent_session_id"):
            merged[key] = value
            continue
        if value is None:
            continue
        if key == "started_at" and merged.get("started_at") is not None:
            merged[key] = min(float(merged[key]), float(value))
            continue
        if key == "ended_at" and merged.get("ended_at") is not None:
            merged[key] = max(float(merged[key]), float(value))
            continue
        if key == "clock_source" and merged.get("clock_source"):
            if _CLOCK_RANK.get(str(value), 0) < _CLOCK_RANK.get(str(merged["clock_source"]), 0):
                continue
        merged[key] = value
    for key in clear:
        merged[key] = None
    merged["run_id"] = rid
    _runs[rid] = merged
    try:
        store.upsert_run(dict(merged))
    except Exception as exc:
        _log.warning("manifests run: %s", type(exc).__name__)


def _run_id(source, directory, session_uuid, parent, label, started) -> str:
    ident = session_uuid or parent
    tail = f"cursor/{label}" if directory == "cursor" else label
    if not session_uuid:
        tail = f"{tail}@{int(started)}"
    return f"{source}:{ident}:{tail}"


def _exec_name(name: str):
    for pattern, kind in ((_OUT_RE, "out"), (_ERR_RE, "err"), (_REPORT_RE, "report")):
        match = pattern.match(name)
        if match:
            return kind, _safe_label(match.group(1))
    return None, None


def _safe_label(value) -> str | None:
    if not isinstance(value, str):
        return None
    label = " ".join(value.split())
    if not label:
        return None
    if len(label) > 200:
        label = label[:200]
    if "/" in label or "\\" in label or label.startswith("."):
        return None
    return label


def _out_mtime(scratch, directory, label) -> float:
    latest = 0.0
    for base in (os.path.join(scratch, directory), scratch):
        path = os.path.join(base, f"out-{label}.md")
        st = _stat(path)
        if st is not None and st.st_mtime > latest:
            latest = st.st_mtime
    return latest


def _flat_run_dirs(cfg, now, covered) -> list:
    """Run folders that hold a manifest TSV directly.

    A ``run_worker.py`` run folder is flat: the TSV and the
    ``out-``/``err-``/``report-`` files sit in the folder itself, not in a
    ``<session>/scratchpad/<tool>/`` tree, so ``_scratchpads`` never lists
    it. Roots are the manual registry plus the bundle run roots
    (``<workstreams>/<ID>/runs``). A manual root is a pad when it holds a
    TSV itself; it is never child-scanned, because a registered run folder
    is flat. A bundle root is a pad when it holds a TSV itself, and its
    immediate child folders are pads when they hold one, which is how a
    bundle root covers ``runs/<label>``. Nothing deeper is listed. The
    scan is cached for ``FLAT_SCAN_S`` keyed by the roots tuple, so a
    quiet tree costs no listing; a new bundle run shows up when the bucket
    advances. Returned pads carry ``parent`` None; ``_emit_manifest`` reads
    the flat layout for them. Folders already covered by ``covered``
    scratch pads are skipped.
    """
    from dash.rundirs import _registry_configured, bundle_run_roots, registered_run_dirs

    if not _registry_configured(cfg):
        return []
    try:
        manual = registered_run_dirs(cfg=cfg, now=now)
    except (OSError, ValueError):
        manual = []
    try:
        bundles = bundle_run_roots(cfg)
    except (OSError, ValueError):
        bundles = []
    roots = _flat_roots(manual, bundles)
    if not roots:
        return []
    bucket = int(float(now) // FLAT_SCAN_S)
    key = (roots, bucket)
    candidates = _flat_cache.get(key)
    if candidates is None:
        candidates = _scan_flat_roots(roots)
        if len(_flat_cache) >= FLAT_CACHE_MAX:
            _flat_cache.clear()
        _flat_cache[key] = candidates
    covered_reals = set()
    for scratch in covered or []:
        try:
            covered_reals.add(realpath_memo(scratch))
        except OSError:
            covered_reals.add(scratch)
    have = set(covered_reals)
    found = []
    for root_real, path, real in candidates:
        if root_real in covered_reals or real in have:
            continue
        have.add(real)
        found.append((None, path))
    return found


def _flat_roots(manual, bundles) -> tuple:
    """``(path, is_bundle)`` per run root, manual first, deduped by real path.

    A path in both lists is a bundle root: it keeps the manual position but
    gets the one-level child scan, so a bundle root registered by hand still
    covers its ``runs/<label>`` children.
    """
    bundle_reals = set()
    for path in bundles or []:
        try:
            bundle_reals.add(realpath_memo(path))
        except OSError:
            bundle_reals.add(path)
    out = []
    seen = set()
    for path in manual or []:
        try:
            real = realpath_memo(path)
        except OSError:
            real = path
        if real in seen:
            continue
        seen.add(real)
        out.append((path, real in bundle_reals))
    for path in bundles or []:
        try:
            real = realpath_memo(path)
        except OSError:
            real = path
        if real in seen:
            continue
        seen.add(real)
        out.append((path, True))
    return tuple(out)


def _scan_flat_roots(roots) -> list:
    """``(root realpath, path, realpath)`` for every flat pad under ``roots``.

    A manual root is checked at its own path only. A bundle root is checked
    at its own path and one level down, so ``runs/<label>`` is found. A
    symlinked child is skipped by the listing, and nothing outside a root
    is read.
    """
    found = []
    seen = set()
    for root, is_bundle in roots:
        try:
            real = realpath_memo(root)
        except OSError:
            continue
        if real in seen:
            continue
        state = _folder_state(root)
        if state is None:
            continue
        if state[0]:
            seen.add(real)
            found.append((real, root, real))
        if not is_bundle:
            continue
        for child in _flat_child_dirs(root):
            try:
                child_real = realpath_memo(child)
            except OSError:
                continue
            if child_real in seen:
                continue
            seen.add(child_real)
            found.append((real, child, child_real))
    return found


def _flat_child_dirs(root) -> list:
    """Immediate child folders of a run root that hold a manifest TSV.

    A bundle run root (``<workstreams>/<ID>/runs``) keeps one folder per
    run, so its run folders are its children. Only one level is listed,
    and the listing is ``lstat``-based, so a symlinked child is skipped
    and nothing outside the root is read. ``None`` (deferred listing)
    reads as no children.
    """
    try:
        entries = _children_dirs(root, [DIR_LIST_CAP])
    except Exception:
        return []
    if not entries:
        return []
    found = []
    for _name, ent_path, is_file, is_dir in entries:
        if is_file or not is_dir:
            continue
        state = _folder_state(ent_path)
        if state is None or not state[0]:
            continue
        found.append(ent_path)
    return found


def _last_seen(store, run_id):
    """Last time the run was seen alive (usage event or process sample).

    Missing on old fake stores; then there is no extra evidence.
    """
    fn = getattr(store, "last_activity", None)
    if not callable(fn):
        return None
    try:
        found = fn(run_id, None)
    except Exception:
        return None
    return found


def _prev_size(store, path, st):
    if st is None or not path:
        return None
    prev = _offset_of(store, path)
    if not prev or prev[0] != st.st_ino:
        return None
    return prev[1]


def _remember_size(store, path, st) -> None:
    if st is None or not path:
        return
    prev = _offset_of(store, path)
    if prev and prev[0] == st.st_ino and prev[1] == st.st_size:
        return
    try:
        store.set_offset(path, st.st_ino, st.st_size, st.st_size, st.st_mtime)
    except Exception as exc:
        _log.warning("manifests offset: %s", type(exc).__name__)


def _offset_of(store, path):
    try:
        prev = store.get_offset(path)
    except Exception:
        return None
    if not prev:
        return None
    try:
        return int(prev[0]), int(prev[1])
    except (TypeError, ValueError, IndexError):
        return None


def _stat(path):
    try:
        return os.stat(path, follow_symlinks=False)
    except OSError:
        return None


def _is_file(path) -> bool:
    st = _stat(path)
    return st is not None and stat.S_ISREG(st.st_mode)


def _is_dir(path) -> bool:
    st = _stat(path)
    return st is not None and stat.S_ISDIR(st.st_mode)


def _budgets(cfg):
    raw = cfg.get("read_budgets") or cfg.get("budgets") or {}
    if not isinstance(raw, dict):
        raw = {}
    per_file = raw.get("per_file", raw.get("file", cfg.get("per_file", FILE_BUDGET)))
    per_tick = raw.get("per_tick", raw.get("tick", cfg.get("per_tick", TICK_BUDGET)))
    return max(1, int(per_file)), max(0, int(per_tick))


def _backfill(cfg):
    value = cfg.get("backfill_session")
    if value:
        return str(value)
    if cfg.get("mode") == "backfill" and cfg.get("session_id"):
        return str(cfg["session_id"])
    return None


def _scratch_roots(cfg) -> list:
    from dash.sources import scan_roots_memo

    return scan_roots_memo(cfg)


def _verdict_line(line: str):
    if line.startswith("\ufeff"):
        line = line.lstrip("\ufeff")
    match = _VERDICT_RE.match(line)
    if not match:
        return None
    return match.group(2) or match.group(1)
