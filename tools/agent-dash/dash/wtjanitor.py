"""Disk janitor for agent worktrees: reap merged lanes, delete stale build artifacts.

The reaper in :mod:`dash.worktrees` only removes worktrees whose work is
already on the main ref. Unmerged lanes are correctly kept, but each one
can carry a regenerable checkout of dependencies (``.venv`` ~1.3 GB,
``node_modules``, tool caches) that holds disk for months. The janitor
runs the reaper first, then deletes only those artifact folders from the
worktrees that remain, and only when the worktree has had no source file
touched for ``--artifact-age`` (24h by default).

Guards, all of which must hold before a folder is deleted:

- the worktree is not the main checkout and is not on the skip list
  (a path or a branch name);
- no process has its cwd inside it or names it on a command line, both
  when planning and again right before its artifacts are deleted;
- the worktree has no tracked or untracked source file modified inside
  the artifact window (artifact folders themselves are ignored), checked
  when planning and again right before deletion;
- the process scan was complete (a capped scan keeps every candidate);
- the folder name is a known artifact name (``.venv``, ``node_modules``,
  ``.pytest_cache``, ``.ruff_cache``, ``.mypy_cache``, ``__pycache__``,
  ``.tox``; ``dist``/``build`` only when git ignores them);
- git does not track anything under it;
- ``du`` could measure it first.

Disk-pressure mode: when free space on the volume is below
``--pressure-pct`` (12%), the artifact age drops to 6h so a full disk
clears itself without waiting a day. The run says so in its output.

Dry-run by default. ``--daily-maintenance`` additionally prunes the uv
cache, at most once per 24h, tracked in ``janitor_state.json`` under
the state dir. Stdlib only.

``--discover <root>`` (repeatable) runs the same sweep once per
repository found under the root(s): every git main checkout up to
depth 2 below a root that has at least one linked worktree. A repo
with no GitHub remote, or where ``gh`` fails, still sweeps: its
merged-PR lookup reads as none and the ancestor and purge-age rules
decide on local evidence alone.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from dash import dataroot, errors, worktrees

JANITOR_USAGE = """agent-dash worktrees janitor

  python3 agent_dash.py worktrees janitor (--repo <path> | --discover <root>) [--apply]
      [--min-age 2h] [--purge-age <dur>] [--artifact-age 24h]
      [--pressure-pct 12] [--pressure-age 6h] [--skip <path-or-branch>]
      [--daily-maintenance] [--apply-cooldown <dur>] [--state-file <path>] [--json]
      (--discover may repeat; --repo may combine with it)

Sizes in the report are apparent (`du`-style): a folder that shares blocks
with a copy-on-write clone or a hardlink reports its full size while the
volume holds one copy, so a set of cloned .venv folders can read as a
hundred gigabytes and give back three. The ANSWER line therefore carries
both numbers: freed_bytes/freed (apparent) and disk_freed_bytes/disk_freed
(the real free-space delta measured across the apply run).

Dry-run by default: prints what would go, removes nothing. Pass --apply
to reap merged worktrees (as `worktrees reap` does) and delete stale
regenerable artifact folders (.venv, node_modules, tool caches) from the
worktrees that remain. A worktree counts as untouched when no source
file in it changed inside --artifact-age (default 24h). --purge-age is the
owner's idle cutoff: past it a worktree goes even when its branch never
merged. The branch is kept. A worktree with uncommitted or new files, or
detached commits no branch or remote holds, is never removed. When free space
on the volume is below --pressure-pct (default 12%), the artifact age
drops to --pressure-age (default 6h) and the run says so. A worktree
with a live process inside it is never touched, and nothing git tracks
is ever deleted. --skip takes a path or a branch name; skipping either
keeps the worktree and its artifacts. --apply-cooldown <dur> turns an
--apply run into a dry run when the previous --apply run on that
checkout is younger than <dur>; the scheduled launchd job passes 45m,
shorter than its hourly interval, so a run right after load cannot
delete a second time and a normal hourly run is never skipped. --daily-maintenance
adds `uv cache prune`, at most once per 24h.

--discover <root> repeats the sweep for every git main checkout found
under <root> up to depth 2 that has at least one linked worktree, with
the same flags per repo. Repositories without a GitHub remote, or
where `gh` fails, still sweep: the merged-PR lookup reads as none and
the ancestor and purge-age rules apply. In --json mode the discover
run emits one object with a `repos` list holding each repo payload.
"""

ARTIFACT_DIRS = (
    ".venv",
    "node_modules",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    "__pycache__",
    ".tox",
)
IGNORED_ONLY_DIRS = ("dist", "build")
ALL_ARTIFACT_NAMES = frozenset(ARTIFACT_DIRS + IGNORED_ONLY_DIRS)

DEFAULT_MIN_AGE_S = 2 * 3600.0
DISCOVER_MAX_DEPTH = 2
DEFAULT_ARTIFACT_AGE_S = 24 * 3600.0
DEFAULT_PRESSURE_PCT = 12.0
DEFAULT_PRESSURE_AGE_S = 6 * 3600.0

DU_TIMEOUT_S = 60
SCAN_DEADLINE_S = 30.0
CMD_TIMEOUT_S = 900
MAINTENANCE_INTERVAL_S = 24 * 3600.0
STATE_FILE_NAME = "janitor_state.json"


def disk_free_pct(path: str | Path) -> float | None:
    """Free space on the volume holding ``path`` as a percentage, or None."""
    try:
        usage = shutil.disk_usage(str(path))
    except OSError:
        return None
    if usage.total <= 0:
        return None
    return usage.free * 100.0 / usage.total


def dir_size_bytes(path: str | Path) -> int | None:
    """Apparent size of one path via ``du -sk``, or None when it cannot tell.

    Apparent, not physical: a copy that shares blocks (APFS clone, reflink,
    hardlink) reports its full size here while the volume holds one copy.
    Used to rank and report rows; the run's real reclaim comes from the
    free-space delta in the ANSWER line.
    """
    return worktrees.path_size_bytes(path)


def source_mtime(path: str | Path, deadline: float) -> float | None:
    """Newest mtime of any non-artifact file under ``path``.

    Artifact folders (and ``.git``) are skipped, so a dependency checkout
    cannot make a worktree look used. Returns None when the scan fails or
    runs past ``deadline`` (``time.monotonic()`` timestamp); callers keep
    the worktree in that case. Any unreadable directory or entry makes the
    whole scan unknown: a partial walk could report an old timestamp for a
    worktree that is in fact in use.
    """
    root = str(path)
    try:
        root_stamp = os.stat(root).st_mtime
    except OSError:
        return None
    newest: float | None = None
    stack = [root]
    while stack:
        if time.monotonic() > deadline:
            return None
        current = stack.pop()
        try:
            with os.scandir(current) as scan:
                entries = list(scan)
        except OSError:
            return None
        # One slow directory must not overrun the deadline unnoticed.
        if time.monotonic() > deadline:
            return None
        for entry in entries:
            name = entry.name
            if name in ALL_ARTIFACT_NAMES or name == ".git":
                continue
            try:
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    stack.append(entry.path)
                stamp = entry.stat(follow_symlinks=False).st_mtime
            except OSError:
                return None
            if newest is None or stamp > newest:
                newest = stamp
    # A worktree with no source files at all falls back to its own mtime.
    return root_stamp if newest is None else newest


def git_tracks(path: str | Path, name: str) -> bool:
    """True when git tracks anything under ``name`` inside the worktree."""
    try:
        proc = worktrees._run_git(path, "ls-files", "--", name)
    except (OSError, subprocess.TimeoutExpired):
        return True
    if proc.returncode != 0:
        return True
    return bool((proc.stdout or "").strip())


def git_ignores(path: str | Path, name: str) -> bool:
    """True when ``name`` is ignored by git in the worktree."""
    try:
        proc = worktrees._run_git(path, "check-ignore", "-q", "--", name)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0


def artifact_names(path: str | Path) -> list[str]:
    """Known artifact folder names present in one worktree, sorted."""
    found: list[str] = []
    for name in sorted(ARTIFACT_DIRS) + sorted(IGNORED_ONLY_DIRS):
        candidate = os.path.join(str(path), name)
        try:
            if os.path.isdir(candidate) and not os.path.islink(candidate):
                found.append(name)
        except OSError:
            continue
    return found


def plan_artifacts(
    path: str,
    artifact_age_s: float,
    now: float,
    deadline: float,
    skips: set[str],
    branch: str | None = None,
) -> tuple[list[dict], str]:
    """Artifact plan for one worktree plus a note when it was skipped whole.

    ``skips`` holds both paths and branch names, so a branch-only
    ``--skip`` protects the worktree's artifacts as well as the worktree.
    """
    if path in skips or (branch and branch in skips):
        return [], "on the skip list"
    names = artifact_names(path)
    if not names:
        return [], ""
    newest = source_mtime(path, deadline)
    if newest is None:
        return [], "source scan did not finish"
    age = now - newest
    if age < artifact_age_s:
        return [], "touched " + _human_duration(age) + " ago"
    rows: list[dict] = []
    for name in names:
        target = os.path.join(path, name)
        row = {"path": path, "artifact": name, "target": target, "bytes": 0,
               "decision": "keep", "reason": ""}
        if git_tracks(path, name):
            row["reason"] = "git tracks files under it"
        elif name in IGNORED_ONLY_DIRS and not git_ignores(path, name):
            row["reason"] = "not listed in .gitignore"
        else:
            row["decision"] = "delete"
            row["reason"] = "untouched for " + _human_duration(age)
        rows.append(row)
    return rows, ""


def measure_rows(rows: list[dict], workers: int = 4) -> None:
    """Fill ``bytes`` on delete rows with parallel ``du`` calls.

    A folder ``du`` cannot measure is downgraded to keep, so nothing is
    deleted without a size first. ``du`` is I/O bound, so a few workers
    cut a sweep of hundreds of dependency checkouts to minutes.
    """
    pending = [row for row in rows if row.get("decision") == "delete"]
    if not pending:
        return
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        sizes = list(pool.map(lambda row: dir_size_bytes(row["target"]), pending))
    for row, size in zip(pending, sizes):
        if size is None:
            row["decision"] = "keep"
            row["reason"] = "du could not measure it"
        else:
            row["bytes"] = size


def revalidate_rows(rows: list[dict], path: str, artifact_age_s: float, now: float) -> None:
    """Downgrade the delete rows of one worktree when it changed since planning.

    The busy scan and the source scan run before the (slow) ``du``
    measurement, so a process can start inside a worktree, or a file can
    be touched, between planning and deleting. Re-check one worktree
    immediately before its artifacts go, and keep everything on any
    doubt: a busy worktree, an unfinished scan, or a fresh mtime.
    """
    group = [
        row for row in rows
        if row.get("decision") == "delete" and row.get("path") == path
    ]
    if not group:
        return
    reason = ""
    try:
        busy = worktrees.busy_map([path])
    except Exception:
        busy = {path: "process scan could not run here"}
    if busy.get(path):
        reason = "became busy: " + busy[path]
    else:
        deadline = time.monotonic() + SCAN_DEADLINE_S
        newest = source_mtime(path, deadline)
        if newest is None:
            reason = "source re-check did not finish"
        elif now - newest < artifact_age_s:
            reason = "touched " + _human_duration(now - newest) + " ago"
    if reason:
        for row in group:
            row["decision"] = "keep"
            row["reason"] = reason


def remove_tree(path: str | Path) -> bool:
    """Delete one directory tree or plain file, retrying read-only entries. Never raises.

    ``rmtree`` refuses a plain file, and the temp janitor hands it plenty (it sweeps every stale
    entry under ``/private/tmp``, most of them single files), so a non-directory is unlinked
    directly.

    On Python 3.12+ ``rmtree`` can pass ``os.open`` (which needs flags) to the handler, so a retry
    that cannot be repeated with the path alone is skipped instead of crashing the janitor.
    """

    def _retry(func, target, _exc):
        try:
            os.chmod(os.path.dirname(target), 0o700)
            os.chmod(target, 0o700)
        except OSError:
            pass
        try:
            func(target)
        except (OSError, TypeError):
            pass

    try:
        if os.path.islink(str(path)) or not os.path.isdir(str(path)):
            _retry(os.unlink, str(path), None)
        elif sys.version_info >= (3, 12):
            shutil.rmtree(str(path), onexc=_retry)
        else:
            shutil.rmtree(str(path), onerror=_retry)
    except OSError:
        pass
    return not os.path.lexists(str(path))


def _human_bytes(count: int) -> str:
    """Bytes as a short human string."""
    value = float(count)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024.0 or unit == "TB":
            return ("%d %s" % (value, unit)) if unit == "B" else ("%.1f %s" % (value, unit))
        value /= 1024.0
    return "%d B" % count


def _human_duration(seconds: float) -> str:
    """Duration as a short human string."""
    value = max(0.0, float(seconds))
    if value < 3600.0:
        return "%dm" % int(value // 60)
    if value < 86400.0:
        return "%.1fh" % (value / 3600.0)
    return "%.1fd" % (value / 86400.0)


def default_state_file() -> Path:
    """State file for the once-a-day maintenance runs."""
    return Path(dataroot.state_dir()) / STATE_FILE_NAME


def apply_stamp_key(top: str) -> str:
    """State key holding the last ``--apply`` run time for one checkout."""
    return "last_apply:" + top


def apply_cooldown_left(state_file: str | Path, top: str, cooldown_s: float, now: float) -> float:
    """Seconds left before another ``--apply`` run is allowed, or 0."""
    if cooldown_s <= 0:
        return 0.0
    last = load_state(state_file).get(apply_stamp_key(top))
    last_ts = float(last) if isinstance(last, (int, float)) else 0.0
    if not last_ts:
        return 0.0
    left = cooldown_s - (now - last_ts)
    return left if left > 0 else 0.0


def load_state(path: str | Path) -> dict:
    """Maintenance state as a dict; a broken file reads as empty."""
    try:
        with open(str(path), "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def save_state(path: str | Path, state: dict) -> None:
    """Write the maintenance state, creating its folder. Never raises."""
    try:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".tmp")
        with open(str(tmp), "w", encoding="utf-8") as handle:
            json.dump(state, handle, indent=2, sort_keys=True)
        os.replace(str(tmp), str(target))
    except OSError:
        pass


def _run_cmd(args: list[str], timeout: int = CMD_TIMEOUT_S) -> tuple[int, str]:
    """Run one maintenance command. Returns exit code (-1 on failure) and tail text."""
    try:
        proc = subprocess.run(
            args,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return -1, "did not finish"
    tail = ((proc.stdout or "") + (proc.stderr or "")).strip().splitlines()
    return proc.returncode, (tail[-1] if tail else "")


def run_maintenance(
    state_file: str | Path,
    apply: bool,
    now: float | None = None,
) -> list[dict]:
    """Run the once-a-day disk upkeep. Returns one result row per action."""
    moment = time.time() if now is None else now
    state = load_state(state_file)
    results: list[dict] = []
    plans: list[tuple[str, str, list[str]]] = [("uv_cache_prune", "uv cache prune", ["uv", "cache", "prune"])]
    for key, shown, argv in plans:
        last = state.get(key)
        last_ts = float(last) if isinstance(last, (int, float)) else 0.0
        if moment - last_ts < MAINTENANCE_INTERVAL_S:
            results.append({"action": key, "command": shown, "decision": "skip",
                            "reason": "ran " + _human_duration(moment - last_ts) + " ago"})
            continue
        if not apply:
            results.append({"action": key, "command": shown, "decision": "run",
                            "reason": "due; would run (rerun with --apply)"})
            continue
        if shutil.which(argv[0]) is None:
            results.append({"action": key, "command": shown, "decision": "skip",
                            "reason": argv[0] + " is not on PATH"})
            continue
        state[key] = moment
        save_state(state_file, state)
        code, tail = _run_cmd(argv)
        if code == 0:
            results.append({"action": key, "command": shown, "decision": "run",
                            "reason": "ok" + (": " + tail if tail else "")})
        else:
            results.append({"action": key, "command": shown, "decision": "fail",
                            "reason": "exit " + str(code) + (": " + tail if tail else "")})
    return results


def _parse_pct(raw: str) -> float | None:
    """Percentage text to a float, or None when it does not parse."""
    try:
        value = float(str(raw).strip().rstrip("%"))
    except (TypeError, ValueError):
        return None
    if value < 0 or value > 100:
        return None
    return value


def _dirs_upto(root: Path, max_depth: int):
    """Yield ``root`` and real subdirectories down to ``max_depth`` below it."""
    yield root
    if max_depth <= 0:
        return
    try:
        entries = sorted(root.iterdir(), key=lambda item: item.name)
    except OSError:
        return
    for entry in entries:
        if entry.name == ".git" or entry.is_symlink() or not entry.is_dir():
            continue
        yield from _dirs_upto(entry, max_depth - 1)


def discover_repos(roots: list[str]) -> list[str]:
    """Main checkouts under ``roots`` (depth <= 2) with a linked worktree.

    A candidate must hold a ``.git`` directory (a linked worktree holds a
    ``.git`` file instead), resolve as its own toplevel, and list at
    least one worktree besides itself. Overlapping roots dedupe by real
    path; the result is sorted. Missing roots yield nothing.
    """
    found: dict[str, str] = {}
    for raw in roots:
        root = Path(os.path.expanduser(str(raw)))
        for candidate in _dirs_upto(root, DISCOVER_MAX_DEPTH):
            key = os.path.realpath(str(candidate))
            if key in found or not (candidate / ".git").is_dir():
                continue
            if worktrees.toplevel_of(candidate) != key:
                continue
            if len(worktrees.list_worktrees(candidate)) < 2:
                continue
            found[key] = key
    return [found[key] for key in sorted(found)]


def cmd_janitor(argv: list[str]) -> int:
    """Dispatch ``worktrees janitor``. Dry-run unless ``--apply`` is given."""
    repo: str | None = None
    discovers: list[str] = []
    apply = False
    json_mode = False
    daily = False
    min_age_raw = "2h"
    purge_age_raw = ""
    artifact_age_raw = "24h"
    pressure_age_raw = "6h"
    pressure_raw = str(DEFAULT_PRESSURE_PCT)
    state_file: str | None = None
    cooldown_raw: str | None = None
    skips: set[str] = set()
    args = list(argv or [])
    index = 0
    while index < len(args):
        token = args[index]
        if token == "--apply":
            apply = True
            index += 1
        elif token == "--json":
            json_mode = True
            index += 1
        elif token == "--daily-maintenance":
            daily = True
            index += 1
        elif token == "--repo" and index + 1 < len(args):
            repo = args[index + 1]
            index += 2
        elif token == "--discover" and index + 1 < len(args):
            discovers.append(args[index + 1])
            index += 2
        elif token == "--skip" and index + 1 < len(args):
            skips.add(args[index + 1])
            skips.add(os.path.realpath(args[index + 1]))
            index += 2
        elif token == "--min-age" and index + 1 < len(args):
            min_age_raw = args[index + 1]
            index += 2
        elif token == "--artifact-age" and index + 1 < len(args):
            artifact_age_raw = args[index + 1]
            index += 2
        elif token == "--pressure-age" and index + 1 < len(args):
            pressure_age_raw = args[index + 1]
            index += 2
        elif token == "--pressure-pct" and index + 1 < len(args):
            pressure_raw = args[index + 1]
            index += 2
        elif token == "--purge-age" and index + 1 < len(args):
            purge_age_raw = args[index + 1]
            index += 2
        elif token == "--state-file" and index + 1 < len(args):
            state_file = args[index + 1]
            index += 2
        elif token == "--apply-cooldown" and index + 1 < len(args):
            cooldown_raw = args[index + 1]
            index += 2
        else:
            print(JANITOR_USAGE, end="", file=sys.stderr)
            return errors.USAGE
    if repo is None and not discovers:
        print(
            "worktrees janitor needs --repo <path> or --discover <root>. Run: "
            "python3 agent_dash.py worktrees janitor --repo <path>",
            file=sys.stderr,
        )
        return errors.USAGE
    min_age_s = worktrees.parse_duration(min_age_raw)
    purge_age_s = worktrees.parse_duration(purge_age_raw) if purge_age_raw else None
    artifact_age_s = worktrees.parse_duration(artifact_age_raw)
    pressure_age_s = worktrees.parse_duration(pressure_age_raw)
    pressure_pct = _parse_pct(pressure_raw)
    cooldown_s = 0.0 if cooldown_raw is None else worktrees.parse_duration(cooldown_raw)
    for label, value in (
        ("--min-age", min_age_s),
        ("--artifact-age", artifact_age_s),
        ("--pressure-age", pressure_age_s),
        ("--pressure-pct", pressure_pct),
        ("--apply-cooldown", 0.0 if cooldown_raw is None else cooldown_s),
    ):
        if value is None:
            print(
                "bad " + label + " " + repr(
                    {"--min-age": min_age_raw, "--artifact-age": artifact_age_raw,
                     "--pressure-age": pressure_age_raw, "--pressure-pct": pressure_raw,
                     "--purge-age": purge_age_raw,
                     "--apply-cooldown": cooldown_raw}[label]
                ) + ". Durations look like 30s, 90m, 3h, 2d; the percentage is 0-100. "
                "Run: python3 agent_dash.py worktrees janitor --repo <path>",
                file=sys.stderr,
            )
            return errors.USAGE
    if purge_age_raw and purge_age_s is None:
        print(
            "bad --purge-age " + repr(purge_age_raw) + ". Durations look like 30s, 90m, 3h, 2d. "
            "Run: python3 agent_dash.py worktrees janitor --repo <path>",
            file=sys.stderr,
        )
        return errors.USAGE
    now = time.time()
    state_target = state_file or str(default_state_file())
    sweep = dict(
        apply=apply, json_mode=json_mode, daily=daily, min_age_s=min_age_s,
        purge_age_s=purge_age_s, artifact_age_s=artifact_age_s,
        pressure_age_s=pressure_age_s, pressure_pct=pressure_pct,
        cooldown_s=cooldown_s, state_target=state_target, skips=skips, now=now,
    )
    targets = _janitor_targets(repo, discovers)
    if not discovers and len(targets) == 1:
        top = worktrees.toplevel_of(targets[0])
        if top is None:
            print(
                "repo not found: " + str(targets[0]) + ". Run: "
                "python3 agent_dash.py worktrees janitor --repo <path>",
                file=sys.stderr,
            )
            return errors.NOT_FOUND
        payload, lines = _janitor_sweep(top, **sweep)
        if json_mode:
            errors.emit_json(payload)
        else:
            print("\n".join(lines))
        return errors.OK
    payloads: list[dict] = []
    overall = errors.OK
    for target in targets:
        top = worktrees.toplevel_of(target)
        if top is None:
            payloads.append({"repo": target, "error": "repo not found"})
            if not json_mode:
                print("== " + str(target))
                print("repo not found: " + str(target))
            if overall == errors.OK:
                overall = errors.NOT_FOUND
            continue
        payload, lines = _janitor_sweep(top, **sweep)
        payloads.append(payload)
        if not json_mode:
            print("== " + top)
            print("\n".join(lines))
    if json_mode:
        errors.emit_json({
            "discover": [os.path.realpath(os.path.expanduser(r)) for r in discovers],
            "repos": payloads,
            "counts": _sum_counts(payloads),
        })
    elif not targets:
        print("no repositories with linked worktrees found under " + ", ".join(discovers))
    return overall


def _janitor_targets(repo: str | None, discovers: list[str]) -> list[str]:
    """--repo (when given) plus discovered repos, deduped by real path."""
    targets: list[str] = []
    seen: set[str] = set()
    for candidate in ([repo] if repo else []) + discover_repos(discovers):
        key = os.path.realpath(os.path.expanduser(str(candidate)))
        if key in seen:
            continue
        seen.add(key)
        targets.append(candidate)
    return targets


def _sum_counts(payloads: list[dict]) -> dict:
    """Summed sweep counts; a key stays None when any repo left it unknown."""
    totals: dict = {"reaped": 0, "artifacts": 0, "worktrees": 0,
                    "freed_bytes": 0, "apparent_bytes": 0, "disk_freed_bytes": 0}
    for payload in payloads:
        counts = payload.get("counts") or {}
        for key in totals:
            value = counts.get(key)
            if value is None:
                if key in counts:
                    totals[key] = None
            elif totals[key] is not None:
                totals[key] += int(value)
    return totals


def kept_label(row: dict) -> str:
    """Why one worktree stayed, without the part that differs per worktree."""
    return str(row.get("reason") or "no reason recorded").split(":", 1)[0]


def _janitor_sweep(top, *, apply, json_mode, daily, min_age_s, purge_age_s,
                   artifact_age_s, pressure_age_s, pressure_pct, cooldown_s,
                   state_target, skips, now):
    """One repository sweep. Returns ``(payload, human lines)``; prints nothing."""
    cooldown_left = apply_cooldown_left(state_target, top, cooldown_s, now) if apply else 0.0
    if cooldown_left > 0:
        # A scheduled run right after load or another apply run must not
        # delete again: fall back to a dry run instead of skipping.
        apply = False
    dry_run = not apply
    free_pct = disk_free_pct(top)
    pressure = free_pct is not None and free_pct < pressure_pct
    effective_age_s = min(artifact_age_s, pressure_age_s) if pressure else artifact_age_s
    lines: list[str] = []
    if cooldown_left > 0:
        lines.append(
            "apply cooldown: another --apply run was less than %s ago, running as a dry run"
            % _human_duration(cooldown_s)
        )
    if pressure:
        lines.append(
            "disk pressure: %.1f%% free below %.1f%%, artifact age %s -> %s"
            % (free_pct, pressure_pct, _human_duration(artifact_age_s), _human_duration(pressure_age_s))
        )

    _, rows = worktrees.collect(top, min_age_s, skips, now, purge_age_s)
    for row in rows:
        if row.get("decision") == "reap":
            row["bytes"] = dir_size_bytes(row["path"]) or 0
    free_before = None if dry_run else worktrees.disk_free_bytes(top)
    rows = worktrees.apply_reaps(top, rows, dry_run)
    reaped = [row for row in rows if row.get("decision") == "reap" and row.get("bytes")]
    for row in reaped:
        verb = "would reap" if dry_run else "reaped"
        lines.append("%s %s %s (%s)" % (verb, row["path"], _human_bytes(row.get("bytes", 0)), row.get("reason", "")))

    kept = Counter(kept_label(row) for row in rows if row.get("decision") != "reap")
    lines.extend("kept %d: %s" % (count, label) for label, count in kept.most_common())

    remaining = [
        row
        for row in rows
        if row.get("decision") != "reap" and os.path.isdir(row.get("path", ""))
    ]
    try:
        busy = worktrees.busy_map([row["path"] for row in remaining])
    except Exception:
        busy = {row["path"]: "process scan could not run here" for row in remaining}
    artifact_rows: list[dict] = []
    for row in remaining:
        path = row["path"]
        if busy.get(path):
            continue
        deadline = time.monotonic() + SCAN_DEADLINE_S
        planned, note = plan_artifacts(
            path, effective_age_s, now, deadline, skips, row.get("branch")
        )
        if note:
            continue
        artifact_rows.extend(planned)
    measure_rows(artifact_rows)
    checked: set[str] = set()
    for row in artifact_rows:
        if row["decision"] == "delete" and apply:
            if row["path"] not in checked:
                checked.add(row["path"])
                # ``du`` above can take minutes, so re-check this worktree
                # right before its artifacts go.
                revalidate_rows(artifact_rows, row["path"], effective_age_s, now)
            if row["decision"] == "delete":
                if remove_tree(row["target"]):
                    row["reason"] = row["reason"] + "; deleted"
                else:
                    row["decision"] = "keep"
                    row["reason"] = "delete failed"
        if row["decision"] == "delete":
            verb = "would delete" if dry_run else "deleted"
            lines.append("%s %s %s (%s)" % (verb, row["target"], _human_bytes(row["bytes"]), row["reason"]))
        elif apply or json_mode:
            lines.append("kept %s (%s)" % (row["target"], row["reason"]))

    reaped_count = sum(1 for row in rows if row.get("decision") == "reap")
    reaped_bytes = sum(int(row.get("bytes") or 0) for row in reaped)
    artifact_count = sum(1 for row in artifact_rows if row["decision"] == "delete")
    artifact_bytes = sum(int(row.get("bytes") or 0) for row in artifact_rows if row["decision"] == "delete")
    artifact_worktrees = len({row["path"] for row in artifact_rows if row["decision"] == "delete"})
    freed_bytes = reaped_bytes + artifact_bytes
    disk_freed = (
        None if dry_run else worktrees.disk_reclaimed(free_before, worktrees.disk_free_bytes(top))
    )

    maintenance: list[dict] = []
    if daily:
        maintenance = run_maintenance(state_target, apply, now)
        for row in maintenance:
            lines.append("%s %s (%s)" % (row["decision"], row["command"], row["reason"]))
        if not apply:
            lines.append("maintenance runs are planned only; rerun with --apply")
    if apply and cooldown_s > 0:
        # Remember this apply run so --apply-cooldown can see it. Only runs
        # that ask for a cooldown write the stamp, so a plain --apply never
        # touches the state file.
        stamp_state = load_state(state_target)
        stamp_state[apply_stamp_key(top)] = now
        save_state(state_target, stamp_state)

    payload = {
        "repo": top,
        "apply": apply,
        "dry_run": dry_run,
        "pressure": pressure,
        "free_pct": free_pct,
        "artifact_age_s": effective_age_s,
        "reaped": [row for row in rows if row.get("decision") == "reap"],
        "artifacts": artifact_rows,
        "maintenance": maintenance,
        "counts": {
            "reaped": reaped_count,
            "artifacts": artifact_count,
            "worktrees": artifact_worktrees,
            "freed_bytes": freed_bytes,
            "apparent_bytes": freed_bytes,
            "disk_freed_bytes": disk_freed,
        },
    }
    if disk_freed is None:
        disk_freed_field = "disk_freed_bytes=unknown disk_freed=unknown"
    else:
        disk_freed_field = "disk_freed_bytes=%d disk_freed=%s" % (
            disk_freed,
            _human_bytes(disk_freed),
        )
    answer = (
        "ANSWER: reaped=%d artifacts=%d worktrees=%d freed_bytes=%d freed=%s %s "
        "pressure=%d artifact_age=%ds apply=%d"
        % (
            reaped_count,
            artifact_count,
            artifact_worktrees,
            freed_bytes,
            _human_bytes(freed_bytes),
            disk_freed_field,
            1 if pressure else 0,
            int(effective_age_s),
            1 if apply else 0,
        )
    )
    if not dry_run and freed_bytes:
        lines.append(worktrees.reclaim_note(freed_bytes, disk_freed))
    lines.append(answer)
    return payload, lines
