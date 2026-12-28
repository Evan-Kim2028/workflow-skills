"""Safe git worktree reaper for agent lanes.

A worktree is listed for removal only when every guard holds at once:
clean status, branch merged into the main ref with proof it contributed,
no live process sitting in it or naming it, older than the minimum age, and absent from the
skip list. Dry-run by default; nothing is removed without ``--apply``.

``--purge-age`` is the owner's override for lanes nobody came back to: past
that idle cutoff a worktree is removed whether or not its branch merged. The
branch survives. A worktree with work that removal would lose is kept however
long it sat idle: changed or deleted tracked files, new files git does not
ignore, detached commits no branch or remote holds, or a state git cannot
read. An untracked cargo build folder is rebuildable, so it does not count as work. Busy, locked, skipped, release and main-checkout entries are still kept.

A locked worktree is kept, with one exception: once its exact commit has merged and
it has sat clean for six hours, the forgotten lock no longer protects it.

Merged means the branch tip is an ancestor of the main ref and the
tip sits off the main ref first-parent line, so a worktree created fresh
from the main ref with no commits of its own is kept even though its tip
is trivially an ancestor. A merged pull request for the branch counts as
merged too, which covers squash merges whose tips never become
ancestors. Fast-forward merges read as fresh and are kept; that is the
safe direction, and ``git branch -d`` would refuse nothing here because
removal is skipped first.

A detached HEAD has no branch, so its proof is simpler: the HEAD commit
is an ancestor of the main ref, which means nothing on it is missing from
main. Such a worktree is reaped under the same clean, idle, process and
age guards, and no branch is deleted for it.

Removal uses ``git worktree remove`` without ``--force`` and
``git branch -d`` without ``-D``, so git itself refuses anything
unexpected. Process checks read per-process cwd entries with bounded
timeouts and a capped pid list, falling back across Linux procfs and
the ``lsof`` tool found on other systems.

``worktrees janitor`` (see :mod:`dash.wtjanitor`) wraps this sweep: it
reaps first, then deletes only stale regenerable artifact folders from
the worktrees that remain, so kept lanes stop holding hundreds of
gigabytes of dependency checkouts.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from dash import errors

WORKTREES_USAGE = """agent-dash worktrees reaper and disk janitor

  python3 agent_dash.py worktrees reap --repo <path> [--apply] [--skip <path-or-branch>] [--min-age <dur>] [--purge-age <dur>] [--json]
  python3 agent_dash.py worktrees janitor (--repo <path> | --discover <root>) [--apply] [--min-age 2h] [--purge-age <dur>] [--artifact-age 24h] [--pressure-pct 12] [--daily-maintenance] [--json]

Dry-run by default: prints what would go, removes nothing. Pass --apply
to remove worktrees and delete their branches. Every guard must hold:
clean status, branch merged into origin/main with a real contribution
(or a merged pull request; a detached HEAD on origin/main), no process
cwd or command line points at it, older than --min-age (default 3h, the
worker timeout), and not on the skip list. Durations look like 30s, 90m, 3h, 2d, or bare seconds.

--purge-age overrides the merge guard: a worktree idle past that cutoff is
removed even when its branch never merged. The branch is kept. Worktrees with
uncommitted or new files, or detached commits no branch or remote holds, stay,
as do busy, locked, skipped, release and main entries.

A lock is honoured until the worktree's exact commit has merged and it has been
clean and idle for 6h. After that it is unlocked and removed like any other.

`janitor` runs the same reap, then deletes stale regenerable artifact
folders (.venv, node_modules, tool caches) from the worktrees that
remain. See `worktrees janitor --help` for its guards.
"""

MAIN_REF = "origin/main"
DEFAULT_MIN_AGE_S = 3.0 * 3600.0
LOCKED_MERGED_IDLE_S = 6.0 * 3600.0
GIT_TIMEOUT_S = 30
STATUS_TIMEOUT_S = 180
WORKTREE_REMOVE_TIMEOUT_S = 600
GH_TIMEOUT_S = 60
MERGED_PR_LOOKBACK = 1000
PS_TIMEOUT_S = 10
MAX_PIDS = 4096

_DURATION = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhdSMHD]?)\s*$")
_DURATION_SCALE = {"": 1.0, "s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}


def parse_duration(raw: str) -> float | None:
    """Duration text to seconds, or None when it does not parse."""
    match = _DURATION.match(raw or "")
    if not match:
        return None
    scale = _DURATION_SCALE.get(match.group(2).lower(), None)
    if scale is None:
        return None
    try:
        value = float(match.group(1))
    except ValueError:
        return None
    if value < 0:
        return None
    return value * scale


def _run_git(repo: str | Path, *args: str, timeout: int = GIT_TIMEOUT_S) -> subprocess.CompletedProcess[str]:
    """Run one git command inside ``repo``. Never raises."""
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=False,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def toplevel_of(repo: str | Path) -> str | None:
    """Absolute main-checkout path of ``repo``, or None outside git."""
    try:
        proc = _run_git(repo, "rev-parse", "--show-toplevel")
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    top = (proc.stdout or "").strip()
    return os.path.realpath(top) if top else None


def list_worktrees(repo: str | Path) -> list[dict]:
    """Porcelain worktree list as dicts with path, branch, and flags."""
    try:
        proc = _run_git(repo, "worktree", "list", "--porcelain")
    except (OSError, subprocess.TimeoutExpired):
        return []
    if proc.returncode != 0:
        return []
    found: list[dict] = []
    current: dict | None = None
    for line in (proc.stdout or "").splitlines():
        if line.startswith("worktree "):
            if current is not None:
                found.append(current)
            current = {
                "path": os.path.realpath(line[len("worktree "):].strip()),
                "branch": None,
                "head": None,
                "bare": False,
                "detached": False,
                "locked": False,
                "lock_reason": "",
            }
        elif line == "locked" or line.startswith("locked "):
            if current is not None:
                current["locked"] = True
                current["lock_reason"] = line[len("locked"):].strip()
        elif line.startswith("HEAD "):
            if current is not None:
                current["head"] = line[len("HEAD "):].strip() or None
        elif line == "bare":
            if current is not None:
                current["bare"] = True
        elif line == "detached":
            if current is not None:
                current["detached"] = True
        elif line.startswith("branch "):
            if current is not None:
                ref = line[len("branch "):].strip()
                if ref.startswith("refs/heads/"):
                    ref = ref[len("refs/heads/"):]
                current["branch"] = ref
    if current is not None:
        found.append(current)
    return found


AGE_WALK_MAX_FILES = 50_000
AGE_WALK_DEADLINE_S = 2.0
AGE_SKIP_DIRS = frozenset(
    {
        ".git",
        ".venv",
        ".tox",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".codegraph",
        "__pycache__",
        "node_modules",
    }
)


def newest_mtime(path: str, deadline_s: float = AGE_WALK_DEADLINE_S) -> float | None:
    """Newest mtime anywhere under ``path``, or None when nothing can be read.

    A directory's own mtime only moves when a direct child is added or removed, so a worktree
    whose lane only edited ``api/src/...`` looked hours younger than it was and every reaper age
    gate let it through. The folder mtime is therefore ignored: the seed is the worktree's ``.git``
    pointer file (written when the worktree was added), and every file under the worktree except
    ``.git`` itself counts. The scan prunes the regenerable and index folders and stops at a file
    count or a deadline: an early stop can only under-report the newest mtime, which keeps the
    worktree, so the failure direction is the safe one.
    """
    if not os.path.isdir(path):
        return None
    newest: float | None = None
    try:
        git_file = os.path.join(path, ".git")
        if os.path.isfile(git_file):
            newest = os.stat(git_file).st_mtime
    except OSError:
        newest = None
    deadline = time.monotonic() + deadline_s
    seen = 0
    for root, dirs, files in os.walk(path):
        dirs[:] = [name for name in dirs if name not in AGE_SKIP_DIRS]
        for name in files:
            if name == ".git":
                continue
            seen += 1
            try:
                stamp = os.stat(os.path.join(root, name)).st_mtime
            except OSError:
                continue
            if newest is None or stamp > newest:
                newest = stamp
            if seen >= AGE_WALK_MAX_FILES or time.monotonic() > deadline:
                return newest
        if time.monotonic() > deadline:
            return newest
    return newest


def worktree_age_s(path: str, now: float | None = None) -> float | None:
    """Age of the worktree's newest activity in seconds, or None when unknown."""
    stamp = newest_mtime(path)
    if stamp is None:
        return None
    moment = time.time() if now is None else now
    return moment - stamp


def is_cargo_output(folder: str) -> bool:
    """True for a real folder that cargo itself marked as a rebuildable build folder."""
    return (
        os.path.isdir(folder)
        and not os.path.islink(folder)
        and os.path.isfile(os.path.join(folder, "CACHEDIR.TAG"))
        and os.path.isfile(os.path.join(folder, ".rustc_info.json"))
    )


def scan_changes(path: str) -> tuple[list[str], str]:
    """Untracked cargo build folders, plus why the worktree holds other changes (empty when none)."""
    try:
        proc = subprocess.run(
            ["git", "-C", path, "status", "--porcelain=v1", "-z", "--untracked-files=normal"],
            check=False,
            capture_output=True,
            text=True,
            timeout=STATUS_TIMEOUT_S,
        )
    except (OSError, subprocess.TimeoutExpired):
        return [], "git status did not finish"
    if proc.returncode != 0:
        detail = (proc.stderr or "").strip().splitlines()
        return [], "git status failed: " + (detail[0] if detail else "unknown error")
    builds: list[str] = []
    for item in (proc.stdout or "").split("\0"):
        if not item:
            continue
        folder = os.path.join(path, item[3:].rstrip("/"))
        if item.startswith("?? ") and item.endswith("/") and is_cargo_output(folder):
            builds.append(folder)
        else:
            return [], "dirty worktree with uncommitted changes"
    return builds, ""


def is_clean(path: str) -> tuple[bool, str]:
    """True with an empty note when the worktree holds nothing but rebuildable cargo output."""
    grime = scan_changes(path)[1]
    return not grime, grime


def remove_build_folders(path: str) -> bool:
    """Delete untracked cargo build folders, which git worktree remove would refuse over."""
    builds, grime = scan_changes(path)
    if grime:
        return False
    for folder in builds:
        shutil.rmtree(folder, ignore_errors=True)
    return not any(os.path.lexists(folder) for folder in builds)


def unsaved_work(path: str) -> str:
    """Why removing this worktree would lose work, or empty when it would not."""
    clean, grime = is_clean(path)
    if not clean:
        return grime
    try:
        attached = _run_git(path, "symbolic-ref", "--quiet", "HEAD")
        if attached.returncode == 0:
            return ""
        orphans = _run_git(
            path, "rev-list", "--max-count=1", "HEAD", "--not", "--branches", "--remotes"
        )
    except (OSError, subprocess.TimeoutExpired):
        return "commit check did not finish"
    if orphans.returncode != 0:
        return "commit check failed"
    if (orphans.stdout or "").strip():
        return "detached commits are on no branch or remote"
    return ""


def branch_tip(repo: str | Path, branch: str) -> str | None:
    """Branch tip sha, or None when the branch is gone."""
    try:
        proc = _run_git(repo, "rev-parse", "--verify", branch)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    tip = (proc.stdout or "").strip()
    return tip or None


def is_ancestor(repo: str | Path, tip: str, ref: str = MAIN_REF) -> bool:
    """True when ``tip`` is an ancestor of ``ref``. Errors read as False."""
    try:
        proc = _run_git(repo, "merge-base", "--is-ancestor", tip, ref)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0


def first_parent_set(repo: str | Path, ref: str = MAIN_REF) -> set[str] | None:
    """Shas on the main ref first-parent line, or None when it cannot resolve."""
    try:
        proc = _run_git(repo, "rev-list", "--first-parent", ref)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return set((proc.stdout or "").split())


_MERGED_HEADS: dict[str, frozenset[str]] = {}


def merged_pr_heads(repo: str | Path) -> frozenset[str]:
    """Head branch names of the recent merged pull requests, one ``gh`` call per repo per run.

    A failed or timed-out lookup reads as no merged pull requests, which
    keeps worktrees rather than removing them. The result is cached for the
    life of the process, so a sweep of hundreds of worktrees costs one call.
    """
    key = os.path.realpath(str(repo))
    if key in _MERGED_HEADS:
        return _MERGED_HEADS[key]
    heads: frozenset[str] = frozenset()
    try:
        proc = subprocess.run(
            ["gh", "pr", "list", "--state", "merged", "--limit", str(MERGED_PR_LOOKBACK),
             "--json", "headRefName"],
            check=False,
            capture_output=True,
            text=True,
            timeout=GH_TIMEOUT_S,
            cwd=str(repo),
        )
        if proc.returncode == 0:
            payload = json.loads(proc.stdout or "[]")
            if isinstance(payload, list):
                heads = frozenset(
                    str(item.get("headRefName", "")) for item in payload if isinstance(item, dict)
                )
    except (OSError, subprocess.TimeoutExpired, ValueError):
        heads = frozenset()
    _MERGED_HEADS[key] = heads
    return heads


def merged_pr_has_tip(repo: str | Path, branch: str, tip: str) -> bool:
    """True when a merged pull request from ``branch`` ended at exactly ``tip``."""
    try:
        proc = subprocess.run(
            ["gh", "pr", "list", "--state", "merged", "--head", branch, "--json", "headRefOid"],
            check=False,
            capture_output=True,
            text=True,
            timeout=GH_TIMEOUT_S,
            cwd=str(repo),
        )
        payload = json.loads(proc.stdout or "[]") if proc.returncode == 0 else []
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return False
    return isinstance(payload, list) and any(
        isinstance(item, dict) and item.get("headRefOid") == tip for item in payload
    )


def lock_outlived_merge(repo: str | Path, entry: dict, age_s: float) -> bool:
    """True when a locked worktree's own commit has merged and nobody touched it for hours."""
    branch, tip = entry.get("branch"), entry.get("head")
    if not branch or not tip or age_s < LOCKED_MERGED_IDLE_S:
        return False
    if is_ancestor(repo, tip):
        line = first_parent_set(repo)
        if line is not None and tip not in line:
            return True
    return merged_pr_has_tip(repo, branch, tip)


def gh_pr_merged(repo: str | Path, branch: str) -> bool:
    """True when a merged pull request has ``branch`` as its head."""
    return branch in merged_pr_heads(repo)


def merged_state(repo: str | Path, branch: str) -> tuple[bool, str]:
    """Merged verdict plus the human reason for the decision table."""
    tip = branch_tip(repo, branch)
    if tip is None:
        return False, "branch is gone from the repo"
    ancestor = is_ancestor(repo, tip)
    if ancestor:
        line = first_parent_set(repo)
        if line is not None and tip not in line:
            return True, "merged into " + MAIN_REF + " with contributions"
        if gh_pr_merged(repo, branch):
            return True, "pull request merged for " + branch
        if line is None:
            return False, "contribution check did not finish"
        return False, "no commits beyond the fork point (fresh from main)"
    if gh_pr_merged(repo, branch):
        return True, "pull request merged for " + branch
    return False, "tip is not an ancestor of " + MAIN_REF + " (unmerged)"


def detached_state(repo: str | Path, head: str) -> tuple[bool, str]:
    """Merged verdict for a detached HEAD: its commit is already on the main ref."""
    if is_ancestor(repo, head):
        return True, "detached HEAD is an ancestor of " + MAIN_REF
    return False, "detached HEAD is not on " + MAIN_REF + " (unmerged)"


def _proc_scan() -> tuple[list[int], bool]:
    """Bounded pid list plus a partial flag. Never raises.

    ``partial`` is True when the list hit :data:`MAX_PIDS`, so processes
    beyond the cap were never examined, and when no pid could be listed at
    all (``ps`` failed, timed out, or returned nothing). A truncated list must never read
    as a complete scan: callers keep every candidate in that case.
    """
    try:
        entries = os.listdir("/proc")
    except OSError:
        entries = []
    pids = [int(name) for name in entries if name.isdigit()]
    if pids:
        return pids[:MAX_PIDS], len(pids) > MAX_PIDS
    try:
        proc = subprocess.run(
            ["ps", "-eo", "pid="],
            check=False,
            capture_output=True,
            text=True,
            timeout=PS_TIMEOUT_S,
        )
    except (OSError, subprocess.TimeoutExpired):
        return [], True
    if proc.returncode != 0:
        return [], True
    out: list[int] = []
    partial = False
    for token in (proc.stdout or "").split():
        try:
            out.append(int(token))
        except ValueError:
            continue
        if len(out) >= MAX_PIDS:
            partial = True
            break
    return out, partial or not out


def _proc_pids() -> list[int]:
    """Bounded pid list from procfs, else one ps call. Never raises."""
    return _proc_scan()[0]


def _has_procfs() -> bool:
    """True when per-process procfs entries are readable here."""
    try:
        return os.path.isdir("/proc/1")
    except OSError:
        return False


def _cwd_table(pids: list[int]) -> dict[int, str] | None:
    """Pid to cwd map. None when no source answers. Never raises."""
    if _has_procfs():
        table: dict[int, str] = {}
        for pid in pids:
            try:
                table[pid] = os.path.realpath(os.readlink("/proc/" + str(pid) + "/cwd"))
            except OSError:
                continue
        return table
    try:
        proc = subprocess.run(
            ["lsof", "-d", "cwd", "-n", "-Fpn"],
            check=False,
            capture_output=True,
            text=True,
            timeout=PS_TIMEOUT_S,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    table = {}
    pid = -1
    for line in (proc.stdout or "").splitlines():
        if line.startswith("p"):
            try:
                pid = int(line[1:])
            except ValueError:
                pid = -1
        elif line.startswith("n") and pid > 0:
            table[pid] = os.path.realpath(line[1:])
    return table


def _command_table(pids: list[int]) -> dict[int, str] | None:
    """Pid to command line map. None when the source fails; never raises."""
    if _has_procfs():
        table = {}
        for pid in pids:
            try:
                with open("/proc/" + str(pid) + "/cmdline", "rb") as handle:
                    raw = handle.read(65536)
            except OSError:
                continue
            table[pid] = raw.replace(b"\x00", b" ").decode("utf-8", "replace")
        return table
    try:
        proc = subprocess.run(
            ["ps", "-eo", "pid,command"],
            check=False,
            capture_output=True,
            text=True,
            timeout=PS_TIMEOUT_S,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    table = {}
    for line in (proc.stdout or "").splitlines()[1:]:
        head, _, tail = line.strip().partition(" ")
        try:
            pid = int(head.strip())
        except ValueError:
            continue
        if tail.strip():
            table[pid] = tail.strip()
    return table


def path_size_bytes(path: str | Path) -> int | None:
    """Apparent size of one path via ``du -sk``, or None when it cannot tell.

    Apparent, not physical: blocks shared with a copy-on-write clone or a
    hardlink are counted here at full size. Use ``disk_free_bytes`` before
    and after a run for what the volume really gave back.
    """
    try:
        proc = subprocess.run(
            ["du", "-skx", str(path)],
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    first = (proc.stdout or "").strip().split()
    if not first:
        return None
    try:
        return int(first[0]) * 1024
    except ValueError:
        return None


def disk_free_bytes(path: str | Path) -> int | None:
    """Free bytes on the volume holding ``path``, or None when it cannot tell.

    This is the physical number. Summing the apparent size of removed files
    overstates it wherever copies share blocks (APFS clones, reflinks,
    hardlinks), so a report that frees a cloned ``.venv`` per worktree can
    claim a hundred gigabytes while the volume gives back three.
    """
    try:
        usage = shutil.disk_usage(str(path))
    except OSError:
        return None
    return int(usage.free)


def disk_reclaimed(before: int | None, after: int | None) -> int | None:
    """Bytes the volume actually gave back between two free-space reads.

    None only when a read failed. Zero is a real answer: removing a set of
    clone copies can give back nothing, and the report has to say so rather
    than fall back to the apparent size. Other writers can take space during
    a run, so a negative delta reports as zero.
    """
    if before is None or after is None:
        return None
    return max(0, after - before)


def human_bytes(count: int) -> str:
    """Bytes as a short human string."""
    value = float(count)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024.0 or unit == "TB":
            return ("%d %s" % (value, unit)) if unit == "B" else ("%.1f %s" % (value, unit))
        value /= 1024.0
    return "%d B" % count


def reclaim_note(apparent: int, on_disk: int | None) -> str:
    """One line separating apparent size from what the disk gave back."""
    shared = (
        "those blocks were shared with a copy-on-write clone or a hardlink, "
        "or other writers took the space during the run"
    )
    if on_disk is None:
        return (
            "apparent %s removed; physical reclaim could not be measured here "
            "(a copy-on-write clone or hardlink can share those blocks)" % human_bytes(apparent)
        )
    if on_disk == 0:
        return "apparent %s removed, 0 B reclaimed on disk: %s" % (
            human_bytes(apparent),
            shared,
        )
    if apparent >= 100 * 1024 * 1024 and on_disk * 2 < apparent:
        return (
            "apparent %s removed, %s reclaimed on disk: most of it was shared "
            "blocks, so the apparent total was never occupying the volume"
            % (human_bytes(apparent), human_bytes(on_disk))
        )
    return "apparent %s removed, %s reclaimed on disk" % (
        human_bytes(apparent),
        human_bytes(on_disk),
    )


def busy_map(paths: list[str]) -> dict[str, str]:
    """Worktree paths holding a live process, each mapped to its reason."""
    targets = {os.path.realpath(path): path for path in paths}
    mine = os.getpid()
    pids, partial = _proc_scan()
    if partial:
        # The pid list was truncated, so a busy process may sit past the
        # cap. Keep every candidate rather than delete on a partial scan.
        return {path: "process scan incomplete (pid cap or ps failure)" for path in paths}
    pids = [pid for pid in pids if pid != mine]
    try:
        cwds = _cwd_table(pids)
    except Exception:
        cwds = None
    try:
        commands = _command_table(pids)
    except Exception:
        commands = None
    if cwds is None or commands is None:
        return {path: "process scan could not run here" for path in paths}
    busy: dict[str, str] = {}
    for pid in pids:
        cwd = (cwds or {}).get(pid)
        if cwd:
            for target, shown in targets.items():
                if shown in busy:
                    continue
                if cwd == target or cwd.startswith(target + os.sep):
                    busy[shown] = "process holds the worktree as its cwd"
        command = commands.get(pid, "")
        if command:
            for target, shown in targets.items():
                if shown in busy:
                    continue
                if target in command or shown in command:
                    busy[shown] = "worktree path is on a process command line"
        if len(busy) == len(targets):
            break
    return busy


def main_branch_now(repo: str | Path) -> str | None:
    """Branch checked out in the main checkout, or None when unclear."""
    try:
        proc = _run_git(repo, "symbolic-ref", "--short", "HEAD")
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    name = (proc.stdout or "").strip()
    return name or None


RELEASE_SEGMENT = os.sep + os.path.join("agent-dash", "releases") + os.sep


def decide(
    repo: str | Path,
    entry: dict,
    top: str,
    main_now: str | None,
    min_age_s: float,
    skips: set[str],
    now: float,
    busy_reason: str = "",
    purge_age_s: float | None = None,
) -> dict:
    """One decision row for a worktree entry. Keeps on any doubt.

    ``purge_age_s`` is the owner's idle cutoff: past it a worktree goes whether or not its branch
    merged. The branch is kept. Unsaved work, busy, locked, skipped, release and main entries
    still stay.
    """
    path = entry.get("path", "")
    branch = entry.get("branch")
    row = {"path": path, "branch": branch or "-", "decision": "keep", "reason": ""}
    if entry.get("bare"):
        row["reason"] = "bare entry holds no checkout"
        return row
    if not branch and not entry.get("head"):
        row["reason"] = "no branch or HEAD to verify"
        return row
    if path == top:
        row["reason"] = "is the main checkout"
        return row
    if RELEASE_SEGMENT in str(path) + os.sep:
        row["reason"] = "agent-dash deploy release (releases/CURRENT and PREVIOUS run from these)"
        return row
    if branch in skips or path in skips:
        row["reason"] = "on the skip list"
        return row
    if main_now is not None and branch == main_now:
        row["reason"] = "branch is checked out in the main checkout"
        return row
    if busy_reason.startswith("process holds") or busy_reason.startswith("worktree path"):
        row["reason"] = busy_reason
        return row
    if busy_reason:
        row["reason"] = busy_reason
        return row
    age = worktree_age_s(path, now)
    if age is None:
        row["reason"] = "worktree age is unknown"
        return row
    unsaved = unsaved_work(path)
    if unsaved:
        row["reason"] = unsaved
        return row
    if entry.get("locked"):
        if not lock_outlived_merge(repo, entry, age):
            row["reason"] = "locked: " + (entry.get("lock_reason") or "no reason given")
            return row
        row["decision"] = "reap"
        row["locked"] = True
        row["lock_reason"] = entry.get("lock_reason") or ""
        row["reason"] = "merged, clean and idle; the lock outlived the merge"
        return row
    if purge_age_s is not None and age >= purge_age_s:
        row["decision"] = "reap"
        row["purge"] = True
        row["reason"] = "idle past the purge age (branch kept)"
        return row
    if age < min_age_s:
        row["reason"] = "younger than the minimum age"
        return row
    if branch:
        merged, why = merged_state(repo, branch)
    else:
        merged, why = detached_state(repo, entry["head"])
    if not merged:
        row["reason"] = why
        return row
    row["decision"] = "reap"
    row["reason"] = why + "; clean; idle; old enough"
    return row


def remove_worktree(repo: str | Path, path: str, force: bool = False) -> tuple[bool, str]:
    """Remove one worktree, without force by default. Reports ok plus detail."""
    args = ["worktree", "remove"] + (["--force"] if force else []) + [path]
    try:
        proc = _run_git(repo, *args, timeout=WORKTREE_REMOVE_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired):
        return False, "git worktree remove did not finish"
    if proc.returncode != 0:
        detail = (proc.stderr or "").strip().splitlines()
        return False, "git worktree remove refused: " + (detail[0] if detail else "unknown error")
    return True, "worktree removed"


def remove_locked_worktree(repo: str | Path, path: str, lock_reason: str) -> tuple[bool, str]:
    """Unlock and remove one worktree, putting the lock back when removal fails."""
    try:
        unlocked = _run_git(repo, "worktree", "unlock", path)
    except (OSError, subprocess.TimeoutExpired):
        return False, "git worktree unlock did not finish"
    if unlocked.returncode != 0:
        return False, "git worktree unlock refused"
    ok, detail = remove_worktree(repo, path)
    if not ok:
        try:
            _run_git(repo, "worktree", "lock", "--reason", lock_reason, path)
        except (OSError, subprocess.TimeoutExpired):
            detail += "; the lock could not be put back"
    return ok, detail


def delete_branch(repo: str | Path, branch: str) -> tuple[bool, str]:
    """Delete one branch without force. Reports ok plus detail."""
    try:
        proc = _run_git(repo, "branch", "-d", branch)
    except (OSError, subprocess.TimeoutExpired):
        return False, "git branch -d did not finish"
    if proc.returncode != 0:
        detail = (proc.stderr or "").strip().splitlines()
        return False, "git branch -d refused: " + (detail[0] if detail else "unknown error")
    return True, "branch deleted"


def collect(
    repo: str | Path,
    min_age_s: float,
    skips: set[str],
    now: float,
    purge_age_s: float | None = None,
) -> tuple[str | None, list[dict]]:
    """Toplevel path plus one decision row per worktree. Empty on no git."""
    top = toplevel_of(repo)
    if top is None:
        return None, []
    main_now = main_branch_now(top)
    entries = [entry for entry in list_worktrees(top) if entry.get("path") != top and not entry.get("bare")]
    try:
        busy = busy_map([str(entry.get("path", "")) for entry in entries])
    except Exception:
        busy = {}
    rows: list[dict] = []
    for entry in entries:
        path = str(entry.get("path", ""))
        rows.append(
            decide(top, entry, top, main_now, min_age_s, skips, now, busy.get(path, ""), purge_age_s)
        )
    rows.sort(key=lambda item: item.get("path", ""))
    return top, rows


def apply_reaps(top: str, rows: list[dict], dry_run: bool) -> list[dict]:
    """Remove approved worktrees and delete their branches unless dry-run."""
    for row in rows:
        if row.get("decision") != "reap":
            continue
        if dry_run:
            row["reason"] = row.get("reason", "") + " (would remove; rerun with --apply)"
            continue
        if not row.get("bytes"):
            row["bytes"] = path_size_bytes(row["path"])
        unsaved = unsaved_work(row["path"])
        if unsaved:
            row["decision"] = "keep"
            row["reason"] = unsaved
            continue
        if not remove_build_folders(row["path"]):
            row["decision"] = "keep"
            row["reason"] = "build folder could not be removed"
            continue
        if row.get("locked"):
            ok, detail = remove_locked_worktree(top, row["path"], row["lock_reason"])
        else:
            ok, detail = remove_worktree(top, row["path"])
        if not ok:
            row["decision"] = "keep"
            row["reason"] = detail
            continue
        branch = row.get("branch", "")
        if branch in ("", "-"):
            row["reason"] = "removed detached worktree; no branch to delete"
            continue
        good, gone = delete_branch(top, branch)
        if good:
            row["reason"] = "removed worktree and deleted branch"
        else:
            row["reason"] = "removed worktree; " + gone
    return rows


def format_table(rows: list[dict]) -> str:
    """Human table with path, branch, decision, and reason columns."""
    head = ("path", "branch", "decision", "reason")
    widths = [len(text) for text in head]
    body: list[tuple[str, str, str, str]] = []
    for row in rows:
        cells = (
            str(row.get("path", "")),
            str(row.get("branch", "")),
            str(row.get("decision", "")),
            str(row.get("reason", "")),
        )
        body.append(cells)
        for index, cell in enumerate(cells):
            widths[index] = max(widths[index], len(cell))
    lines = ["  ".join(head[index].ljust(widths[index]) for index in range(4))]
    for cells in body:
        lines.append("  ".join(cells[index].ljust(widths[index]) for index in range(4)))
    return "\n".join(lines)


def cmd_worktrees(argv: list[str]) -> int:
    """Dispatch ``worktrees reap``. Dry-run unless ``--apply`` is given."""
    args = list(argv or [])
    if not args or args[0] in ("-h", "--help"):
        print(WORKTREES_USAGE, end="")
        return 0 if args and args[0] in ("-h", "--help") else errors.USAGE
    if args[0] == "janitor":
        from dash import wtjanitor

        if len(args) > 1 and args[1] in ("-h", "--help"):
            print(wtjanitor.JANITOR_USAGE, end="")
            return 0
        return wtjanitor.cmd_janitor(args[1:])
    if args[0] != "reap":
        print(WORKTREES_USAGE, end="", file=sys.stderr)
        return errors.USAGE
    repo: str | None = None
    apply = False
    json_mode = False
    min_age_raw = "3h"
    purge_age_raw = ""
    skips: set[str] = set()
    index = 1
    while index < len(args):
        token = args[index]
        if token == "--apply":
            apply = True
            index += 1
        elif token == "--json":
            json_mode = True
            index += 1
        elif token == "--repo" and index + 1 < len(args):
            repo = args[index + 1]
            index += 2
        elif token == "--skip" and index + 1 < len(args):
            skips.add(args[index + 1])
            skips.add(os.path.realpath(args[index + 1]))
            index += 2
        elif token == "--min-age" and index + 1 < len(args):
            min_age_raw = args[index + 1]
            index += 2
        elif token == "--purge-age" and index + 1 < len(args):
            purge_age_raw = args[index + 1]
            index += 2
        else:
            print(WORKTREES_USAGE, end="", file=sys.stderr)
            return errors.USAGE
    if repo is None:
        print(
            "worktrees reap needs --repo <path>. Run: python3 agent_dash.py worktrees reap --repo <path>",
            file=sys.stderr,
        )
        return errors.USAGE
    min_age_s = parse_duration(min_age_raw)
    if min_age_s is None:
        print(
            "bad --min-age " + repr(min_age_raw) + ". Use like 30s, 90m, 3h, 2d. "
            "Run: python3 agent_dash.py worktrees reap --repo <path>",
            file=sys.stderr,
        )
        return errors.USAGE
    purge_age_s = parse_duration(purge_age_raw) if purge_age_raw else None
    if purge_age_raw and purge_age_s is None:
        print(
            "bad --purge-age " + repr(purge_age_raw) + ". Use like 4h, 2d. "
            "Run: python3 agent_dash.py worktrees reap --repo <path>",
            file=sys.stderr,
        )
        return errors.USAGE
    top, rows = collect(repo, min_age_s, skips, time.time(), purge_age_s)
    if top is None:
        print(
            "repo not found: " + str(repo) + ". Run: python3 agent_dash.py worktrees reap --repo <path>",
            file=sys.stderr,
        )
        return errors.NOT_FOUND
    free_before = disk_free_bytes(top) if apply else None
    rows = apply_reaps(top, rows, not apply)
    on_disk = disk_reclaimed(free_before, disk_free_bytes(top)) if apply else None
    apparent = sum(int(row.get("bytes") or 0) for row in rows if row.get("decision") == "reap")
    if json_mode:
        errors.emit_json(
            {
                "repo": top,
                "apply": apply,
                "worktrees": rows,
                "apparent_bytes": apparent,
                "disk_reclaimed_bytes": on_disk,
            }
        )
        return errors.OK
    if not rows:
        errors.emit_human("no linked worktrees under " + top, json_mode)
        return errors.OK
    text = format_table(rows)
    if on_disk is not None or (apply and apparent):
        text += "\n" + reclaim_note(apparent, on_disk)
    errors.emit_human(text, json_mode)
    return errors.OK
