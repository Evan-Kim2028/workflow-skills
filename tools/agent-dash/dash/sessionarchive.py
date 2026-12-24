"""Native agent-session archive: lossless ``tar.zst``, VictoriaLogs rows, reclaim.

The laptop holds the native session history of several coding agents
(Claude Code, Codex, Grok build, Cursor, Command Code, pi, muse). This
module packs each finished *unit* of that history into a lossless
``tar.zst`` under ``<dest>/archive/<tool>/<unit>.tar.zst``, ingests its
transcript lines into the loopback VictoriaLogs store for analytics, and,
after a longer idle window, deletes the original once the archive has been
re-verified. Any unit can be restored byte-for-byte.

Unlike ``dash.logarchive`` (which strips base64 images), this archive is
lossless: the tar holds the original bytes. The store row text is *not*
lossless: base64 runs are replaced by a marker (``dash.logfilter``) before
``vlogs.make_row``, so the searchable copy stays lean while the tar remains
the source of truth. A row carries ``path`` (the unit id) and ``label`` (the
session id) only; the old duplicate ``unit``/``session`` fields are gone.
The two share the manifest/lock conventions, the ``open_paths`` liveness
probe and the zstd helpers.

Pieces:

* ``TOOLS`` is a data registry: one entry per tool with its root and a
  discovery function. A root that does not exist is reported ``absent``.
* ``pack`` streams a PAX tar of the unit's members into ``zstd -12
  --long=27 -T2`` and hashes every member while reading, so a 500 MB
  member costs bounded memory. Archives are versioned
  (``<key>.<seq>.tar.zst``) and a pack never replaces an existing file.
* ``verify_archive`` streams the copy back through ``tarfile`` and compares
  every member's sha256 and size before the atomic rename.
* ``ingest_unit`` is at-least-once: every row carries ``line``, verification
  is ``count_uniq(member, line)``, and a retry resends from the last
  confirmed line. A rewrite bumps ``rev``. Base64 is stripped from the row
  text and the stripped byte count is recorded in the manifest.
* ``reclaim_unit`` is a journaled two-phase move: preconditions, a
  ``reclaiming`` manifest record, rename into ``state/trash``, re-hash, then
  delete the trash. ``recover_trash`` resolves a crash at any step.
* ``restore`` extracts to a temp dir, accepts only manifest members as
  regular files, verifies every hash, and refuses to overwrite.

Entry points: ``main(argv)`` (the CLI, ``agent_dash.py logs sessions``) and
``run(opts)`` (for tests and a later hook).
"""

from __future__ import annotations

import calendar
import fcntl
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

from dash import logarchive, logfilter, vlogs
from dash.dataroot import state_dir as _state_dir

#: The archive dest. It must stay outside the macOS privacy (TCC) folders
#: (``~/Documents``, ``~/Desktop``, ``~/Downloads``, iCloud Drive): a launchd
#: job has no TCC grant for them, so a scheduled run there fails with EPERM
#: and used to hang. ``~/Documents/data/agent-sessions`` is a browsing
#: symlink to this folder, never the real dest.
DEFAULT_DEST = "~/.local/share/agent-sessions"
#: Path markers that anchor a legacy absolute record to the current dest.
#: A record written before the dest moved carries only an absolute path;
#: when that path is gone, the tail from one of these markers is resolved
#: against the current dest. Nothing else is guessed.
LEGACY_PATH_MARKERS = ("/archive/", "/state/trash/")
DEFAULT_MIN_IDLE_HOURS = 6.0
DEFAULT_RECLAIM_DAYS = 14.0
DEFAULT_MAX_MINUTES = 90.0
#: Warn (but still run) when the dest volume has less free space than this.
DISK_WARN_GB = 30.0
#: zstd settings for new units. ``-19 --long=31`` is the slow, small end of
#: the range: a unit is written once and read rarely, so the CPU is spent
#: once and the bytes are saved for the life of the archive. ``--long=31``
#: needs a 2 GiB window to decompress, so every reader passes ZSTD_LONG
#: (``-dc --long=31``); a plain ``zstd -d`` on a long-window frame fails.
ZSTD_LEVEL = "-19"
ZSTD_LONG = "--long=31"
ZSTD_THREADS = "-T2"
#: The level older units were written with; ``recompress`` upgrades them.
LEGACY_ZSTD_LEVEL = "-12"
LEGACY_ZSTD_LONG = "--long=27"
READ_CHUNK = 1 << 20
#: A line longer than this is truncated to ``vlogs.MAX_MSG_BYTES`` and the
#: rest is discarded while streaming, so RSS stays bounded.
MAX_LINE_BYTES = 64 << 20
CONFIG_KEYS = ("dest", "min_idle_hours", "reclaim_days", "reclaim_days_by_tool", "max_minutes", "tools")
#: Directories that are never part of a unit, per tool.
CLAUDE_SKIP_DIRS = ("memory",)
#: Out-of-scope trees, measured in the census but never packed or reclaimed.
OUT_OF_SCOPE = (
    ("muse views", "~/.local/share/muse/sessions/.msp-view-*"),
    ("grok worktrees", "~/.grok/worktrees"),
)
#: Live append-only histories: ingested from a stored byte offset, never packed.
LIVE_HISTORIES = (
    ("claude", "~/.claude/history.jsonl"),
    ("codex", "~/.codex/history.jsonl"),
    ("commandcode", "~/.commandcode/history.jsonl"),
    ("grok", "~/.grok/sessions/*/prompt_history.jsonl"),
)


class ArchiveError(RuntimeError):
    """A step failed in a way that must stop this unit (not the whole pass)."""


# --------------------------------------------------------------- config

def load_config(state: Path | None = None) -> dict:
    """``log_archive.sessions`` from the agent-dash local config, with defaults.

    ``SESSION_ARCHIVE_DEST`` overrides ``dest`` (used by tests and by a
    read-only census that must not create anything under the real dest).
    """
    base = Path(state) if state is not None else Path(_state_dir())
    local: dict = {}
    try:
        with open(base / "config.local.json", encoding="utf-8") as fh:
            local = json.load(fh)
    except (OSError, ValueError):
        local = {}
    section: dict = {}
    if isinstance(local, dict):
        la = local.get("log_archive")
        if isinstance(la, dict) and isinstance(la.get("sessions"), dict):
            section = la["sessions"]
    cfg = {
        "dest": DEFAULT_DEST,
        "min_idle_hours": DEFAULT_MIN_IDLE_HOURS,
        "reclaim_days": DEFAULT_RECLAIM_DAYS,
        "reclaim_days_by_tool": {},
        "max_minutes": DEFAULT_MAX_MINUTES,
        "tools": None,
    }
    for key in CONFIG_KEYS:
        if key in section and section[key] is not None:
            cfg[key] = section[key]
    env = os.environ.get("SESSION_ARCHIVE_DEST")
    if env:
        cfg["dest"] = env
    cfg["dest"] = os.path.expanduser(str(cfg["dest"]))
    if not isinstance(cfg["reclaim_days_by_tool"], dict):
        cfg["reclaim_days_by_tool"] = {}
    return cfg


# --------------------------------------------------------------- paths

def _abs_path(path) -> str:
    return os.path.abspath(os.path.expanduser(str(path)))


def dest_rel(path, dest) -> str | None:
    """``path`` relative to ``dest`` (``/``-separated), or None when outside."""
    p, d = _abs_path(path), _abs_path(dest)
    if p == d or not p.startswith(d + os.sep):
        return None
    return os.path.relpath(p, d).replace(os.sep, "/")


def resolve_stored_path(dest, rel=None, absolute=None) -> str:
    """Absolute location of a stored archive/trash path, resolved at read time.

    A relative path (``archive_rel``, per-sequence ``rel``) resolves against
    the *current* dest, so moving the data and changing the config keeps
    every record working without rewriting the manifest. An older record
    carries only an absolute path: it is used while it exists; once it is
    gone and it sits under an ``archive/`` or ``state/trash/`` marker, the
    tail from that marker is resolved against the current dest. Nothing
    else is guessed.
    """
    dest = _abs_path(dest)
    if rel:
        return os.path.join(dest, *str(rel).split("/"))
    absolute = str(absolute or "")
    if not absolute:
        return ""
    if os.path.exists(absolute):
        return absolute
    real = _abs_path(absolute).replace(os.sep, "/")
    for marker in LEGACY_PATH_MARKERS:
        at = real.find(marker)
        if at < 0:
            continue
        tail = real[at + 1:]
        if tail:
            return os.path.join(dest, *tail.split("/"))
    return absolute


# --------------------------------------------------------------- time

def parse_iso_ms(text) -> int | None:
    """Milliseconds from an ISO-8601 timestamp, or None. Offsets are ignored."""
    if not isinstance(text, str) or len(text) < 19:
        return None
    try:
        base = calendar.timegm(time.strptime(text[:19], "%Y-%m-%dT%H:%M:%S"))
    except ValueError:
        return None
    frac = 0
    if len(text) > 20 and text[19] == ".":
        j = 20
        while j < len(text) and text[j].isdigit():
            j += 1
        frac = int((text[20:j] + "000")[:3])
    return base * 1000 + frac


def epoch_ms(value) -> int | None:
    """Milliseconds from a numeric epoch in seconds, ms, us or ns."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    v = float(value)
    if v <= 0:
        return None
    if v > 1e17:
        return int(v / 1e6)
    if v > 1e14:
        return int(v / 1e3)
    if v > 1e11:
        return int(v)
    return int(v * 1000)


def iso_from_ms(ms: int) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ms // 1000)) + ".%03dZ" % (ms % 1000)


# --------------------------------------------------------------- units

@dataclass
class Member:
    path: str
    rel: str          # relative to the unit's parent dir (the extract target)
    rows: str = "none"  # jsonl | log | cursor-store | none
    size: int = 0
    mtime_ns: int = 0


@dataclass
class Unit:
    tool: str
    key: str          # relative to the tool root
    root: str
    parent: str       # dir the archive extracts into
    session: str
    project: str = ""
    members: list = field(default_factory=list)
    dirs: list = field(default_factory=list)
    is_dir: bool = False
    unit_dir: str = ""
    newest_mtime: float = 0.0
    raw_bytes: int = 0

    @property
    def uid(self) -> str:
        return "%s/%s" % (self.tool, self.key)


def _isdir(path: str) -> bool:
    return os.path.isdir(path) and not os.path.islink(path)


def _walk_files(base: str, skip_dirs=()):
    """Regular files under ``base`` (never following symlinks), as (abs, rel)."""
    out = []
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = sorted(
            d for d in dirnames if d not in skip_dirs and not os.path.islink(os.path.join(dirpath, d))
        )
        for name in sorted(filenames):
            path = os.path.join(dirpath, name)
            if os.path.islink(path) or not os.path.isfile(path):
                continue
            out.append((path, os.path.relpath(path, base)))
    return out


def _walk_dirs(base: str, skip_dirs=()):
    out = []
    for dirpath, dirnames, _filenames in os.walk(base):
        dirnames[:] = sorted(
            d for d in dirnames if d not in skip_dirs and not os.path.islink(os.path.join(dirpath, d))
        )
        for name in dirnames:
            out.append(os.path.relpath(os.path.join(dirpath, name), base))
    return out


def _finish(unit: Unit) -> Unit:
    newest = 0.0
    raw = 0
    for member in unit.members:
        try:
            st = os.stat(member.path)
        except OSError:
            continue
        member.size = st.st_size
        member.mtime_ns = st.st_mtime_ns
        raw += st.st_size
        newest = max(newest, st.st_mtime)
    unit.raw_bytes = raw
    unit.newest_mtime = newest
    return unit


def _rel(*parts: str) -> str:
    return "/".join(p.replace(os.sep, "/") for p in parts if p)


# --------------------------------------------------------------- discovery

def discover_claude(root: str) -> list[Unit]:
    units = []
    if not _isdir(root):
        return units
    for proj in sorted(os.listdir(root)):
        pdir = os.path.join(root, proj)
        if not _isdir(pdir):
            continue
        for name in sorted(os.listdir(pdir)):
            if not name.endswith(".jsonl"):
                continue
            path = os.path.join(pdir, name)
            if os.path.islink(path) or not os.path.isfile(path):
                continue
            uuid = name[: -len(".jsonl")]
            members = [Member(path, name, "jsonl")]
            dirs: list[str] = []
            sib = os.path.join(pdir, uuid)
            if _isdir(sib):
                for p, rel in _walk_files(sib, skip_dirs=CLAUDE_SKIP_DIRS):
                    rows = "jsonl" if rel.startswith("subagents" + os.sep) and rel.endswith(".jsonl") else "none"
                    members.append(Member(p, _rel(uuid, rel), rows))
                for d in _walk_dirs(sib, skip_dirs=CLAUDE_SKIP_DIRS):
                    dirs.append(_rel(uuid, d))
            units.append(
                _finish(
                    Unit(
                        "claude",
                        _rel(proj, uuid),
                        root,
                        pdir,
                        uuid,
                        members=members,
                        dirs=dirs,
                        is_dir=_isdir(sib),
                        unit_dir=sib,
                    )
                )
            )
    return units


_CODEX_RE = re.compile(
    r"^rollout-.*-([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl(?:\.zst)?$"
)


def discover_codex(root: str) -> list[Unit]:
    """Exactly the specified layout, no recursion under ``archived_sessions``.

    ``sessions/YYYY/MM/DD/rollout-*.jsonl``, the same with ``.zst``, and
    ``archived_sessions/rollout-*.jsonl.zst``. Anything else under the root
    (nested or uncompressed archived files, sqlite stores) is not a unit.
    """
    import glob

    units = []
    if not _isdir(root):
        return units
    patterns = []
    sessions = os.path.join(root, "sessions")
    if _isdir(sessions):
        day = os.path.join(sessions, "[0-9][0-9][0-9][0-9]", "[0-9][0-9]", "[0-9][0-9]")
        patterns.append(("sessions", os.path.join(day, "rollout-*.jsonl")))
        patterns.append(("sessions", os.path.join(day, "rollout-*.jsonl.zst")))
    archived = os.path.join(root, "archived_sessions")
    if _isdir(archived):
        patterns.append(("archived_sessions", os.path.join(archived, "rollout-*.jsonl.zst")))
    for sub, pattern in patterns:
        for path in sorted(glob.glob(pattern)):
            if os.path.islink(path) or not os.path.isfile(path):
                continue
            name = os.path.basename(path)
            match = _CODEX_RE.match(name)
            session = match.group(1) if match else name
            units.append(
                _finish(
                    Unit(
                        "codex",
                        _rel(os.path.relpath(path, root)),
                        root,
                        os.path.dirname(path),
                        session,
                        members=[Member(path, name, "jsonl")],
                    )
                )
            )
    return units


def discover_grok(root: str) -> list[Unit]:
    units = []
    if not _isdir(root):
        return units
    for enc in sorted(os.listdir(root)):
        edir = os.path.join(root, enc)
        if not _isdir(edir):
            continue
        for sid in sorted(os.listdir(edir)):
            sdir = os.path.join(edir, sid)
            if not _isdir(sdir):
                continue
            members = []
            for path, rel in _walk_files(sdir):
                rows = "jsonl" if rel.endswith(".jsonl") else ("log" if rel.endswith(".log") else "none")
                members.append(Member(path, _rel(sid, rel), rows))
            if not members:
                continue
            dirs = [_rel(sid, d) for d in _walk_dirs(sdir)]
            units.append(
                _finish(
                    Unit(
                        "grok",
                        _rel(enc, sid),
                        root,
                        edir,
                        sid,
                        members=members,
                        dirs=dirs,
                        is_dir=True,
                        unit_dir=sdir,
                    )
                )
            )
    return units


def discover_cursor(root: str) -> list[Unit]:
    units = []
    if not _isdir(root):
        return units
    chats = os.path.join(root, "chats")
    if _isdir(chats):
        for ws in sorted(os.listdir(chats)):
            wdir = os.path.join(chats, ws)
            if not _isdir(wdir):
                continue
            for cid in sorted(os.listdir(wdir)):
                cdir = os.path.join(wdir, cid)
                if not _isdir(cdir):
                    continue
                members = []
                for path, rel in _walk_files(cdir):
                    rows = "cursor-store" if rel == "store.db" else "none"
                    members.append(Member(path, _rel(cid, rel), rows))
                if not members:
                    continue
                dirs = [_rel(cid, d) for d in _walk_dirs(cdir)]
                units.append(
                    _finish(
                        Unit(
                            "cursor",
                            _rel("chats", ws, cid),
                            root,
                            wdir,
                            cid,
                            members=members,
                            dirs=dirs,
                            is_dir=True,
                            unit_dir=cdir,
                        )
                    )
                )
    projects = os.path.join(root, "projects")
    if _isdir(projects):
        for proj in sorted(os.listdir(projects)):
            pdir = os.path.join(projects, proj)
            if not _isdir(pdir):
                continue
            members = []
            for path, rel in _walk_files(pdir):
                rows = "jsonl" if rel.endswith(".jsonl") else ("log" if rel.endswith(".log") else "none")
                members.append(Member(path, _rel(proj, rel), rows))
            if not members:
                continue
            dirs = [_rel(proj, d) for d in _walk_dirs(pdir)]
            units.append(
                _finish(
                    Unit(
                        "cursor",
                        _rel("projects", proj),
                        root,
                        projects,
                        proj,
                        members=members,
                        dirs=dirs,
                        is_dir=True,
                        unit_dir=pdir,
                    )
                )
            )
    return units


def discover_commandcode(root: str) -> list[Unit]:
    units = []
    if not _isdir(root):
        return units
    for proj in sorted(os.listdir(root)):
        pdir = os.path.join(root, proj)
        if not _isdir(pdir):
            continue
        groups: dict[str, list] = {}
        for path, rel in _walk_files(pdir):
            if os.sep in rel:
                continue
            stem = rel.split(".")[0]
            groups.setdefault(stem, []).append((path, rel))
        for stem, files in sorted(groups.items()):
            members = []
            for path, rel in files:
                rows = "jsonl" if rel.endswith(".jsonl") else "none"
                members.append(Member(path, rel, rows))
            units.append(_finish(Unit("commandcode", _rel(proj, stem), root, pdir, stem, members=members)))
    return units


def discover_pi(root: str) -> list[Unit]:
    units = []
    if not _isdir(root):
        return units
    for proj in sorted(os.listdir(root)):
        pdir = os.path.join(root, proj)
        if not _isdir(pdir):
            continue
        for name in sorted(os.listdir(pdir)):
            if not name.endswith(".jsonl"):
                continue
            path = os.path.join(pdir, name)
            if os.path.islink(path) or not os.path.isfile(path):
                continue
            stem = name[: -len(".jsonl")]
            session = stem.rsplit("_", 1)[-1] if "_" in stem else stem
            units.append(
                _finish(Unit("pi", _rel(proj, name), root, pdir, session, members=[Member(path, name, "jsonl")]))
            )
    return units


def discover_muse(root: str) -> list[Unit]:
    units = []
    if not _isdir(root):
        return units
    for year in sorted(os.listdir(root)):
        ydir = os.path.join(root, year)
        if not _isdir(ydir) or not year.isdigit():
            continue
        for month in sorted(os.listdir(ydir)):
            mdir = os.path.join(ydir, month)
            if not _isdir(mdir) or not month.isdigit():
                continue
            for day in sorted(os.listdir(mdir)):
                ddir = os.path.join(mdir, day)
                if not _isdir(ddir) or not day.isdigit():
                    continue
                for sid in sorted(os.listdir(ddir)):
                    sdir = os.path.join(ddir, sid)
                    if not _isdir(sdir):
                        continue
                    members = []
                    for path, rel in _walk_files(sdir):
                        rows = "jsonl" if rel == "session.jsonl" else "none"
                        members.append(Member(path, _rel(sid, rel), rows))
                    if not members:
                        continue
                    dirs = [_rel(sid, d) for d in _walk_dirs(sdir)]
                    units.append(
                        _finish(
                            Unit(
                                "muse",
                                _rel(year, month, day, sid),
                                root,
                                ddir,
                                sid,
                                members=members,
                                dirs=dirs,
                                is_dir=True,
                                unit_dir=sdir,
                            )
                        )
                    )
    return units


#: name -> (root, discovery function). Data, not branches.
TOOLS = {
    "claude": ("~/.claude/projects", discover_claude),
    "codex": ("~/.codex", discover_codex),
    "grok": ("~/.grok/sessions", discover_grok),
    "cursor": ("~/.cursor", discover_cursor),
    "commandcode": ("~/.commandcode/projects", discover_commandcode),
    "pi": ("~/.pi/agent/sessions", discover_pi),
    "muse": ("~/.local/share/muse/sessions", discover_muse),
}


def discover(tool_names) -> tuple[list[Unit], dict]:
    units: list[Unit] = []
    meta = {"absent": [], "out_of_scope": {}}
    for name in tool_names:
        root_t, fn = TOOLS[name]
        root = os.path.expanduser(root_t)
        if not os.path.isdir(root):
            meta["absent"].append(name)
            continue
        units.extend(fn(root))
    units.sort(key=lambda u: (u.tool, u.key))
    return units, meta


def fingerprint(unit: Unit) -> list[tuple]:
    return sorted((m.rel, m.size, m.mtime_ns) for m in unit.members)


def _fp_members(fp) -> list[dict]:
    return [{"rel": rel, "size": size, "mtime_ns": mtime_ns} for rel, size, mtime_ns in fp]


def _fp_equal(prior_members, fp) -> bool:
    if not prior_members:
        return False
    try:
        have = sorted((m["rel"], m["size"], m["mtime_ns"]) for m in prior_members)
    except (KeyError, TypeError):
        return False
    return have == sorted(fp)


# --------------------------------------------------------------- zstd / tar

def _zstd_bin() -> str:
    found = shutil.which("zstd")
    if not found:
        raise ArchiveError("zstd not found on PATH")
    return found


def open_paths(paths) -> set[str]:
    """Which of ``paths`` some process holds open, from one ``lsof -Fn`` call.

    The native roots hold hundreds of thousands of member files, so a
    path-scoped ``lsof`` per chunk is far too slow. One system-wide listing
    (a few seconds) is intersected with the wanted set instead. Fails
    closed: a missing or failing ``lsof`` is an error.
    """
    wanted = {os.path.realpath(p) for p in paths}
    if not wanted:
        return set()
    try:
        proc = subprocess.run(["lsof", "-Fn"], capture_output=True, text=True, timeout=300)
    except FileNotFoundError as exc:
        raise ArchiveError("lsof not found; cannot prove no open handle") from exc
    except subprocess.TimeoutExpired as exc:
        raise ArchiveError("lsof timed out") from exc
    if proc.returncode not in (0, 1):
        raise ArchiveError("lsof failed (exit %d)" % proc.returncode)
    found = set()
    for line in proc.stdout.splitlines():
        if line.startswith("n") and line[1:] in wanted:
            found.add(line[1:])
    return found


class _HashReader:
    """File wrapper that hashes and counts newlines as tarfile reads it."""

    def __init__(self, fh) -> None:
        self.fh = fh
        self.h = hashlib.sha256()
        self.n = 0
        self.nl = 0
        self.last = b""

    def read(self, size: int = -1) -> bytes:
        data = self.fh.read(size)
        if data:
            self.h.update(data)
            self.n += len(data)
            self.nl += data.count(b"\n")
            self.last = data[-1:]
        return data


def pack(unit: Unit, out_path: str) -> list[dict]:
    """Stream a PAX tar of the unit into ``zstd -12 --long=27 -T2``.

    Returns one record per member with ``rel``, ``size``, ``mtime_ns``,
    ``sha256``, ``lines`` (None for a cursor store, counted later) and
    ``rows``. Never holds a whole member in memory.
    """
    zstd = _zstd_bin()
    proc = subprocess.Popen(
        [zstd, ZSTD_LEVEL, ZSTD_LONG, ZSTD_THREADS, "-q", "-f", "-o", out_path],
        stdin=subprocess.PIPE,
    )
    records: list[dict] = []
    try:
        with tarfile.open(fileobj=proc.stdin, mode="w|", format=tarfile.PAX_FORMAT) as tar:
            for rel in unit.dirs:
                info = tarfile.TarInfo(rel.rstrip("/") + "/")
                info.type = tarfile.DIRTYPE
                info.mode = 0o700
                info.mtime = int(unit.newest_mtime)
                tar.addfile(info)
            for member in unit.members:
                st = os.stat(member.path)
                info = tarfile.TarInfo(member.rel)
                info.size = st.st_size
                info.mode = st.st_mode & 0o777
                info.mtime = int(st.st_mtime)
                info.uid = st.st_uid
                info.gid = st.st_gid
                with open(member.path, "rb") as fh:
                    reader = _HashReader(fh)
                    tar.addfile(info, reader)
                if member.rows in ("jsonl", "log"):
                    if member.path.endswith(".zst"):
                        # The tar holds compressed bytes; ingest reads the
                        # decompressed stream, so count that same stream.
                        lines = _count_lines(member.path)
                    else:
                        lines = reader.nl + (1 if reader.n and reader.last != b"\n" else 0)
                elif member.rows == "none":
                    lines = 0
                else:
                    lines = None
                records.append(
                    {
                        "rel": member.rel,
                        "size": reader.n,
                        "mtime_ns": st.st_mtime_ns,
                        "sha256": reader.h.hexdigest(),
                        "lines": lines,
                        "rows": member.rows,
                    }
                )
    finally:
        try:
            proc.stdin.close()
        except OSError:
            pass
        rc = proc.wait()
    if rc != 0:
        raise ArchiveError("zstd exited %d" % rc)
    return records


def verify_archive(path: str, records: list[dict]) -> None:
    """Stream the copy back and compare every member's sha256 and size."""
    expected = {r["rel"]: r for r in records}
    seen: dict[str, tuple] = {}
    proc = subprocess.Popen([_zstd_bin(), "-dc", ZSTD_LONG, path], stdout=subprocess.PIPE)
    try:
        with tarfile.open(fileobj=proc.stdout, mode="r|") as tar:
            for info in tar:
                if not info.isfile():
                    continue
                digest = hashlib.sha256()
                size = 0
                src = tar.extractfile(info)
                while True:
                    chunk = src.read(READ_CHUNK)
                    if not chunk:
                        break
                    digest.update(chunk)
                    size += len(chunk)
                seen[info.name] = (size, digest.hexdigest())
        while proc.stdout.read(READ_CHUNK):
            pass
    finally:
        proc.stdout.close()
        rc = proc.wait()
    if rc != 0:
        raise ArchiveError("zstd -dc exited %d" % rc)
    if set(seen) != set(expected):
        missing = sorted(set(expected) - set(seen))[:3]
        extra = sorted(set(seen) - set(expected))[:3]
        raise ArchiveError("archive members differ (missing %s, extra %s)" % (missing, extra))
    for rel, (size, sha) in seen.items():
        rec = expected[rel]
        if size != rec["size"] or sha != rec["sha256"]:
            raise ArchiveError("archive member %s does not match (size %d/%d)" % (rel, size, rec["size"]))


def _sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(READ_CHUNK)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


# --------------------------------------------------------------- recompress

#: A dry run measures this many units by default (the largest ones, so the
#: sample is the units that matter); ``--apply`` defaults to every unit.
RECOMPRESS_SAMPLE = 20
#: Wall-clock budget for one ``recompress`` run. A unit is never interrupted
#: mid-write, so the budget is checked between units and a run can overrun by
#: one unit; ``--max-unit-mib`` bounds that overshoot.
RECOMPRESS_MINUTES = 20.0
#: Units larger than this (compressed) are reported and left for a run that
#: raises the cap, so one huge rollout cannot eat a whole budget.
RECOMPRESS_MAX_UNIT_MIB = 256.0


def _decompressed_sha(path: str) -> tuple[str, int]:
    """``(sha256, bytes)`` of the decompressed stream, streamed.

    This is the identity check: two frames with the same decompressed
    sha256 and length hold the same tar bytes, whatever the level.
    """
    proc = subprocess.Popen([_zstd_bin(), "-dc", ZSTD_LONG, path], stdout=subprocess.PIPE)
    digest = hashlib.sha256()
    total = 0
    try:
        while True:
            chunk = proc.stdout.read(READ_CHUNK)
            if not chunk:
                break
            digest.update(chunk)
            total += len(chunk)
    finally:
        proc.stdout.close()
        rc = proc.wait()
    if rc != 0:
        raise ArchiveError("zstd -dc exited %d on %s" % (rc, path))
    return digest.hexdigest(), total


def _compress_file(src: str, dst: str) -> None:
    """Compress ``src`` to ``dst`` at ZSTD_LEVEL/ZSTD_LONG (never in place)."""
    proc = subprocess.run(
        [_zstd_bin(), ZSTD_LEVEL, ZSTD_LONG, ZSTD_THREADS, "-q", "-f", "-o", dst, src],
        capture_output=True,
    )
    if proc.returncode != 0:
        raise ArchiveError(
            "zstd %s exited %d: %s" % (ZSTD_LEVEL, proc.returncode, proc.stderr.decode("utf-8", "replace")[:200])
        )


def _recompress_stream(src: str, dst: str) -> None:
    """Decompress ``src`` and recompress the stream into ``dst`` at ZSTD_LEVEL.

    A pipe, not a temp plain file: the archive is 11 GiB and a second
    uncompressed copy would not fit beside it.
    """
    dec = subprocess.Popen([_zstd_bin(), "-dc", ZSTD_LONG, src], stdout=subprocess.PIPE)
    enc = subprocess.Popen(
        [_zstd_bin(), ZSTD_LEVEL, ZSTD_LONG, ZSTD_THREADS, "-q", "-f", "-o", dst],
        stdin=dec.stdout,
    )
    dec.stdout.close()
    rc_enc = enc.wait()
    rc_dec = dec.wait()
    if rc_dec != 0:
        raise ArchiveError("zstd -dc exited %d on %s" % (rc_dec, src))
    if rc_enc != 0:
        raise ArchiveError("zstd %s exited %d on %s" % (ZSTD_LEVEL, rc_enc, dst))


def recompress_unit(path, *, apply: bool = False) -> dict:
    """Recompress one archive file to ZSTD_LEVEL, verified, then replace it.

    The new frame is written beside the old one, decompressed back and
    compared to the old frame's decompressed sha256 and length. Only an
    identical stream replaces the old file (``os.replace``, atomic on the
    same filesystem). A dry run does the same work and deletes the temp
    file, so the reported saving is measured, not estimated.
    """
    path = str(path)
    before = os.path.getsize(path)
    old_sha, old_len = _decompressed_sha(path)
    tmp = path + ".recompress.tmp"
    try:
        _recompress_stream(path, tmp)
        after = os.path.getsize(tmp)
        try:
            new_sha, new_len = _decompressed_sha(tmp)
        except ArchiveError as exc:
            return {"path": path, "before": before, "after": after, "ok": False, "reason": str(exc)}
        if new_sha != old_sha or new_len != old_len:
            return {
                "path": path, "before": before, "after": after, "ok": False,
                "reason": "decompressed content differs (sha %s/%s, bytes %d/%d)"
                % (old_sha[:12], new_sha[:12], old_len, new_len),
            }
        if apply:
            os.replace(tmp, path)
            _fsync_dir(os.path.dirname(path))
        return {"path": path, "before": before, "after": after, "ok": True, "reason": ""}
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _fsync_dir(path: str) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _archive_files(state_dir, tools=None) -> list[Path]:
    """Every ``<dest>/archive/<tool>/**/*.tar.zst``, largest first.

    ``state_dir`` is ``<dest>/state``; the archive tree is its sibling, and a
    unit key can carry a subdirectory (``proj/a.jsonl``), so the walk is
    recursive.
    """
    base = Path(state_dir).parent / "archive"
    out: list[Path] = []
    if not base.is_dir():
        return out
    wanted = set(tools or ())
    for tool_dir in sorted(base.iterdir()):
        if not tool_dir.is_dir() or (wanted and tool_dir.name not in wanted):
            continue
        for path in tool_dir.rglob("*.tar.zst"):
            if path.is_file() and not path.is_symlink():
                out.append(path)
    out.sort(key=lambda p: (-p.stat().st_size, str(p)))
    return out


def recompress(state_dir, *, apply: bool = False, limit: int | None = None,
               tools=None, out=None, now: float | None = None,
               max_minutes: float | None = None,
               max_unit_mib: float | None = None) -> int:
    """Upgrade archive units to ZSTD_LEVEL, one unit at a time.

    Dry run unless ``apply``. ``limit`` defaults to :data:`RECOMPRESS_SAMPLE`
    for a dry run and to every unit for ``--apply``. A unit already at the
    current level (the manifest records ``zstd_level``/``zstd_long``) is
    skipped, so a second run is a no-op. ``max_minutes`` stops between units
    (default :data:`RECOMPRESS_MINUTES`; 0 means no budget) and
    ``max_unit_mib`` leaves a unit bigger than that for a later run (default
    :data:`RECOMPRESS_MAX_UNIT_MIB`; 0 means no cap). Both exist because
    ``-19 --long=31`` costs 20 to 100 times the CPU of the old level: the
    whole 11 GiB archive is many hours of work, so a run reports what it
    covered and the next run continues where it stopped.

    Returns 0, or 1 when a unit failed its identity check (the old file is
    left untouched).
    """
    out = out or sys.stdout
    now = time.time() if now is None else float(now)
    max_minutes = RECOMPRESS_MINUTES if max_minutes is None else float(max_minutes)
    max_unit_mib = RECOMPRESS_MAX_UNIT_MIB if max_unit_mib is None else float(max_unit_mib)
    deadline = (time.time() + max_minutes * 60.0) if max_minutes > 0 else None
    unit_cap = int(max_unit_mib * 1024 * 1024) if max_unit_mib > 0 else 0
    state_dir = Path(_abs_path(state_dir))
    manifest = Manifest(state_dir)
    by_archive = {}
    for rec in manifest.latest.values():
        if rec.get("archive"):
            by_archive[os.path.realpath(rec["archive"])] = rec
    files = _archive_files(state_dir, tools)
    if limit is None:
        limit = 0 if apply else RECOMPRESS_SAMPLE
    planned = files[: int(limit)] if limit else files
    print(
        "recompress %s: %d unit(s) at %s %s%s (budget %s min, unit cap %s MiB)"
        % (state_dir, len(planned), ZSTD_LEVEL, ZSTD_LONG, "" if apply else " (dry run)",
           ("%.0f" % max_minutes) if max_minutes > 0 else "none",
           ("%.0f" % max_unit_mib) if max_unit_mib > 0 else "none"),
        file=out, flush=True,
    )
    before_total = after_total = 0
    done = skipped = failed = too_big = not_reached = 0
    for index, path in enumerate(planned):
        rec = by_archive.get(os.path.realpath(str(path)))
        if rec and rec.get("zstd_level") == ZSTD_LEVEL and rec.get("zstd_long") == ZSTD_LONG:
            skipped += 1
            continue
        try:
            size = path.stat().st_size
        except OSError:
            size = 0
        if unit_cap and size > unit_cap:
            too_big += 1
            print("  skip %s: %.0f MiB is over the %.0f MiB unit cap" % (path.name, size / 1048576.0, max_unit_mib),
                  file=out, flush=True)
            continue
        if deadline is not None and time.time() > deadline:
            not_reached = len(planned) - index
            print("  stop: out of budget (%s min); %d unit(s) left for the next run"
                  % ("%.0f" % max_minutes, not_reached), file=out, flush=True)
            break
        started = time.time()
        try:
            res = recompress_unit(path, apply=apply)
        except (ArchiveError, OSError) as exc:
            failed += 1
            print("  FAIL %s: %s" % (path.name, exc), file=out, flush=True)
            continue
        if not res["ok"]:
            failed += 1
            print("  FAIL %s: %s" % (path.name, res["reason"]), file=out, flush=True)
            continue
        done += 1
        before_total += res["before"]
        after_total += res["after"]
        print(
            "  %s %s  %d -> %d  (%+.1f%%)  in %.1fs"
            % ("done" if apply else "would", path.name, res["before"], res["after"],
               100.0 * (res["after"] - res["before"]) / res["before"] if res["before"] else 0.0,
               time.time() - started),
            file=out, flush=True,
        )
        if apply and rec:
            manifest.write(
                dict(
                    rec,
                    archive_bytes=res["after"],
                    zstd_level=ZSTD_LEVEL,
                    zstd_long=ZSTD_LONG,
                    recompressed_ts=round(now, 3),
                )
            )
    saved = before_total - after_total
    pct = (100.0 * saved / before_total) if before_total else 0.0
    print(
        "%s %d unit(s): %d -> %d bytes, saved %d (%.1f%%); %d already current, %d failed,"
        " %d over the unit cap, %d not reached"
        % ("recompressed" if apply else "would recompress", done, before_total, after_total, saved, pct,
           skipped, failed, too_big, not_reached),
        file=out, flush=True,
    )
    if done and before_total and planned:
        whole = sum(p.stat().st_size for p in files if p.is_file())
        print(
            "  measured %.1f%% of the archive's %d bytes; a whole-archive pass at this rate saves about %d bytes"
            % (100.0 * (before_total) / whole if whole else 0.0, whole,
               int(round(whole * (pct / 100.0)))),
            file=out, flush=True,
        )
    if not apply and done:
        print("dry run: nothing replaced; re-run with --apply", file=out, flush=True)
    return 1 if failed else 0


# --------------------------------------------------------------- rows

def _iter_lines(path: str):
    """Lines of a text or ``.zst`` member, streamed, without the newline."""
    if path.endswith(".zst"):
        proc = subprocess.Popen([_zstd_bin(), "-dc", ZSTD_LONG, path], stdout=subprocess.PIPE)
        try:
            yield from _split_lines(proc.stdout)
        finally:
            proc.stdout.close()
            proc.wait()
    else:
        with open(path, "rb") as fh:
            yield from _split_lines(fh)


def _iter_lines_offsets(fh):
    """Yield ``(line, end_offset, complete)`` with a bounded buffer.

    A line longer than ``MAX_LINE_BYTES`` without a newline is emitted once
    as ``MAX_MSG_BYTES + 1`` bytes (so ``make_row`` truncates it and sets
    ``truncated=1``); the rest of that line is discarded while streaming.
    ``end_offset`` is the byte position just past the line's newline (or
    past the last byte at EOF), so a live-history offset never lands in the
    middle of a discarded line. ``complete`` is False only for a trailing
    partial line at EOF, which a live history leaves for the next run.
    """
    buf = bytearray()
    pos = 0
    long_head = None
    while True:
        chunk = fh.read(READ_CHUNK)
        if not chunk:
            break
        if long_head is not None:
            nl = chunk.find(b"\n")
            if nl < 0:
                pos += len(chunk)
                continue
            pos += nl + 1
            yield long_head, pos, True
            long_head = None
            chunk = chunk[nl + 1:]
            if not chunk:
                continue
        buf += chunk
        start = 0
        while True:
            nl = buf.find(b"\n", start)
            if nl < 0:
                break
            yield bytes(buf[start:nl]), pos + (nl + 1 - start), True
            pos += nl + 1 - start
            start = nl + 1
        del buf[:start]
        if len(buf) > MAX_LINE_BYTES:
            long_head = bytes(buf[: vlogs.MAX_MSG_BYTES + 1])
            pos += len(buf)
            buf.clear()
    if long_head is not None:
        yield long_head, pos, False
    elif buf:
        pos += len(buf)
        yield bytes(buf), pos, False


def _split_lines(fh):
    for line, _end, _complete in _iter_lines_offsets(fh):
        yield line


def _count_lines(path: str) -> int:
    """Line count of the stream ingest reads (decompressed for ``.zst``)."""
    return sum(1 for _ in _iter_lines(path))


def _json(line: bytes):
    try:
        obj = json.loads(line)
    except (ValueError, UnicodeDecodeError):
        return None
    return obj if isinstance(obj, dict) else None


def _line_ms(obj: dict, fallback: int) -> int:
    for key in ("timestamp", "ts", "time", "created_at", "recorded_at", "date"):
        if key not in obj:
            continue
        value = obj[key]
        if isinstance(value, str):
            ms = parse_iso_ms(value)
        else:
            ms = epoch_ms(value)
        if ms is not None:
            return ms
    return fallback


def _muse_record(obj: dict) -> dict:
    if "record_type" in obj:
        return obj
    children = obj.get("children")
    if isinstance(children, list) and children and isinstance(children[0], dict):
        inner = children[0].get("record_json")
        if isinstance(inner, str):
            parsed = _json(inner.encode("utf-8", "replace"))
            if parsed:
                return parsed
    return obj


def extract(tool: str, line: bytes, member: Member, fallback_ms: int) -> dict:
    """Row fields for one line: type, subtype, project, model, ms."""
    out = {"type": "raw", "subtype": "", "project": "", "model": "", "ms": fallback_ms}
    if member.rows == "log":
        out["type"] = "log"
        return out
    obj = _json(line)
    if obj is None:
        return out
    out["ms"] = _line_ms(obj, fallback_ms)
    if tool == "claude":
        out["type"] = str(obj.get("type") or "raw")
        message = obj.get("message")
        if isinstance(message, dict):
            out["model"] = str(message.get("model") or "")
        out["project"] = str(obj.get("cwd") or "")
    elif tool == "codex":
        out["type"] = str(obj.get("type") or "raw")
        payload = obj.get("payload")
        if isinstance(payload, dict):
            out["subtype"] = str(payload.get("type") or "")
    elif tool == "grok":
        out["type"] = str(obj.get("type") or obj.get("method") or "raw")
    elif tool == "cursor":
        out["type"] = str(obj.get("role") or obj.get("type") or "raw")
    elif tool == "commandcode":
        out["type"] = str(obj.get("type") or "raw")
        out["model"] = str(obj.get("model") or "")
    elif tool == "pi":
        out["type"] = str(obj.get("type") or "raw")
        out["model"] = str(obj.get("modelId") or "")
    elif tool == "muse":
        rec = _muse_record(obj)
        out["type"] = str(rec.get("record_type") or "raw")
        out["subtype"] = str(rec.get("payload_type") or "")
        out["ms"] = _line_ms(rec, fallback_ms)
    return out


def _hex_text(value) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        return bytes.fromhex(value).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None


def _cursor_type(obj) -> str:
    if isinstance(obj, dict):
        return str(obj.get("role") or obj.get("type") or "raw")
    return "raw"


def _cursor_rows(member: Member, fallback_ms: int):
    """Rows from a Cursor ``store.db``: hex-JSON meta values and JSON blobs.

    The db (plus ``-wal``/``-shm``) is copied to a temp dir first, so a live
    Cursor process is never touched. The copy is opened read-write: every
    Cursor store is WAL mode, and SQLite 3.54 (the system python the launchd
    job runs) refuses a read-only open of a WAL db that has no ``-shm``
    (``unable to open database file``). Read-write lets SQLite create the
    ``-shm`` and replay a copied ``-wal`` into the copy. ``immutable=1`` is
    not an option: it ignores the WAL and would drop recent pages.
    """
    tmp = _private_mkdtemp("cursor-store-")
    try:
        for suffix in ("", "-wal", "-shm"):
            src = member.path + suffix
            if os.path.exists(src):
                shutil.copy2(src, os.path.join(tmp, "store.db" + suffix))
        con = sqlite3.connect(os.path.join(tmp, "store.db"))
        try:
            for (value,) in con.execute("select value from meta"):
                text = _hex_text(value)
                if text is None:
                    continue
                obj = _json(text.encode("utf-8", "replace"))
                yield text, _cursor_type(obj), _line_ms(obj, fallback_ms) if obj else fallback_ms
            for (data,) in con.execute("select data from blobs"):
                if not isinstance(data, (bytes, bytearray)):
                    continue
                try:
                    text = bytes(data).decode("utf-8")
                except UnicodeDecodeError:
                    continue
                obj = _json(text.encode("utf-8", "replace"))
                if obj is None:
                    continue
                yield text, _cursor_type(obj), _line_ms(obj, fallback_ms)
        finally:
            con.close()
    finally:
        _discard_tree(tmp)


class _RowsKind:
    """The one attribute ``extract`` reads from a member: its row kind."""

    __slots__ = ("rows",)

    def __init__(self, rows: str) -> None:
        self.rows = rows


def iter_stream_rows(tool: str, rows: str, fh, fallback_ms: int, skip: int = 0):
    """Yield ``(text, type, ms, project, model, subtype, line)`` from a byte stream.

    The shared row reader for a live member file and an archived tar member,
    so a rebuild from the archive produces exactly the rows the original
    ingest produced. ``rows`` is the member's row kind (``jsonl`` or ``log``).
    """
    if rows not in ("jsonl", "log"):
        return
    stub = _RowsKind(rows)
    for line_no, line in enumerate(_split_lines(fh), 1):
        if line_no <= skip:
            continue
        info = extract(tool, line, stub, fallback_ms)
        yield (
            line.decode("utf-8", "replace"),
            info["type"],
            info["ms"],
            info["project"],
            info["model"],
            info["subtype"],
            line_no,
        )


def iter_member_rows(member: Member, unit: Unit, skip: int = 0):
    """Yield ``(text, type, ms, project, model, subtype, line)`` per row.

    ``line`` is the 1-based line number within the member (for a cursor
    store, the 1-based row index). It is the dedupe key for at-least-once
    ingest: ``count_uniq(member, line)`` is the verification count.
    """
    fallback = int(unit.newest_mtime * 1000)
    if member.rows == "cursor-store":
        for line_no, (text, type_, ms) in enumerate(_cursor_rows(member, fallback), 1):
            if line_no <= skip:
                continue
            yield text, type_, ms, "", "", "", line_no
        return
    if member.rows not in ("jsonl", "log"):
        return
    if member.path.endswith(".zst"):
        proc = subprocess.Popen([_zstd_bin(), "-dc", ZSTD_LONG, member.path], stdout=subprocess.PIPE)
        try:
            yield from iter_stream_rows(unit.tool, member.rows, proc.stdout, fallback, skip)
        finally:
            proc.stdout.close()
            proc.wait()
        return
    with open(member.path, "rb") as fh:
        yield from iter_stream_rows(unit.tool, member.rows, fh, fallback, skip)


def count_member_rows(member: Member, unit: Unit) -> int:
    if member.rows == "cursor-store":
        return sum(1 for _ in _cursor_rows(member, int(unit.newest_mtime * 1000)))
    return 0


# --------------------------------------------------------------- live histories

def live_files(tool_names) -> list[tuple[str, str]]:
    """Existing live append-only history files for the selected tools."""
    import glob

    out = []
    for tool, pattern in LIVE_HISTORIES:
        if tool not in tool_names:
            continue
        for path in sorted(glob.glob(os.path.expanduser(pattern))):
            if os.path.isfile(path) and not os.path.islink(path):
                out.append((tool, path))
    return out


def _prefix_sha(path: str, n: int) -> str:
    digest = hashlib.sha256()
    remaining = n
    with open(path, "rb") as fh:
        while remaining > 0:
            chunk = fh.read(min(READ_CHUNK, remaining))
            if not chunk:
                break
            digest.update(chunk)
            remaining -= len(chunk)
    return digest.hexdigest()


def _live_row(tool: str, uid: str, rel: str, line: bytes, rev: str, line_no: int) -> tuple[bytes, int]:
    """One store row for a live-history line, plus the base64 bytes stripped.

    The row carries ``path`` (the unit id) and ``label`` (the session id);
    the old duplicate ``unit``/``session`` fields are gone, so a reader
    filters on ``path``/``label``. Base64 images are replaced by a marker
    before the row is built: the live file on disk keeps the original
    bytes, and the session archive's tar is the lossless copy.
    """
    obj = _json(line)
    type_ = "raw"
    session = ""
    ms = int(time.time() * 1000)
    if obj:
        type_ = str(obj.get("type") or obj.get("role") or "raw")
        session = str(
            obj.get("sessionId") or obj.get("session_id") or obj.get("session") or ""
        )
        ms = _line_ms(obj, ms)
    text, removed, _replaced = logfilter.strip_text(line.decode("utf-8", "replace"))
    extra = {
        "tool": tool,
        "member": rel,
        "rev": rev,
        "line": str(line_no),
    }
    row, _truncated, _redactions = vlogs.make_row(
        time_iso=iso_from_ms(ms),
        msg=text,
        ws="native/" + tool,
        label=session or os.path.basename(rel),
        type_=type_,
        kind="native",
        path=uid,
        extra=extra,
    )
    return row, removed


def ingest_live(tool: str, path: str, manifest: Manifest, client, stats: dict | None = None) -> int:
    """Ingest complete new lines of a live history from its stored offset.

    A shrink or a change in the sha256 of the first ``min(size, 4096)``
    bytes restarts from offset 0 with ``rev+1``. A trailing partial line is
    left for the next run. Every row carries its 1-based ``line`` number in
    the file for that rev, so a resend after a crash is a harmless duplicate
    and verification uses ``count_uniq(member, line)``.
    """
    home = os.path.expanduser("~")
    try:
        rel = os.path.relpath(path, home)
    except ValueError:
        rel = os.path.basename(path)
    rel = rel.replace(os.sep, "/")
    uid = "live/%s/%s" % (tool, rel)
    prior = manifest.latest.get(uid)
    st = os.stat(path)
    size = st.st_size
    prefix_len = int(prior.get("prefix_len", min(size, 4096))) if prior else min(size, 4096)
    prefix = _prefix_sha(path, min(prefix_len, size))
    offset = int(prior.get("offset", 0)) if prior else 0
    rev = str(prior.get("rev", "0")) if prior else "0"
    line_no = int(prior.get("line", 0)) if prior else 0
    if prior and (size < offset or prefix != prior.get("prefix_sha256")):
        offset = 0
        rev = str(int(rev) + 1)
        line_no = 0
    if offset > size:
        offset = 0
        line_no = 0
    new_offset = offset
    sent = 0
    stripped = 0
    if size > offset:
        def gen():
            nonlocal new_offset, line_no, stripped
            with open(path, "rb") as fh:
                fh.seek(offset)
                for line, end, complete in _iter_lines_offsets(fh):
                    if not complete:
                        # A trailing partial line is left for the next run.
                        break
                    new_offset = offset + end
                    line_no += 1
                    row, removed = _live_row(tool, uid, rel, line, rev, line_no)
                    stripped += removed
                    yield row

        sent = client.insert(gen())
        client.flush()
    got = count_uniq_rows(client, uid, rev)
    if got != line_no:
        raise ArchiveError(
            "store has %d distinct (member,line) rows for %s rev %s, expected %d"
            % (got, uid, rev, line_no)
        )
    if stats is not None:
        stats["stripped_bytes"] = stripped
    manifest.write(
        {
            "unit": uid,
            "tool": tool,
            "key": rel,
            "status": "live",
            "offset": new_offset,
            "prefix_sha256": prefix,
            "prefix_len": prefix_len,
            "size": size,
            "rev": rev,
            "line": line_no,
            "lines": line_no,
            "stripped_bytes": stripped,
        }
    )
    return sent


# --------------------------------------------------------------- store

def _quote(value: str) -> str:
    if '"' in value or "\\" in value:
        raise ArchiveError("value has a character LogsQL cannot quote: %r" % value)
    return value


def count_rows(client, unit_uid: str, rev: str | None = None) -> int:
    """Rows stored for one unit, by ``path`` (the unit id).

    ``path`` is the unit id and ``label`` is the session id; the store no
    longer carries the duplicate ``unit``/``session`` fields.
    """
    query = 'path:="%s"' % _quote(unit_uid)
    if rev is not None:
        query += ' rev:="%s"' % _quote(rev)
    query += " | stats count() n"
    rows = client.query(query)
    return int(rows[0]["n"]) if rows else 0


def count_uniq_rows(client, unit_uid: str, rev: str) -> int:
    """Distinct ``(member, line)`` pairs stored for ``(path, rev)``.

    This is the ingest verification count. A resend after a crash stores
    duplicate rows, which are harmless and invisible here; the docs give
    the analytics dedupe pattern ``| uniq by (path, member, rev, line)``.
    """
    query = 'path:="%s" rev:="%s" | stats count_uniq(member, line) n' % (
        _quote(unit_uid),
        _quote(rev),
    )
    rows = client.query(query)
    return int(rows[0]["n"]) if rows else 0


def _prefix_matches(path: str, old: dict) -> bool:
    """True when the current file's first ``old.size`` bytes hash to ``old.sha256``."""
    if old.get("rows") == "cursor-store":
        return False
    size = int(old.get("size") or 0)
    digest = hashlib.sha256()
    seen = 0
    with open(path, "rb") as fh:
        while seen < size:
            chunk = fh.read(min(READ_CHUNK, size - seen))
            if not chunk:
                break
            digest.update(chunk)
            seen += len(chunk)
    return seen == size and digest.hexdigest() == old.get("sha256")


def verify_unit(client, unit_uid: str, rev: str, total: int) -> None:
    """Raise unless the store holds every ``(member, line)`` row of this rev."""
    got = count_uniq_rows(client, unit_uid, rev)
    if got != total:
        raise ArchiveError(
            "store has %d distinct (member,line) rows for %s rev %s, expected %d"
            % (got, unit_uid, rev, total)
        )


def ingest_unit(
    unit: Unit, records: list[dict], prior: dict | None, client, stats: dict | None = None
) -> tuple[str, int, int]:
    """Send the unit's rows, flush, verify the store, return ``(rev, total, sent)``.

    At-least-once: a rerun resends from the last line the manifest confirmed
    (or from line 1 of the current rev) and verifies with
    ``count_uniq(member, line)``, so a crash after a POST but before the
    manifest write is harmless. A member whose old bytes are not a prefix of
    the new file is a rewrite: the unit ``rev`` is bumped and every member is
    resent at the new rev. Verification and append planning use only the
    current rev, so rows kept from an older rev never block growth.

    Base64 images are replaced by a marker before the row is built (the tar
    keeps the original bytes), and the row carries ``path``/``label`` only:
    the duplicate ``unit``/``session`` fields are gone. ``stats``, when given,
    receives ``stripped_bytes`` and ``stripped_rows`` for the manifest.

    ``insert_unit`` and ``verify_unit`` are the two halves; the pass posts a
    batch of units with one flush and then verifies each of them.
    """
    rev, total, sent = insert_unit(unit, records, prior, client, stats)
    if sent:
        client.flush()
    verify_unit(client, unit.uid, rev, total)
    return rev, total, sent


def insert_unit(
    unit: Unit, records: list[dict], prior: dict | None, client, stats: dict | None = None
) -> tuple[str, int, int]:
    """Post the unit's rows without flushing. Returns ``(rev, total, sent)``.

    The rows are searchable only after a flush, so a caller that posts several
    units and then flushes once must verify them all after that flush (see
    ``verify_unit``). A rerun whose rows are all in the store already sends
    nothing, and then needs no flush. ``stats``, when given, receives
    ``stripped_bytes`` and ``stripped_rows`` for the manifest.
    """
    prior_members = {m["rel"]: m for m in (prior or {}).get("members", [])}
    prior_rev = str((prior or {}).get("rev", "0"))
    total = sum(int(r.get("lines") or 0) for r in records)
    by_rel = {r["rel"]: r for r in records}

    rewrite = False
    for member in unit.members:
        rec = by_rel.get(member.rel)
        old = prior_members.get(member.rel)
        if rec is None or old is None:
            continue
        if old.get("sha256") == rec["sha256"] and old.get("size") == rec["size"]:
            continue
        if not _prefix_matches(member.path, old):
            rewrite = True
            break
    rev = str(int(prior_rev) + 1) if rewrite else prior_rev

    if not rewrite and count_uniq_rows(client, unit.uid, rev) == total:
        # A previous run posted every row and died before the manifest write.
        return rev, total, 0

    plan: list[tuple[Member, int]] = []
    for member in unit.members:
        rec = by_rel.get(member.rel)
        if rec is None:
            continue
        old = prior_members.get(member.rel)
        if rewrite or old is None:
            plan.append((member, 0))
        elif old.get("sha256") == rec["sha256"] and old.get("size") == rec["size"]:
            continue
        elif _prefix_matches(member.path, old):
            plan.append((member, int(old.get("lines") or 0)))
        else:
            plan.append((member, 0))

    sent = 0
    stripped = 0
    stripped_rows = 0
    if plan:
        def gen():
            nonlocal stripped, stripped_rows
            for member, skip in plan:
                for text, type_, ms, project, model, subtype, line_no in iter_member_rows(member, unit, skip):
                    text, removed, replaced = logfilter.strip_text(text)
                    if removed:
                        stripped += removed
                        stripped_rows += 1
                    extra = {
                        "tool": unit.tool,
                        "project": project,
                        "model": model,
                        "subtype": subtype,
                        "member": member.rel,
                        "rev": rev,
                        "line": str(line_no),
                    }
                    line, _truncated, _redactions = vlogs.make_row(
                        time_iso=iso_from_ms(ms),
                        msg=text,
                        ws="native/" + unit.tool,
                        label=unit.session,
                        type_=type_,
                        kind="native",
                        path=unit.uid,
                        extra=extra,
                    )
                    yield line

        sent = client.insert(gen())

    if stats is not None:
        stats["stripped_bytes"] = stripped
        stats["stripped_rows"] = stripped_rows
    return rev, total, sent


# --------------------------------------------------------------- reclaim

def _uid_safe(uid: str) -> str:
    """Reversible directory name for a unit id (``/`` -> ``%2F``)."""
    return uid.replace("%", "%25").replace("/", "%2F")


def _trash_root(dest) -> Path:
    return Path(dest) / "state" / "trash"


def _trash_dir(dest, uid: str) -> Path:
    return _trash_root(dest) / _uid_safe(uid)


def _prune_dirs(parent: str, rels) -> None:
    """Remove now-empty ancestor dirs of ``rels``, bottom-up, never siblings.

    Stops at ``parent`` (the unit's parent dir), so a Claude ``memory/``
    subtree or any other excluded tree is never walked or removed.
    """
    base = os.path.abspath(parent)
    dirs = set()
    for rel in rels:
        d = os.path.dirname(os.path.abspath(os.path.join(base, rel)))
        while d and d != base and d.startswith(base + os.sep):
            dirs.add(d)
            d = os.path.dirname(d)
    for d in sorted(dirs, key=len, reverse=True):
        try:
            os.rmdir(d)
        except OSError:
            pass


def _trash_mismatch(trash: Path, members) -> list[str]:
    """Rels whose file in trash is missing or does not match the manifest."""
    bad = []
    for m in members:
        path = trash / m["rel"]
        try:
            st = os.stat(path)
        except OSError:
            bad.append(m["rel"])
            continue
        if st.st_size != int(m["size"]):
            bad.append(m["rel"])
            continue
        if _sha256_file(str(path)) != m["sha256"]:
            bad.append(m["rel"])
    return bad


def _rmdir_empty(root) -> None:
    """Remove ``root`` and its now-empty subdirs bottom-up; never a file."""
    for dirpath, _dirnames, _filenames in os.walk(str(root), topdown=False):
        try:
            os.rmdir(dirpath)
        except OSError:
            pass


#: Roots ``_discard_tree`` may delete: private temp trees this process made.
_DISCARD_ROOTS: set[str] = set()


def _private_mkdtemp(prefix: str) -> str:
    """``tempfile.mkdtemp`` that records the tree for ``_discard_tree``."""
    path = os.path.realpath(tempfile.mkdtemp(prefix=prefix))
    _DISCARD_ROOTS.add(path)
    return path


def _discard_tree(root) -> None:
    """Remove a private temp tree: unlink its files, then rmdir bottom-up.

    Refuses any root that is not a private tree this process created (a
    ``tempfile.mkdtemp`` dir, the census sample dir, or a restore staging
    dir under ``<dest>/state/restore-tmp``). A pathname swapped for a
    symlink therefore resolves outside the allowed roots and is refused
    instead of being walked and deleted.
    """
    root = os.path.realpath(str(root))
    if not any(root == base or root.startswith(base + os.sep) for base in _DISCARD_ROOTS):
        raise ArchiveError("refusing to discard %s: not a private temp tree" % root)
    for dirpath, dirnames, filenames in os.walk(root, topdown=False):
        for name in filenames:
            try:
                os.unlink(os.path.join(dirpath, name))
            except OSError:
                pass
        for name in dirnames:
            path = os.path.join(dirpath, name)
            if os.path.islink(path):
                try:
                    os.unlink(path)
                except OSError:
                    pass
        try:
            os.rmdir(dirpath)
        except OSError:
            pass


def _trash_files(entry: Path) -> list[Path] | None:
    """Regular files under ``entry``; None if it holds a symlink or other type."""
    files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(str(entry), followlinks=False):
        for name in dirnames + filenames:
            path = Path(dirpath) / name
            try:
                st = os.lstat(path)
            except OSError:
                return None
            if stat.S_ISDIR(st.st_mode):
                continue
            if not stat.S_ISREG(st.st_mode):
                return None
            files.append(path)
    return files


def _rollback(trash: Path, members) -> str:
    """Move trashed files back to their original paths. Returns leftovers.

    A file whose original path now exists is left in trash (never
    overwritten) and named in the returned string; the trash dir is kept so
    the next recovery can retry it.
    """
    problems = []
    left = False
    for m in members:
        src = trash / m["rel"]
        if not src.exists():
            continue
        dst = Path(m["path"])
        if dst.exists():
            problems.append("%s (left in trash: %s)" % (dst, src))
            left = True
            continue
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            os.rename(src, dst)
        except OSError as exc:
            problems.append("%s: %s" % (dst, exc))
            left = True
    if not left:
        _rmdir_empty(trash)
    return "; ".join(problems)


def _archive_ok(rec: dict, dest=None) -> bool:
    archive = rec.get("archive")
    if dest is not None:
        archive = resolve_stored_path(dest, rec.get("archive_rel"), archive)
    if not archive or not os.path.exists(archive):
        return False
    if os.path.getsize(archive) != int(rec.get("archive_bytes") or -1):
        return False
    try:
        verify_archive(archive, rec.get("members") or [])
    except ArchiveError:
        return False
    return True


def _finish_reclaim(rec: dict, dest, manifest: Manifest) -> None:
    """Step 5: delete exactly the recorded trash members, prune, record it.

    Only the files named in ``trash_members`` are unlinked, and the now-empty
    dirs are removed bottom-up with ``os.rmdir``. An unlisted file (or any
    non-empty dir) is therefore never deleted: the trash dir is left in place
    for a person to look at.
    """
    trash = _trash_dir(dest, rec["unit"])
    members = rec.get("trash_members") or []
    for m in members:
        try:
            os.unlink(trash / m["rel"])
        except OSError:
            pass
    _rmdir_empty(trash)
    _prune_dirs(rec.get("parent") or "", [m["rel"] for m in members])
    manifest.write(dict(rec, status="reclaimed", reclaimed_ts=round(time.time(), 3)))


def _delete_guard(unit: Unit, cfg: dict) -> None:
    """Refuse any delete under the archive dest or outside the tool root.

    The guard resolves symlinks, so a unit that points into the archive
    folder (or anywhere outside its tool root) can never be deleted. It
    raises ``ArchiveError``; ``apply_pass`` records that as the unit's
    error and keeps going, so one bad unit never stops the pass.
    """
    dest = os.path.realpath(os.path.expanduser(str(cfg.get("dest") or DEFAULT_DEST)))
    root = os.path.realpath(unit.root)
    targets = [m.path for m in unit.members]
    if unit.is_dir and unit.unit_dir:
        targets.append(unit.unit_dir)
    for path in targets:
        real = os.path.realpath(path)
        if real == dest or real.startswith(dest + os.sep):
            raise ArchiveError("refusing to delete %s: under the archive dest %s" % (path, dest))
        if not (real == root or real.startswith(root + os.sep)):
            raise ArchiveError("refusing to delete %s: not under the tool root %s" % (path, root))


def reclaim_unit(
    unit: Unit,
    rec: dict,
    cfg: dict,
    now: float,
    manifest: Manifest,
    dest,
    client,
) -> str | None:
    """Journaled two-phase reclaim. Returns a reason to keep, or None.

    Preconditions (all, else keep and record why): status ``archived``,
    fingerprint unchanged, idle >= ``reclaim_days``, no open handle, store
    reachable and the unit's ingest verified, the current archive exists at
    the recorded size and verifies against the recorded members, and the
    delete guard passes. Then the manifest records ``reclaiming`` before any
    file moves, each member is renamed into ``state/trash/<uid>/``, every
    trashed file is re-hashed, and only then is the trash deleted. A crash
    at any point is resolved by ``recover_trash`` on the next ``--apply``.
    """
    _delete_guard(unit, cfg)
    days = float(cfg["reclaim_days_by_tool"].get(unit.tool, cfg["reclaim_days"]))
    idle_hours = (now - unit.newest_mtime) / 3600.0
    if idle_hours < days * 24.0:
        return "too young (%.1f h < %g d)" % (idle_hours, days)
    if logarchive.open_paths([m.path for m in unit.members]):
        return "open handle"
    root = os.path.realpath(unit.root)
    for member in unit.members:
        real = os.path.realpath(member.path)
        if not (real == root or real.startswith(root + os.sep)):
            return "path escapes root: %s" % member.path
    recorded = {m["rel"]: m for m in rec.get("members", [])}
    for member in unit.members:
        old = recorded.get(member.rel)
        if old is None:
            return "member not in the manifest: %s" % member.rel
        try:
            st = os.stat(member.path)
        except OSError as exc:
            return "stat failed: %s" % exc
        if st.st_size != old["size"] or st.st_mtime_ns != old["mtime_ns"]:
            return "changed since archive: %s" % member.rel
        if _sha256_file(member.path) != old["sha256"]:
            return "content changed since archive: %s" % member.rel

    # The archive must exist, be the recorded size, and verify.
    archive = resolve_stored_path(dest, rec.get("archive_rel"), rec.get("archive"))
    if not archive or not os.path.exists(archive):
        return "archive missing: %s" % archive
    if os.path.getsize(archive) != int(rec.get("archive_bytes") or -1):
        return "archive size changed: %s" % archive
    try:
        verify_archive(archive, rec.get("members") or [])
    except ArchiveError as exc:
        return "archive does not verify: %s" % exc

    # The store must be reachable and this unit's ingest verified.
    if client is None:
        return "store not checked"
    try:
        got = count_uniq_rows(client, unit.uid, str(rec.get("rev", "0")))
    except Exception as exc:  # store down or query failed
        return "store unreachable: %s" % exc
    if got != int(rec.get("lines") or 0):
        return "ingest not verified (%d/%d rows)" % (got, int(rec.get("lines") or 0))

    # Same volume: rename must not cross a device boundary.
    trash = _trash_dir(dest, unit.uid)
    try:
        trash.parent.mkdir(parents=True, exist_ok=True)
        trash_dev = os.stat(trash.parent).st_dev
    except OSError as exc:
        return "trash dir unavailable: %s" % exc
    for member in unit.members:
        try:
            if os.stat(member.path).st_dev != trash_dev:
                return "different device for %s" % member.rel
        except OSError as exc:
            return "stat failed: %s" % exc

    trash_members = [
        {
            "rel": m.rel,
            "path": m.path,
            "sha256": recorded[m.rel]["sha256"],
            "size": recorded[m.rel]["size"],
        }
        for m in unit.members
    ]
    journal = dict(
        rec,
        status="reclaiming",
        trash=str(trash),
        trash_rel=dest_rel(trash, dest),
        trash_members=trash_members,
        reclaim_started_ts=round(time.time(), 3),
    )
    manifest.write(journal)

    try:
        for m in unit.members:
            dst = trash / m.rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            os.rename(m.path, dst)
    except OSError as exc:
        leftover = _rollback(trash, trash_members)
        manifest.write(
            dict(
                journal,
                status="error" if leftover else "archived",
                reclaim_reason="rename failed: %s%s" % (exc, "; " + leftover if leftover else ""),
            )
        )
        return "rename failed: %s" % exc

    bad = _trash_mismatch(trash, trash_members)
    if bad:
        leftover = _rollback(trash, trash_members)
        manifest.write(
            dict(
                journal,
                status="error" if leftover else "archived",
                error="trash hash mismatch: %s%s" % (", ".join(bad[:5]), "; " + leftover if leftover else ""),
            )
        )
        return "trash hash mismatch: %s" % ", ".join(bad[:5])

    _finish_reclaim(journal, dest, manifest)
    return None


def _trash_uid(manifest: Manifest, entry: Path) -> str | None:
    """The unit whose canonical trash dir name is ``entry``'s name."""
    name = entry.name
    for uid in manifest.latest:
        if _uid_safe(uid) == name:
            return uid
    return None


def _trash_plan(manifest: Manifest, entry: Path) -> tuple[str, str]:
    """What recovery does with ``entry``, and why.

    ``finish`` deletes exactly the recorded members, ``rollback`` moves them
    back to their original paths, ``archive`` records that nothing is left in
    trash, and ``leave`` touches nothing. Recovery acts only on a canonical
    trash dir named by a ``reclaiming``/``error`` record that carries
    ``trash_members``; every other dir is left exactly as it is.
    """
    uid = _trash_uid(manifest, entry)
    if uid is None:
        return "leave", "no manifest record names this trash dir"
    rec = manifest.latest.get(uid) or {}
    if rec.get("status") not in ("reclaiming", "error") or not rec.get("trash_members"):
        return "leave", "manifest record for %s is not a reclaim journal" % uid
    members = rec["trash_members"]
    named = rec.get("trash")
    if named:
        named = resolve_stored_path(manifest.dest, rec.get("trash_rel"), named)
    if named and os.path.abspath(str(named)) != os.path.abspath(str(entry)):
        return "leave", "record names a non-canonical trash dir %s" % named
    files = _trash_files(entry) if entry.is_dir() else []
    if files is None:
        return "leave", "holds a symlink or non-regular entry"
    if not files:
        # Crash after the trash delete (or before any rename).
        if _archive_ok(rec, manifest.dest) and all(not os.path.exists(m["path"]) for m in members):
            return "finish", "trash already deleted"
        return "archive", "nothing in trash"
    rels = {str(p.relative_to(entry)) for p in files}
    listed = {m["rel"] for m in members}
    unlisted = sorted(rels - listed)
    if unlisted:
        return "leave", "holds file(s) not in the manifest record: %s" % ", ".join(unlisted[:5])
    bad = _trash_mismatch(entry, members)
    if rels == listed and not bad and _archive_ok(rec, manifest.dest):
        return "finish", "trash matches the verified archive"
    # Roll back only when every file in the dir is a listed member whose
    # original path is free; a member still at its original path is fine.
    taken = [m["path"] for m in members if m["rel"] in rels and os.path.lexists(m["path"])]
    if taken:
        return "leave", "original path(s) already present: %s" % ", ".join(taken[:5])
    return "rollback", "trash does not match the archive: %s" % (", ".join(bad[:5]) or "incomplete")


def _recover_one(uid: str, rec: dict, dest, manifest: Manifest, out) -> None:
    """Resolve one reclaim journal from its canonical trash dir, or leave it."""
    entry = _trash_dir(dest, uid)
    action, why = _trash_plan(manifest, entry)
    if action == "finish":
        _finish_reclaim(rec, dest, manifest)
        print("  recovered reclaim %s: reclaimed" % uid, file=out)
    elif action == "archive":
        manifest.write(dict(rec, status="archived", reclaim_reason="recovered: nothing in trash"))
        print("  recovered reclaim %s: archived" % uid, file=out)
    elif action == "rollback":
        leftover = _rollback(entry, rec["trash_members"])
        manifest.write(
            dict(
                rec,
                status="error" if leftover else "archived",
                error="recovered: %s%s" % (why, "; " + leftover if leftover else ""),
            )
        )
        print("  recovered reclaim %s: rolled back" % uid, file=out)
    else:
        print("  trash dir %s left in place (%s)" % (entry, why), file=out)


def recover_trash(dest, manifest: Manifest, out) -> int:
    """Resolve every reclaim journal and report every other trash dir.

    Runs at the start of every ``--apply``. A record whose latest status is
    ``reclaiming`` or ``error`` and that carries ``trash_members`` is
    resolved from its canonical trash dir: when the dir holds exactly the
    recorded members, each hashing to its recorded sha256, and the archive
    verifies, the reclaim is finished; when every file is a listed member
    whose original path is free, the files are moved back. Anything else is
    left exactly as it is and reported. A trash dir no record names, or one
    whose record is not a reclaim journal, is never touched. Returns the
    number of records resolved.
    """
    root = _trash_root(dest)
    resolved = 0
    resolved_uids: set[str] = set()

    def needs_recovery(rec) -> bool:
        return rec.get("status") == "reclaiming" or (
            rec.get("status") == "error" and bool(rec.get("trash_members"))
        )

    for uid, rec in list(manifest.latest.items()):
        if not needs_recovery(rec):
            continue
        _recover_one(uid, rec, dest, manifest, out)
        resolved_uids.add(uid)
        resolved += 1
    if root.is_dir():
        for entry in sorted(root.iterdir()):
            if not entry.is_dir():
                continue
            uid = _trash_uid(manifest, entry)
            if uid is None:
                print("  trash without a manifest record, left in place: %s" % entry, file=out)
                continue
            if uid in resolved_uids:
                continue
            print("  trash dir %s has no reclaim journal, left in place" % entry, file=out)
    return resolved


# --------------------------------------------------------------- manifest

#: Where the rolled-off manifest records live, under the state dir.
MANIFEST_SEGMENTS = "manifest-segments"
#: Records older than this many days are rolled into a segment.
MANIFEST_KEEP_DAYS = 7.0
#: Level for a segment. The manifest is 36k lines of near-identical JSON
#: records, so the ratio flattens out far below the archive level: measured
#: on a 100 MB slice, ``-9 --long=27`` took 4.3 s and gave 13.7 MB, while
#: ``-19 --long=31`` took 238 s (55x) for 11.3 MB (18% less). 30 MB is not
#: worth 49 minutes, so a segment is written at -9.
MANIFEST_ZSTD_LEVEL = "-9"
MANIFEST_ZSTD_LONG = "--long=27"


def _segment_dir(state_dir) -> Path:
    return Path(state_dir) / MANIFEST_SEGMENTS


def manifest_segments(state_dir) -> list[Path]:
    """The segment files, oldest first.

    The name is ``seg-<newest-ts-ms>-<seq>.jsonl.zst``, so a plain name sort
    is chronological: every segment holds records older than the cutoff at
    the time it was written, and a later segment holds later records.
    """
    base = _segment_dir(state_dir)
    if not base.is_dir():
        return []
    return sorted(p for p in base.glob("*.jsonl.zst") if p.is_file() and not p.is_symlink())


def _iter_segment_lines(path):
    """Yield the raw lines of one compressed segment (no truncation).

    Manifest lines carry a member list and can be long, so this reads whole
    lines rather than the bounded ``_split_lines`` used for log text.
    """
    proc = subprocess.Popen([_zstd_bin(), "-dc", ZSTD_LONG, str(path)], stdout=subprocess.PIPE)
    try:
        for line in proc.stdout:
            yield line.decode("utf-8", "replace")
    finally:
        proc.stdout.close()
        rc = proc.wait()
    if rc != 0:
        raise ArchiveError("zstd -dc exited %d on %s" % (rc, path))


def _line_ts(line: str):
    """The record's ``ts``, or ``None`` when the line is not a record."""
    try:
        rec = json.loads(line)
    except ValueError:
        return None
    if not isinstance(rec, dict):
        return None
    ts = rec.get("ts")
    if isinstance(ts, (int, float)):
        return float(ts)
    return None


def _next_segment_path(state_dir, newest_ts: float) -> Path:
    base = _segment_dir(state_dir)
    base.mkdir(parents=True, exist_ok=True)
    stem = "seg-%013d" % int(newest_ts * 1000)
    seq = 0
    while (base / ("%s-%04d.jsonl.zst" % (stem, seq))).exists():
        seq += 1
    return base / ("%s-%04d.jsonl.zst" % (stem, seq))


def compact_manifest(state_dir, *, apply: bool = False, older_than_days: float = MANIFEST_KEEP_DAYS,
                     out=None, now: float | None = None) -> int:
    """Roll manifest records older than the cutoff into a zstd segment.

    Lossless: every line is moved byte for byte, never re-serialized, and a
    line whose ``ts`` cannot be read stays in the plain file (nothing is
    dropped for being unparseable). The segment is written streaming - the
    moved lines go through a pipe into ``zstd``, so the manifest is never
    held in memory and never written out as a second plain copy - and it is
    verified (the decompressed segment's sha256 and length equal the sha256
    and length of the bytes that were moved) before the plain file is
    replaced. Both replaces are atomic, and a crash between them leaves the
    records in both places, which the "last record wins" read rule
    tolerates.

    Dry run unless ``apply``: it still writes and compresses the segment to
    measure the real saving, then deletes it. Takes ``archive.lock`` so it
    never races a pack. Returns 0, or 1 when the verification failed
    (nothing replaced).
    """
    out = out or sys.stdout
    now = time.time() if now is None else float(now)
    state_dir = Path(_abs_path(state_dir))
    path = state_dir / "manifest.jsonl"
    if not path.exists():
        print("manifest compact: no manifest at %s" % path, file=out)
        return 0
    cutoff = now - float(older_than_days) * 86400.0
    before = path.stat().st_size
    lock_fh = open(state_dir / "archive.lock", "a+")
    try:
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            print("manifest compact: another logs sessions run holds the lock", file=out)
            return 3
        # Pass 1 over the manifest: which lines move, and the newest of them
        # (it names the segment). Nothing is held but the counts.
        moved = 0
        kept = 0
        kept_bytes = 0
        newest = 0.0
        with open(path, "rb") as fh:
            for raw in fh:
                if not raw.strip():
                    continue
                ts = _line_ts(raw.decode("utf-8", "replace"))
                if ts is not None and ts < cutoff:
                    moved += 1
                    newest = max(newest, ts)
                else:
                    kept += 1
                    kept_bytes += len(raw)
        if not moved:
            print(
                "manifest compact: nothing older than %.0f days (%d line(s) kept, %s)"
                % (older_than_days, kept, _fmt(before)),
                file=out,
            )
            return 0
        segment = _next_segment_path(state_dir, newest)
        tmp_seg = str(segment) + ".tmp"
        tmp_manifest = str(path) + ".compact.tmp"
        try:
            want_sha, want_len, moved_bytes = _write_segment(path, tmp_seg, cutoff)
        except ArchiveError as exc:
            print("manifest compact: segment write failed (%s); nothing replaced" % exc, file=out)
            _unlink_quiet(tmp_seg, tmp_manifest)
            return 1
        if moved_bytes != moved:
            print(
                "manifest compact: manifest changed while compacting (%d -> %d old line(s)); nothing replaced"
                % (moved, moved_bytes),
                file=out,
            )
            _unlink_quiet(tmp_seg, tmp_manifest)
            return 3
        try:
            got_sha, got_len = _decompressed_sha(tmp_seg)
        except ArchiveError as exc:
            print("manifest compact: cannot read the new segment back (%s); nothing replaced" % exc, file=out)
            _unlink_quiet(tmp_seg, tmp_manifest)
            return 1
        if got_sha != want_sha or got_len != want_len:
            print(
                "manifest compact: segment verification failed (sha %s/%s, bytes %d/%d); nothing replaced"
                % (want_sha[:12], got_sha[:12], want_len, got_len),
                file=out,
            )
            _unlink_quiet(tmp_seg, tmp_manifest)
            return 1
        seg_bytes = os.path.getsize(tmp_seg)
        # Pass 2: the live tail, written to its own temp. It is the small
        # half (records newer than the cutoff), so this one plain temp is
        # bounded by the cutoff, not by the history.
        kept_now = _write_tail(path, tmp_manifest, cutoff)
        after = os.path.getsize(tmp_manifest)
        try:
            if apply:
                os.replace(tmp_seg, segment)
                _fsync_dir(str(segment.parent))
                os.replace(tmp_manifest, path)
                _fsync_dir(str(path.parent))
            print(
                "%s %d line(s) -> %s (%s); manifest %s -> %s; saved %s (%.1f%%)"
                % (
                    "rolled" if apply else "would roll",
                    moved,
                    segment.name,
                    _fmt(seg_bytes),
                    _fmt(before),
                    _fmt(after),
                    _fmt(before - after),
                    100.0 * (before - after) / before if before else 0.0,
                ),
                file=out,
            )
            if kept_now != kept:
                print(
                    "note: %d record(s) were appended while compacting; they stay in the live tail"
                    % (kept_now - kept),
                    file=out,
                )
            if not apply:
                print("dry run: nothing replaced; re-run with --apply", file=out)
            return 0
        finally:
            _unlink_quiet(tmp_manifest)
    finally:
        lock_fh.close()


def _unlink_quiet(*paths) -> None:
    for path in paths:
        try:
            os.unlink(path)
        except OSError:
            pass


def _write_segment(manifest_path: Path, tmp_zst: str, cutoff: float) -> tuple[str, int, int]:
    """Stream the old lines through ``zstd`` into ``tmp_zst``; return the check.

    The moved bytes go straight into the compressor's stdin, so the manifest
    is never held in memory and never written out as a second plain copy: at
    36k lines and 1.2 GiB the old version of this wrote a 1.2 GiB plain temp.
    The sha256 and length are of exactly the bytes that went in, which is
    what the caller verifies against the decompressed segment.
    """
    digest = hashlib.sha256()
    total = 0
    lines = 0
    enc = subprocess.Popen(
        [_zstd_bin(), MANIFEST_ZSTD_LEVEL, MANIFEST_ZSTD_LONG, ZSTD_THREADS, "-q", "-f", "-o", tmp_zst],
        stdin=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        with open(manifest_path, "rb") as src:
            for raw in src:
                if not raw.strip():
                    continue
                ts = _line_ts(raw.decode("utf-8", "replace"))
                if ts is None or ts >= cutoff:
                    continue
                if not raw.endswith(b"\n"):
                    raw += b"\n"
                enc.stdin.write(raw)
                digest.update(raw)
                total += len(raw)
                lines += 1
        enc.stdin.close()
    except BaseException:
        enc.kill()
        enc.wait()
        raise
    err = enc.stderr.read() if enc.stderr else b""
    if enc.stderr:
        enc.stderr.close()
    rc = enc.wait()
    if rc != 0:
        raise ArchiveError(
            "zstd %s exited %d: %s" % (MANIFEST_ZSTD_LEVEL, rc, err.decode("utf-8", "replace")[:200])
        )
    return digest.hexdigest(), total, lines


def _write_tail(manifest_path: Path, tmp_manifest: str, cutoff: float) -> int:
    """Write the live tail (records at or newer than the cutoff) to a temp."""
    kept = 0
    with open(manifest_path, "rb") as src, open(tmp_manifest, "wb") as dst:
        for raw in src:
            if not raw.strip():
                continue
            ts = _line_ts(raw.decode("utf-8", "replace"))
            if ts is not None and ts < cutoff:
                continue
            if not raw.endswith(b"\n"):
                raw += b"\n"
            dst.write(raw)
            kept += 1
    return kept


class Manifest:
    """Append-only JSON lines; the last record for a unit wins.

    ``dest`` is the archive dest this manifest belongs to (``state_dir``'s
    parent). Stored paths are resolved against it at read time, so a record
    written under an older dest still resolves after the data moves.

    The manifest is split in two: ``manifest.jsonl`` holds the live tail
    (records newer than the compaction cutoff) and
    ``manifest-segments/*.jsonl.zst`` hold the older records, compressed.
    Segments are read first, oldest first, then the plain file, so the
    "last record wins" rule is unchanged. ``compact_manifest`` does the
    rolling; a manifest with no segments reads exactly as before.
    """

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = Path(_abs_path(state_dir))
        self.dest = self.state_dir.parent
        self.path = self.state_dir / "manifest.jsonl"
        self.latest: dict[str, dict] = {}
        # The last record per (unit, rev). A unit that grew after it was
        # archived is packed again with a new rev, and the store keeps both
        # revisions (``rev`` is part of its dedupe key), so a rebuild needs
        # every revision, not just the newest.
        self.records: dict[tuple[str, str], dict] = {}
        self.lines = 0
        for segment in manifest_segments(self.state_dir):
            for line in _iter_segment_lines(segment):
                self._add(line)
        if self.path.exists():
            with open(self.path, "r", encoding="utf-8") as fh:
                for line in fh:
                    self._add(line)

    def _add(self, line: str) -> None:
        line = line.strip()
        if not line:
            return
        try:
            rec = json.loads(line)
        except ValueError:
            return
        if isinstance(rec, dict) and rec.get("unit"):
            self.latest[rec["unit"]] = rec
            self.records[(rec["unit"], str(rec.get("rev") or "0"))] = rec
            self.lines += 1

    def write(self, rec: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        rec = dict(rec, ts=round(time.time(), 3))
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, separators=(",", ":"), sort_keys=True) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        self.latest[rec["unit"]] = rec
        self.records[(rec["unit"], str(rec.get("rev") or "0"))] = rec


def archive_path(state_dir: Path, unit: Unit, seq: int = 0) -> Path:
    """``<dest>/archive/<tool>/<key>.<seq>.tar.zst``. A pack never replaces."""
    return Path(state_dir) / "archive" / unit.tool / ("%s.%d.tar.zst" % (unit.key, seq))


def next_archive_seq(state_dir: Path, unit: Unit) -> int:
    """The next free archive sequence for a unit (0 when none exist)."""
    base = archive_path(state_dir, unit, 0).parent
    prefix = os.path.basename(unit.key) + "."
    seq = 0
    if base.is_dir():
        for name in os.listdir(base):
            if not (name.startswith(prefix) and name.endswith(".tar.zst")):
                continue
            mid = name[len(prefix): -len(".tar.zst")]
            if mid.isdigit():
                seq = max(seq, int(mid) + 1)
    return seq


# --------------------------------------------------------------- eligibility

def _idle(unit: Unit, cfg: dict, now: float) -> bool:
    return (now - unit.newest_mtime) >= float(cfg["min_idle_hours"]) * 3600.0


def _is_open(unit: Unit, open_set: set) -> bool:
    return any(os.path.realpath(m.path) in open_set for m in unit.members)


def _reclaim_ready(unit: Unit, cfg: dict, now: float) -> bool:
    days = float(cfg["reclaim_days_by_tool"].get(unit.tool, cfg["reclaim_days"]))
    return (now - unit.newest_mtime) >= days * 24.0 * 3600.0


def _done(unit: Unit, manifest: Manifest) -> bool:
    prior = manifest.latest.get(unit.uid)
    return (
        bool(prior)
        and prior.get("status") in ("reclaimed", "restored")
        and _fp_equal(prior.get("members"), fingerprint(unit))
    )


def _settled(unit: Unit, manifest: Manifest) -> bool:
    """Archived, reclaimed or restored with a matching fingerprint."""
    prior = manifest.latest.get(unit.uid)
    return (
        bool(prior)
        and prior.get("status") in ("archived", "reclaimed", "restored")
        and _fp_equal(prior.get("members"), fingerprint(unit))
    )


# --------------------------------------------------------------- pass

def _prepare_archive(unit: Unit, prior: dict | None, fp, state_dir: Path) -> tuple[list[dict], Path, int, list]:
    """The unit's archive: reuse the recorded one, or pack, verify and keep a new one.

    A retry after an error record must not pack a second copy of the same
    content, so the recorded archive is reused whenever its size and members
    still match this fingerprint.
    """
    reuse = None
    for known in (prior or {}, (prior or {}).get("pending_archive") or {}):
        if not known.get("archive") or not _fp_equal(known.get("members"), fp):
            continue
        path = resolve_stored_path(state_dir, known.get("archive_rel"), known["archive"])
        if os.path.exists(path) and os.path.getsize(path) == int(known.get("archive_bytes") or -1):
            reuse = known

    if reuse is not None:
        records = reuse["members"]
        archive = Path(resolve_stored_path(state_dir, reuse.get("archive_rel"), reuse["archive"]))
        seq = int(reuse.get("seq", 0))
        archives = list(reuse.get("archives") or [])
        if not archives:
            archives = [
                {
                    "seq": seq,
                    "path": str(archive),
                    "rel": dest_rel(archive, state_dir),
                    "bytes": int(reuse.get("archive_bytes") or 0),
                    "members": records,
                }
            ]
        return records, archive, seq, archives

    seq = next_archive_seq(state_dir, unit)
    archive = archive_path(state_dir, unit, seq)
    archive.parent.mkdir(parents=True, exist_ok=True)
    tmp = str(archive) + ".tmp"
    try:
        records = pack(unit, tmp)
        for rec, member in zip(records, unit.members):
            if rec["lines"] is None:
                rec["lines"] = count_member_rows(member, unit)
        verify_archive(tmp, records)
        if os.path.exists(archive):
            raise ArchiveError("refusing to replace existing archive %s" % archive)
        os.rename(tmp, archive)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
    archives = list((prior or {}).get("archives") or [])
    archives.append(
        {
            "seq": seq,
            "path": str(archive),
            "rel": dest_rel(archive, state_dir),
            "bytes": os.path.getsize(archive),
            "members": records,
        }
    )
    return records, archive, seq, archives


#: What a retry needs to find the archive an unverified attempt already packed.
PENDING_ARCHIVE_KEYS = ("archive", "archive_rel", "archive_bytes", "seq", "archives", "members")
#: After this many failures on unchanged content, retry once per wait instead of every pass.
FAILURES_BEFORE_WAIT = 3
FAILURE_WAIT_S = 24 * 3600.0


def _waiting_after_failures(prior: dict | None, fp, now: float) -> bool:
    """True when this exact content keeps failing and was tried recently."""
    if not prior or prior.get("status") != "error":
        return False
    pending = prior.get("pending_archive") or {}
    return (
        int(prior.get("failures") or 0) >= FAILURES_BEFORE_WAIT
        and _fp_equal(pending.get("members"), fp)
        and now - float(prior.get("ts") or 0) < FAILURE_WAIT_S
    )


def _archived_record(unit: Unit, records: list[dict], archive: Path, seq: int, archives: list,
                     rev: str, total: int, state_dir: Path, stats: dict | None = None) -> dict:
    """The manifest record that says "this unit's rows are in the store, verified".

    ``stats`` carries the base64 bytes and rows that ``insert_unit`` replaced
    with a marker before ingest (the tar keeps the original bytes).
    """
    stats = stats or {}
    return {
        "unit": unit.uid,
        "tool": unit.tool,
        "key": unit.key,
        "session": unit.session,
        "root": unit.root,
        "parent": unit.parent,
        "archive": str(archive),
        "archive_rel": dest_rel(archive, state_dir),
        "archive_bytes": os.path.getsize(archive),
        "zstd_level": ZSTD_LEVEL,
        "zstd_long": ZSTD_LONG,
        "seq": seq,
        "archives": archives,
        "raw_bytes": unit.raw_bytes,
        "rev": rev,
        "lines": total,
        "members": records,
        "status": "archived",
        # Base64 bytes replaced by a marker before ingest (the tar keeps them).
        "stripped_bytes": int(stats.get("stripped_bytes") or 0),
        "stripped_rows": int(stats.get("stripped_rows") or 0),
    }


def process_unit(
    unit: Unit,
    prior: dict | None,
    cfg: dict,
    client,
    manifest: Manifest,
    state_dir: Path,
    out,
    *,
    no_reclaim: bool,
    now: float,
) -> str:
    """Archive, ingest and maybe reclaim one unit. Returns the outcome name."""
    fp = fingerprint(unit)
    if prior and prior.get("status") in ("reclaimed", "restored") and _fp_equal(prior.get("members"), fp):
        return "done"
    if prior and prior.get("status") == "reclaiming":
        # recover_trash runs first; an unresolved journal is never re-packed.
        return "skipped"
    if prior and prior.get("status") == "archived" and _fp_equal(prior.get("members"), fp):
        if no_reclaim:
            return "archived"
        reason = reclaim_unit(unit, prior, cfg, now, manifest, state_dir, client)
        if reason:
            print("  keep %s: %s" % (unit.uid, reason), file=out)
            return "archived"
        print("  reclaimed %s" % unit.uid, file=out)
        return "reclaimed"

    records, archive, seq, archives = _prepare_archive(unit, prior, fp, state_dir)
    stats: dict = {}
    rev, total, sent = ingest_unit(unit, records, prior, client, stats)
    rec = _archived_record(unit, records, archive, seq, archives, rev, total, state_dir, stats)
    manifest.write(rec)
    print(
        "  archived %s  raw %d -> zst %d  rows %d (sent %d, rev %s, seq %d)"
        % (unit.uid, unit.raw_bytes, rec["archive_bytes"], total, sent, rev, seq),
        file=out,
    )
    if no_reclaim:
        return "archived"
    reason = reclaim_unit(unit, rec, cfg, now, manifest, state_dir, client)
    if reason:
        print("  keep %s: %s" % (unit.uid, reason), file=out)
        return "archived"
    print("  reclaimed %s" % unit.uid, file=out)
    return "reclaimed"


#: Units posted per store batch when a pass is batching (see ``stage_unit``).
#: A flush per unit makes VictoriaLogs seal and merge a part each time; one
#: flush per batch is what keeps a pass over thousands of units linear.
BATCH_UNITS = 32
#: Raw bytes per batch. Rows are streamed from the packed archive, so this
#: bounds how long a batch runs, not memory.
BATCH_BYTES = 64 * 2 ** 20


def stage_unit(unit: Unit, prior: dict | None, cfg: dict, client, state_dir: Path, out) -> dict:
    """Pack (or reuse) one unit and post its rows, without flushing or claiming anything.

    The rows are posted but not yet flushed, so nothing about this unit is
    verifiable and no manifest record is written: ``commit_batch`` does that
    after its one flush. A crash here leaves an archive file on disk and rows
    in the store, exactly where a crash in the middle of ``process_unit`` left
    them before; the next run reuses the archive and sees the rows as posted.
    """
    first_free_seq = next_archive_seq(state_dir, unit)
    records, archive, seq, archives = _prepare_archive(unit, prior, fingerprint(unit), state_dir)
    stats: dict = {}
    try:
        rev, total, sent = insert_unit(unit, records, prior, client, stats)
    except Exception:
        if seq == first_free_seq:
            os.remove(archive)
        raise
    return {
        "unit": unit,
        "rec": _archived_record(unit, records, archive, seq, archives, rev, total, state_dir, stats),
        "total": total,
        "sent": sent,
    }


def commit_batch(
    items: list[dict],
    cfg: dict,
    client,
    manifest: Manifest,
    state_dir: Path,
    out,
    *,
    no_reclaim: bool,
    now: float,
) -> dict:
    """One flush for the batch, then verify, archive and (unless told not to) reclaim each unit.

    The claims stay per unit and in order: a unit is archived in the manifest
    only after its own verify passes, and a unit that fails is recorded as an
    error without stopping the rest of the batch.
    """
    results = {"archived": 0, "reclaimed": 0, "errors": 0}
    if not items:
        return results
    if any(item["sent"] for item in items):
        try:
            client.flush()
        except Exception as exc:  # noqa: BLE001 - the whole batch is unverified
            reason = "%s: %s" % (exc.__class__.__name__, exc)
            for item in items:
                results["errors"] += 1
                _record_error(item, reason, manifest, out)
            return results
    for item in items:
        unit, rec = item["unit"], item["rec"]
        try:
            verify_unit(client, unit.uid, rec["rev"], item["total"])
            manifest.write(rec)
            print(
                "  archived %s  raw %d -> zst %d  rows %d (sent %d, rev %s, seq %d)"
                % (unit.uid, unit.raw_bytes, rec["archive_bytes"], item["total"], item["sent"],
                   rec["rev"], rec["seq"]),
                file=out,
            )
            if no_reclaim:
                results["archived"] += 1
                continue
            reason = reclaim_unit(unit, rec, cfg, now, manifest, state_dir, client)
            if reason:
                print("  keep %s: %s" % (unit.uid, reason), file=out)
                results["archived"] += 1
            else:
                print("  reclaimed %s" % unit.uid, file=out)
                results["reclaimed"] += 1
        except Exception as exc:  # noqa: BLE001 - one unit never sinks its batch mates
            results["errors"] += 1
            _record_error(item, "%s: %s" % (exc.__class__.__name__, exc), manifest, out)
    return results


def _record_error(item: dict, reason: str, manifest: Manifest, out) -> None:
    """Record a failed unit so the next run resumes it, keeping any reclaim journal fields."""
    rec = item["rec"]
    base = dict(rec)
    latest = manifest.latest.get(item["unit"].uid) or {}
    base.update(latest)
    base.setdefault("unit", item["unit"].uid)
    base.setdefault("tool", item["unit"].tool)
    base.setdefault("key", item["unit"].key)
    earlier = latest.get("pending_archive") or {}
    same_content = _fp_equal(earlier.get("members"), fingerprint(item["unit"]))
    base["failures"] = int(latest.get("failures") or 0) + 1 if same_content else 1
    base["pending_archive"] = {key: rec[key] for key in PENDING_ARCHIVE_KEYS}
    base["status"] = "error"
    base["error"] = reason[:500]
    manifest.write(base)
    print("  ERROR %s: %s" % (item["unit"].uid, reason), file=out)


def apply_pass(
    units: list[Unit],
    cfg: dict,
    client,
    manifest: Manifest,
    state_dir: Path,
    open_set: set,
    out,
    *,
    no_reclaim: bool,
    limit: int | None,
    max_minutes: float,
    now: float,
) -> dict:
    results = {"archived": 0, "reclaimed": 0, "done": 0, "skipped": 0, "errors": 0, "budget": False}
    started = time.monotonic()
    budget = max_minutes * 60.0
    picked = 0
    # Units posted but not yet flushed: one flush covers the batch, then each
    # unit is verified and archived on its own. A flush per unit made
    # VictoriaLogs seal and merge a part per small unit (2026-11-21).
    batch: list[dict] = []
    batch_bytes = 0

    def commit() -> None:
        nonlocal batch, batch_bytes
        for name, count in commit_batch(
            batch, cfg, client, manifest, state_dir, out, no_reclaim=no_reclaim, now=now
        ).items():
            results[name] += count
        batch, batch_bytes = [], 0

    # Resolve any journal left by a crash before planning new work.
    recover_trash(state_dir, manifest, out)
    for unit in units:
        if limit is not None and picked >= limit:
            break
        if max_minutes > 0 and time.monotonic() - started >= budget:
            results["budget"] = True
            print("budget reached, resume next run", file=out)
            break
        prior = manifest.latest.get(unit.uid)
        if _done(unit, manifest):
            results["done"] += 1
            continue
        if not _idle(unit, cfg, now):
            results["skipped"] += 1
            continue
        if _is_open(unit, open_set):
            results["skipped"] += 1
            continue
        if _waiting_after_failures(prior, fingerprint(unit), now):
            results["skipped"] += 1
            continue
        picked += 1
        try:
            if prior and (prior.get("status") == "reclaiming" or _settled(unit, manifest)):
                # Already packed: this pass only re-verifies its rows and maybe
                # reclaims it, so there is nothing to batch.
                outcome = process_unit(
                    unit, prior, cfg, client, manifest, state_dir, out, no_reclaim=no_reclaim, now=now
                )
                results[outcome] = results.get(outcome, 0) + 1
            else:
                batch.append(stage_unit(unit, prior, cfg, client, state_dir, out))
                batch_bytes += unit.raw_bytes
                if len(batch) >= BATCH_UNITS or batch_bytes >= BATCH_BYTES:
                    commit()
        except Exception as exc:  # one unit never stops the run
            results["errors"] += 1
            reason = "%s: %s" % (exc.__class__.__name__, exc)
            # Start from the *latest* record, never the stale `prior`
            # argument: reclaim writes a `reclaiming` journal with
            # `trash`/`trash_members` before it moves anything, and dropping
            # those here would strand the originals in trash with no way to
            # recover them on the next pass.
            latest = manifest.latest.get(unit.uid)
            base = dict(prior) if prior else {}
            if latest:
                base.update(latest)
            # Keep the confirmed members, rev and totals so the next run
            # resumes instead of rejecting already-posted rows.
            base.update(
                {
                    "unit": unit.uid,
                    "tool": unit.tool,
                    "key": unit.key,
                    "status": "error",
                    "error": reason[:500],
                }
            )
            if "members" not in base:
                base["members"] = _fp_members(fingerprint(unit))
            manifest.write(base)
            print("  ERROR %s: %s" % (unit.uid, reason), file=out)
    if batch:
        commit()
    return results


# --------------------------------------------------------------- census

def _tree_bytes(pattern: str) -> int:
    import glob

    total = 0
    for base in glob.glob(os.path.expanduser(pattern)):
        if os.path.isfile(base) and not os.path.islink(base):
            try:
                total += os.path.getsize(base)
            except OSError:
                pass
            continue
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = [d for d in dirnames if not os.path.islink(os.path.join(dirpath, d))]
            for name in filenames:
                path = os.path.join(dirpath, name)
                if os.path.islink(path):
                    continue
                try:
                    total += os.path.getsize(path)
                except OSError:
                    pass
    return total


def _fmt(n: int) -> str:
    return "%.2f GB" % (n / 1e9)


def census(
    units: list[Unit],
    cfg: dict,
    manifest: Manifest,
    open_set: set,
    now: float,
    out,
    meta: dict,
    *,
    sample: int = 3,
) -> tuple[dict, int]:
    """Print the per-tool census. Returns ``(per_tool, planned)``."""
    per: dict[str, dict] = {}
    planned = 0
    for unit in units:
        row = per.setdefault(
            unit.tool,
            {"units": 0, "raw": 0, "eligible": 0, "archived": 0, "reclaim": 0, "reclaim_bytes": 0},
        )
        row["units"] += 1
        row["raw"] += unit.raw_bytes
        prior = manifest.latest.get(unit.uid)
        fp = fingerprint(unit)
        if prior and prior.get("status") in ("archived", "reclaimed") and _fp_equal(prior.get("members"), fp):
            row["archived"] += 1
            if prior.get("status") == "archived" and _reclaim_ready(unit, cfg, now) and not _is_open(unit, open_set):
                row["reclaim"] += 1
                row["reclaim_bytes"] += unit.raw_bytes
                planned += 1
        elif _idle(unit, cfg, now) and not _is_open(unit, open_set):
            row["eligible"] += 1
            planned += 1

    print("mode: dry-run   dest: %s   min-idle: %g h   reclaim: %g d" % (cfg["dest"], cfg["min_idle_hours"], cfg["reclaim_days"]), file=out)
    print("", file=out)
    print(
        "%-12s %7s %12s %10s %10s %10s %12s"
        % ("tool", "units", "raw", "eligible", "archived", "reclaim", "reclaim bytes"),
        file=out,
    )
    for tool in sorted(per):
        row = per[tool]
        print(
            "%-12s %7d %12s %10d %10d %10d %12s"
            % (
                tool,
                row["units"],
                _fmt(row["raw"]),
                row["eligible"],
                row["archived"],
                row["reclaim"],
                _fmt(row["reclaim_bytes"]),
            ),
            file=out,
        )
    if meta.get("absent"):
        print("absent roots: %s" % ", ".join(meta["absent"]), file=out)
    for label, pattern in OUT_OF_SCOPE:
        print("out of scope (%s): %s" % (label, _fmt(_tree_bytes(pattern))), file=out)

    projected = _projected(units, cfg, manifest, open_set, now, sample)
    if projected:
        print("projected archive (first %d eligible units per tool): %s" % (sample, _fmt(projected)), file=out)
    live = live_files([u.tool for u in units])
    if live:
        counts: dict[str, int] = {}
        for tool, _path in live:
            counts[tool] = counts.get(tool, 0) + 1
        print(
            "live history files: %s"
            % ", ".join("%s %d" % (tool, counts[tool]) for tool in sorted(counts)),
            file=out,
        )
    print("", file=out)
    print("planned actions: %d" % planned, file=out)
    return per, planned


def _projected(units, cfg, manifest, open_set, now, sample) -> int:
    """Compress a sample of eligible units into a temp dir and sum the copies."""
    picked: dict[str, int] = {}
    total = 0
    tmpdir = _private_mkdtemp("session-archive-sample-")
    try:
        for unit in units:
            if picked.get(unit.tool, 0) >= sample:
                continue
            prior = manifest.latest.get(unit.uid)
            if prior and prior.get("status") in ("archived", "reclaimed") and _fp_equal(prior.get("members"), fingerprint(unit)):
                continue
            if not _idle(unit, cfg, now) or _is_open(unit, open_set):
                continue
            out_path = os.path.join(tmpdir, "%s-%d.tar.zst" % (unit.tool, picked.get(unit.tool, 0)))
            try:
                pack(unit, out_path)
                total += os.path.getsize(out_path)
            except Exception:
                continue
            picked[unit.tool] = picked.get(unit.tool, 0) + 1
    finally:
        _discard_tree(tmpdir)
    return total


# --------------------------------------------------------------- restore

def _find_record(manifest: Manifest, arg: str) -> dict | None:
    if arg in manifest.latest:
        return manifest.latest[arg]
    dest = manifest.dest
    for rec in manifest.latest.values():
        if resolve_stored_path(dest, rec.get("archive_rel"), rec.get("archive")) == arg:
            return rec
        for entry in rec.get("archives") or []:
            if resolve_stored_path(dest, entry.get("rel"), entry.get("path")) == arg:
                return rec
    matches = [
        rec
        for rec in manifest.latest.values()
        if rec.get("session") == arg or rec.get("key") == arg or str(rec.get("key", "")).endswith("/" + arg)
    ]
    if not matches:
        return None
    matches.sort(key=lambda r: 0 if r.get("status") in ("archived", "reclaimed") else 1)
    return matches[0]


def _seq_entries(rec: dict, dest) -> list[dict]:
    """Every archive version recorded for a unit, newest sequence first.

    ``path`` is resolved against the current ``dest``: a record with a
    ``rel`` follows the data, and a legacy absolute path is re-anchored when
    its file is gone.
    """
    entries = []
    seen = set()
    for entry in rec.get("archives") or []:
        if not isinstance(entry, dict) or not (entry.get("path") or entry.get("rel")):
            continue
        path = resolve_stored_path(dest, entry.get("rel"), entry.get("path"))
        if not path or path in seen:
            continue
        seen.add(path)
        entries.append(dict(entry, path=path))
    current = rec.get("archive")
    if current or rec.get("archive_rel"):
        path = resolve_stored_path(dest, rec.get("archive_rel"), current)
        if path and path not in seen:
            entry = {
                "seq": int(rec.get("seq") or 0),
                "path": path,
                "members": rec.get("members") or [],
            }
            if rec.get("archive_bytes") is not None:
                entry["bytes"] = int(rec["archive_bytes"])
            entries.append(entry)
    entries.sort(key=lambda e: int(e.get("seq") or 0), reverse=True)
    return entries


def _entry_error(entry: dict) -> str | None:
    """Why this archive version cannot be restored, or None when it can."""
    path = entry.get("path")
    members = entry.get("members") or []
    if not path:
        return "no path recorded"
    if not os.path.exists(path):
        return "missing"
    if not members:
        return "no member list recorded for this sequence"
    size = entry.get("bytes")
    if size is not None and os.path.getsize(path) != int(size):
        return "size changed"
    try:
        verify_archive(path, members)
    except ArchiveError as exc:
        return str(exc)
    return None


def _select_archive(manifest: Manifest, arg: str, out):
    """``(record, archive entry)`` for ``arg``, or an error string.

    An explicit archive path selects exactly that sequence and never a
    substitute, so a caller can restore an older version on purpose. A
    session id or unit id selects the newest sequence whose bytes still
    verify, falling back to older ones with a printed note.
    """
    wanted = os.path.abspath(os.path.expanduser(arg))
    for rec in manifest.latest.values():
        for entry in _seq_entries(rec, manifest.dest):
            if os.path.abspath(entry["path"]) == wanted:
                why = _entry_error(entry)
                if why:
                    return "archive %s (seq %s) cannot be restored: %s" % (
                        entry["path"],
                        entry.get("seq"),
                        why,
                    )
                return rec, entry
    rec = _find_record(manifest, arg)
    if rec is None:
        return "no archived session matches %r" % arg
    skipped = []
    chosen = None
    for entry in _seq_entries(rec, manifest.dest):
        why = _entry_error(entry)
        if why is None:
            chosen = entry
            break
        skipped.append("seq %s: %s" % (entry.get("seq"), why))
    if chosen is None:
        return "no archive version for %s can be restored (%s)" % (
            rec.get("unit"),
            "; ".join(skipped) or "none recorded",
        )
    if skipped:
        print(
            "note: newest archive for %s is unusable (%s); restoring seq %s"
            % (rec.get("unit"), "; ".join(skipped), chosen.get("seq")),
            file=out,
        )
    return rec, chosen


def _open_dir_at(name: str, parent_fd: int) -> int:
    """Open ``name`` under ``parent_fd`` as a real directory, never a symlink."""
    return os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)


def _open_dirs_at(root_fd: int, parts, create: bool) -> tuple[int, list[int]]:
    """Open the dir for ``parts`` under ``root_fd``; returns (fd, opened fds).

    Every component is opened with ``O_NOFOLLOW``, so a symlink swapped in
    after validation is refused rather than followed. With ``create`` a
    missing component is made with ``mkdir(..., dir_fd=...)`` and then opened
    the same way. The caller closes every fd in the returned list.
    """
    opened: list[int] = []
    fd = root_fd
    try:
        for part in parts:
            try:
                nfd = _open_dir_at(part, fd)
            except FileNotFoundError:
                if not create:
                    raise
                os.mkdir(part, 0o700, dir_fd=fd)
                nfd = _open_dir_at(part, fd)
            opened.append(nfd)
            fd = nfd
    except BaseException:
        for other in opened:
            os.close(other)
        raise
    return fd, opened


def _safe_rel(name: str) -> bool:
    """A relative member name with no ``..`` and no absolute prefix."""
    if not name or name.startswith("/") or os.path.isabs(name):
        return False
    parts = name.replace("\\", "/").split("/")
    return all(part not in ("", ".", "..") for part in parts)


def _extract(archive: str, dir_fd: int, members: list[dict]) -> None:
    """Extract only manifest members, as regular files, beneath ``dir_fd``.

    Every write is fd-relative: subdirectories are opened with ``O_NOFOLLOW``
    from the already-open staging dir and each file is created with
    ``O_CREAT | O_EXCL | O_NOFOLLOW``, so a pathname swapped for a symlink
    after the staging dir was opened is never followed. Rejects absolute
    names, ``..`` components, names not in the manifest, and any non-regular
    entry (symlink, hardlink, device, fifo). Verifies every member's size and
    sha256 and that every manifest member is present. Raises ``ArchiveError``
    on any doubt.
    """
    expected = {m["rel"]: m for m in members}
    seen: set[str] = set()
    proc = subprocess.Popen([_zstd_bin(), "-dc", ZSTD_LONG, archive], stdout=subprocess.PIPE)
    try:
        with tarfile.open(fileobj=proc.stdout, mode="r|") as tar:
            for info in tar:
                if info.isdir():
                    if not _safe_rel(info.name):
                        raise ArchiveError("refusing unsafe archive entry %r" % info.name)
                    continue
                if not info.isfile():
                    raise ArchiveError("refusing non-regular archive entry %r" % info.name)
                name = info.name
                if not _safe_rel(name):
                    raise ArchiveError("refusing unsafe archive entry %r" % name)
                exp = expected.get(name)
                if exp is None:
                    raise ArchiveError("archive entry %r is not in the manifest" % name)
                parts = name.split("/")
                pfd, opened = _open_dirs_at(dir_fd, parts[:-1], create=True)
                try:
                    digest = hashlib.sha256()
                    size = 0
                    src = tar.extractfile(info)
                    fd = os.open(
                        parts[-1],
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                        0o600,
                        dir_fd=pfd,
                    )
                    with os.fdopen(fd, "wb") as fh:
                        while True:
                            chunk = src.read(READ_CHUNK)
                            if not chunk:
                                break
                            digest.update(chunk)
                            size += len(chunk)
                            fh.write(chunk)
                finally:
                    for other in opened:
                        os.close(other)
                if size != exp["size"] or digest.hexdigest() != exp["sha256"]:
                    raise ArchiveError("restored %s does not match the manifest" % name)
                seen.add(name)
    finally:
        proc.stdout.close()
        proc.wait()
    missing = sorted(set(expected) - seen)
    if missing:
        raise ArchiveError("archive is missing manifest member(s): %s" % ", ".join(missing[:5]))


def _stage_device(path) -> int:
    """``st_dev`` of the staging dir; a seam for the cross-device check."""
    return os.stat(str(path), follow_symlinks=False).st_dev


def _fd_device(fd: int) -> int:
    """``st_dev`` of an open directory fd; a seam for the cross-device check."""
    return os.fstat(fd).st_dev


def _restore_staging_base(state_dir: Path) -> str:
    """Create ``<dest>/state/restore-tmp`` (mode 0700) and return its path.

    Restore stages here, never inside the replaceable target, so nothing but
    this process writes to the staging tree.
    """
    base = os.path.join(str(state_dir), "restore-tmp")
    os.makedirs(base, mode=0o700, exist_ok=True)
    st = os.lstat(base)
    if not stat.S_ISDIR(st.st_mode):
        raise OSError("staging path %s is not a directory" % base)
    os.chmod(base, 0o700)
    _DISCARD_ROOTS.add(os.path.realpath(base))
    return base


def _discard_staging(staging: str, created) -> None:
    """Discard the staging tree only while the pathname still names it.

    A pathname renamed and replaced by a symlink is left alone: the real
    tree stays under the private restore-tmp dir and nothing outside it is
    touched.
    """
    try:
        st = os.lstat(staging)
    except OSError:
        return
    if not stat.S_ISDIR(st.st_mode) or (st.st_dev, st.st_ino) != (created.st_dev, created.st_ino):
        print("warning: staging %s was replaced; leaving it in place" % staging, file=sys.stderr)
        return
    try:
        _discard_tree(staging)
    except ArchiveError as exc:
        print("warning: %s" % exc, file=sys.stderr)
        return
    _DISCARD_ROOTS.discard(staging)


def restore(arg: str, to: str | None, state_dir: Path, out) -> int:
    manifest = Manifest(state_dir)
    picked = _select_archive(manifest, arg, out)
    if isinstance(picked, str):
        print(picked, file=sys.stderr)
        return 2
    rec, entry = picked
    archive = entry["path"]
    members = entry.get("members") or []
    target = os.path.expanduser(to) if to else rec.get("parent")
    if not target:
        print("no target dir; pass --to DIR", file=sys.stderr)
        return 2
    target_abs = os.path.abspath(target)
    existing = [
        os.path.join(target_abs, m["rel"])
        for m in members
        if os.path.lexists(os.path.join(target_abs, m["rel"]))
    ]
    if existing:
        print("refusing to overwrite %d existing path(s):" % len(existing), file=sys.stderr)
        for path in existing[:20]:
            print("  %s" % path, file=sys.stderr)
        return 2
    # Every step below is fd-relative: the target is opened once with
    # O_NOFOLLOW, each component is opened with O_NOFOLLOW, and the final
    # rename uses the already-open dir fd. A symlink swapped in after the
    # target was opened is therefore never followed. Staging lives outside
    # the target, in a private dir under <dest>/state/restore-tmp, so a
    # pathname swapped inside the target cannot redirect extraction either.
    try:
        os.makedirs(target_abs, exist_ok=True)
        target_fd = os.open(target_abs, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        print("restore failed, target untouched: %s" % exc, file=sys.stderr)
        return 2
    try:
        staging_base = _restore_staging_base(state_dir)
        staging = os.path.realpath(tempfile.mkdtemp(prefix="restore-", dir=staging_base))
    except OSError as exc:
        os.close(target_fd)
        print("restore failed, target untouched: %s" % exc, file=sys.stderr)
        return 2
    _DISCARD_ROOTS.add(staging)
    try:
        staging_id = os.lstat(staging)
    except OSError as exc:
        os.close(target_fd)
        print("restore failed, target untouched: %s" % exc, file=sys.stderr)
        return 2
    tmp_fd = -1
    moved: list[str] = []
    try:
        if _stage_device(staging) != _fd_device(target_fd):
            print(
                "restore failed, target untouched: staging %s and target %s are on "
                "different devices; pass --to DIR on the same volume" % (staging, target_abs),
                file=sys.stderr,
            )
            return 2
        tmp_fd = os.open(staging, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        _extract(archive, tmp_fd, members)
        for m in members:
            parts = m["rel"].split("/")
            leaf = parts[-1]
            pfd, opened = _open_dirs_at(target_fd, parts[:-1], create=True)
            try:
                try:
                    os.stat(leaf, dir_fd=pfd, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    raise ArchiveError("refusing to overwrite %s" % m["rel"])
                os.rename(m["rel"], leaf, src_dir_fd=tmp_fd, dst_dir_fd=pfd)
                moved.append(m["rel"])
            finally:
                for fd in opened:
                    os.close(fd)
    except (ArchiveError, OSError) as exc:
        # Put back anything already renamed so the target is untouched.
        for rel in reversed(moved):
            parts = rel.split("/")
            try:
                pfd, opened = _open_dirs_at(target_fd, parts[:-1], create=False)
            except OSError:
                continue
            try:
                os.rename(parts[-1], rel, src_dir_fd=pfd, dst_dir_fd=tmp_fd)
            except OSError:
                pass
            finally:
                for fd in opened:
                    os.close(fd)
        print("restore failed, target untouched: %s" % exc, file=sys.stderr)
        return 2
    finally:
        if tmp_fd >= 0:
            os.close(tmp_fd)
        os.close(target_fd)
        _discard_staging(staging, staging_id)
    manifest.write(dict(rec, status="restored"))
    print("restored %s to %s" % (rec["unit"], target), file=out)
    return 0


# --------------------------------------------------------------- status

def status(state_dir: Path, out) -> int:
    manifest = Manifest(state_dir)
    per: dict[str, dict] = {}
    for rec in manifest.latest.values():
        tool = rec.get("tool") or str(rec.get("unit", "")).split("/")[0]
        row = per.setdefault(
            tool,
            {
                "archived": 0,
                "reclaimed": 0,
                "restored": 0,
                "reclaiming": 0,
                "error": 0,
                "archive_bytes": 0,
                "reclaimed_bytes": 0,
            },
        )
        st = rec.get("status")
        if st in row:
            row[st] += 1
        if st in ("archived", "reclaimed", "restored"):
            row["archive_bytes"] += int(rec.get("archive_bytes") or 0)
        if st == "reclaimed":
            row["reclaimed_bytes"] += int(rec.get("raw_bytes") or 0)
    print(
        "%-12s %9s %10s %9s %10s %7s %12s %14s"
        % ("tool", "archived", "reclaimed", "restored", "reclaiming", "error", "archive", "reclaimed bytes"),
        file=out,
    )
    for tool in sorted(per):
        row = per[tool]
        print(
            "%-12s %9d %10d %9d %10d %7d %12s %14s"
            % (
                tool,
                row["archived"],
                row["reclaimed"],
                row["restored"],
                row["reclaiming"],
                row["error"],
                _fmt(row["archive_bytes"]),
                _fmt(row["reclaimed_bytes"]),
            ),
            file=out,
        )
    trash = state_dir / "trash"
    if trash.is_dir():
        size = 0
        count = 0
        for dirpath, _dirnames, filenames in os.walk(trash):
            for name in filenames:
                try:
                    size += os.path.getsize(os.path.join(dirpath, name))
                    count += 1
                except OSError:
                    pass
        print("trash: %d file(s), %s (resolved by the next --apply)" % (count, _fmt(size)), file=out)
        # Recovery never deletes a trash dir it cannot prove; report every
        # dir it will leave in place so a person can look at it.
        for entry in sorted(trash.iterdir()):
            if not entry.is_dir():
                continue
            if _trash_uid(manifest, entry) is None:
                print("trash without a manifest record (left in place): %s" % entry, file=out)
                continue
            action, why = _trash_plan(manifest, entry)
            if action == "leave":
                print("trash left in place: %s (%s)" % (entry, why), file=out)
    last = state_dir / "last_success.json"
    if last.exists():
        try:
            rec = json.loads(last.read_text(encoding="utf-8"))
            print("last success: %s" % rec.get("iso", rec.get("ts")), file=out)
        except (OSError, ValueError):
            pass
    warn = state_dir / "disk_warning.json"
    if warn.exists():
        try:
            rec = json.loads(warn.read_text(encoding="utf-8"))
            print(
                "warning: dest free disk %.1f GB (< %g GB) at %s"
                % (float(rec.get("free_gb", 0)), DISK_WARN_GB, rec.get("iso", rec.get("ts"))),
                file=out,
            )
        except (OSError, ValueError, TypeError):
            pass
    errors = [r for r in manifest.latest.values() if r.get("status") == "error"]
    for rec in errors[-5:]:
        print("error %s: %s" % (rec.get("unit"), rec.get("error")), file=out)
    return 0


# --------------------------------------------------------------- scheduled

def _free_disk_gb(path) -> float | None:
    """Free space in GB on the volume holding ``path`` (nearest existing parent)."""
    probe = Path(path)
    while True:
        try:
            return shutil.disk_usage(str(probe)).free / 1e9
        except OSError:
            if probe.parent == probe:
                return None
            probe = probe.parent


def _write_disk_warning(state_dir: Path, now: float, free_gb: float) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    path = state_dir / "disk_warning.json"
    tmp = str(path) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(
            {"ts": round(now, 3), "iso": iso_from_ms(int(now * 1000)), "free_gb": round(free_gb, 2)},
            fh,
        )
        fh.write("\n")
    os.replace(tmp, path)


def _clear_disk_warning(state_dir: Path) -> None:
    try:
        (state_dir / "disk_warning.json").unlink()
    except FileNotFoundError:
        pass


def _memory_free_pct() -> int | None:
    try:
        proc = subprocess.run(["memory_pressure"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.search(r"free percentage:\s*(\d+)%", proc.stdout)
    return int(match.group(1)) if match else None


def _on_battery() -> bool:
    try:
        proc = subprocess.run(["pmset", "-g", "batt"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return False
    return "Battery Power" in proc.stdout


def scheduled_skip(state_dir: Path, now: float) -> str | None:
    last = state_dir / "last_success.json"
    if last.exists():
        try:
            rec = json.loads(last.read_text(encoding="utf-8"))
            ts = float(rec.get("ts", 0))
            if now - ts < 20 * 3600:
                return "last success %.1f h ago (< 20 h)" % ((now - ts) / 3600.0)
        except (OSError, ValueError, TypeError):
            pass
    pct = _memory_free_pct()
    if pct is not None and pct < 30:
        return "memory free %d%% (< 30%%)" % pct
    if _on_battery():
        return "on battery power"
    return None


# --------------------------------------------------------------- access

def _probe_write(state_dir: Path) -> None:
    """Create and remove a probe file in ``state_dir`` (made if missing)."""
    state_dir.mkdir(parents=True, exist_ok=True)
    probe = state_dir / (".access-probe-%d" % os.getpid())
    with open(probe, "w", encoding="utf-8") as fh:
        fh.write("ok")
        fh.flush()
        os.fsync(fh.fileno())
    os.remove(probe)


def _probe_read(path: str) -> None:
    """Read one entry of ``path``; raises OSError (EPERM under TCC)."""
    with os.scandir(path) as it:
        for _entry in it:
            break


def preflight_access(dest, tools) -> tuple[str, OSError] | None:
    """``(path, error)`` for the first path a scheduled run cannot use.

    A launchd job runs outside the user's TCC grants: reading anything under
    ``~/Documents``, ``~/Desktop``, ``~/Downloads`` or iCloud Drive fails
    with EPERM, and a job that then waits on a prompt hangs until the next
    tick. So a scheduled run proves both halves of its access first - a
    write probe in ``<dest>/state`` and one read of a tool root - and gives
    up on the first failure instead of starting work it cannot finish.
    """
    state_dir = Path(dest) / "state"
    try:
        _probe_write(state_dir)
    except OSError as exc:
        return str(state_dir), exc
    for tool in tools:
        root = os.path.expanduser(TOOLS[tool][0])
        try:
            os.stat(root)
        except FileNotFoundError:
            continue  # an absent tool root is normal, not a permission failure
        except OSError as exc:
            return root, exc
        try:
            _probe_read(root)
        except OSError as exc:
            return root, exc
    return None


# --------------------------------------------------------------- driver

def _write_last_success(state_dir: Path, now: float) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    path = state_dir / "last_success.json"
    tmp = str(path) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"ts": round(now, 3), "iso": iso_from_ms(int(now * 1000))}, fh)
        fh.write("\n")
    os.replace(tmp, path)


def run(opts: dict, out=None, *, state: Path | None = None, now: float | None = None) -> int:
    """One pass. Returns 0 ok, 1 failures or empty dry run, 2 bad options,
    3 lock held, 5 store unreachable, 6 no access for a scheduled run."""
    out = out or sys.stdout
    state_dir = Path(state) if state is not None else Path(_state_dir())
    cfg = load_config(state_dir)
    if opts.get("dest"):
        cfg["dest"] = os.path.expanduser(opts["dest"])
    now = time.time() if now is None else now
    dest = Path(cfg["dest"])

    tools = opts.get("tools") or cfg.get("tools") or list(TOOLS)
    bad = [t for t in tools if t not in TOOLS]
    if bad:
        print("unknown tool(s): %s" % ", ".join(bad), file=sys.stderr)
        return 2

    if opts.get("scheduled"):
        # First thing: prove this job can read its code roots and write its
        # dest. Under launchd, TCC answers EPERM instead of prompting, and
        # an unhandled EPERM used to leave the job waiting forever.
        blocked = preflight_access(dest, tools)
        if blocked is not None:
            path = blocked[0]
            print(
                "ERROR: no access to %s (macOS privacy: launchd jobs cannot read "
                "~/Documents; move the dest/code, see docs)" % path,
                file=out,
            )
            return 6
        state_dest = dest / "state"
        why = scheduled_skip(state_dest, now)
        if why:
            print("scheduled: skip (%s)" % why, file=out)
            return 0
        free_gb = _free_disk_gb(dest)
        if free_gb is not None and free_gb < DISK_WARN_GB:
            print(
                "WARNING: dest volume has %.1f GB free (< %g GB); running anyway, archiving frees space"
                % (free_gb, DISK_WARN_GB),
                file=out,
            )
            _write_disk_warning(state_dest, now, free_gb)
        else:
            _clear_disk_warning(state_dest)

    units, meta = discover(tools)
    manifest = Manifest(dest / "state")
    open_set = open_paths([m.path for u in units for m in u.members]) if units else set()

    if not opts.get("apply"):
        _per, planned = census(units, cfg, manifest, open_set, now, out, meta)
        if units and planned == 0 and any(not _settled(u, manifest) for u in units):
            print("dry run planned zero actions on real input", file=sys.stderr)
            return 1
        print("dry run: nothing written. Re-run with --apply to archive.", file=out)
        return 0

    client = vlogs.VLogsClient(opts.get("url") or vlogs.DEFAULT_URL)
    if not client.healthy():
        print(
            "VictoriaLogs is not reachable at %s; start it: sh scripts/vlogs_install.sh"
            % (opts.get("url") or vlogs.DEFAULT_URL),
            file=sys.stderr,
        )
        return 5

    dest.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(dest, 0o700)
    except OSError:
        pass
    marker = dest / ".metadata_never_index"
    if not marker.exists():
        marker.write_text("", encoding="utf-8")

    state_dir_dest = dest / "state"
    state_dir_dest.mkdir(parents=True, exist_ok=True)
    lock_fh = open(state_dir_dest / "archive.lock", "a+")
    try:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock_fh.close()
        print("another logs sessions run holds %s" % (state_dir_dest / "archive.lock"), file=sys.stderr)
        return 3

    try:
        results = apply_pass(
            units,
            cfg,
            client,
            manifest,
            dest,
            open_set,
            out,
            no_reclaim=bool(opts.get("no_reclaim")),
            limit=opts.get("limit"),
            max_minutes=float(opts.get("max_minutes") or cfg["max_minutes"]),
            now=now,
        )
        live_rows = 0
        for tool, path in live_files(tools):
            try:
                live_rows += ingest_live(tool, path, manifest, client)
            except Exception as exc:
                results["errors"] += 1
                print("  ERROR live %s: %s" % (path, exc), file=out)
        if live_rows:
            print("live history rows sent: %d" % live_rows, file=out)
        print("results: %s" % json.dumps(results, sort_keys=True), file=out)
        if results["errors"] == 0 and not results["budget"]:
            _write_last_success(state_dir_dest, now)
        return 1 if results["errors"] else 0
    finally:
        lock_fh.close()


_DEFAULTS = {
    "apply": False,
    "no_reclaim": False,
    "scheduled": False,
    "tools": [],
    "limit": None,
    "max_minutes": None,
    "url": None,
    "dest": None,
}


def parse_args(args: list[str]):
    opts = dict(_DEFAULTS, tools=[])
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--apply":
            opts["apply"] = True
        elif arg == "--no-reclaim":
            opts["no_reclaim"] = True
        elif arg == "--scheduled":
            opts["scheduled"] = True
        elif arg in ("--tool", "--limit", "--max-minutes", "--url", "--dest"):
            if i + 1 >= len(args):
                return "%s needs a value" % arg
            value = args[i + 1]
            i += 1
            if arg == "--tool":
                if value not in TOOLS:
                    return "--tool must be one of %s" % ", ".join(TOOLS)
                opts["tools"].append(value)
            elif arg == "--limit":
                try:
                    opts["limit"] = int(value)
                except ValueError:
                    return "--limit needs an integer"
            elif arg == "--max-minutes":
                try:
                    opts["max_minutes"] = float(value)
                except ValueError:
                    return "--max-minutes needs a number"
            elif arg == "--url":
                opts["url"] = value
            else:
                opts["dest"] = value
        else:
            return "unknown logs sessions argument: %s" % arg
        i += 1
    return opts


def _cmd_restore(args: list[str], out) -> int:
    target = None
    positional = []
    i = 0
    while i < len(args):
        if args[i] == "--to":
            if i + 1 >= len(args):
                print("--to needs a value", file=sys.stderr)
                return 2
            target = args[i + 1]
            i += 2
            continue
        positional.append(args[i])
        i += 1
    if len(positional) != 1:
        print("usage: logs sessions restore <session-id|unit|archive> [--to DIR]", file=sys.stderr)
        return 2
    dest = Path(load_config()["dest"])
    return restore(positional[0], target, dest / "state", out)


def _cmd_status(args: list[str], out) -> int:
    if args:
        print("usage: logs sessions status", file=sys.stderr)
        return 2
    dest = Path(load_config()["dest"])
    return status(dest / "state", out)


def _cmd_recompress(args: list[str], out) -> int:
    """``logs sessions recompress [--apply] [--limit N] [--tool NAME]... [--dest DIR]``."""
    apply = False
    limit = None
    max_minutes = None
    max_unit_mib = None
    tools: list[str] = []
    dest = None
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--apply":
            apply = True
        elif arg in ("--limit", "--tool", "--dest", "--max-minutes", "--max-unit-mib"):
            if i + 1 >= len(args):
                print("%s needs a value" % arg, file=sys.stderr)
                return 2
            value = args[i + 1]
            i += 1
            if arg == "--limit":
                try:
                    limit = int(value)
                except ValueError:
                    print("--limit needs an integer", file=sys.stderr)
                    return 2
            elif arg == "--max-minutes":
                try:
                    max_minutes = float(value)
                except ValueError:
                    print("--max-minutes needs a number", file=sys.stderr)
                    return 2
            elif arg == "--max-unit-mib":
                try:
                    max_unit_mib = float(value)
                except ValueError:
                    print("--max-unit-mib needs a number", file=sys.stderr)
                    return 2
            elif arg == "--tool":
                if value not in TOOLS:
                    print("--tool must be one of %s" % ", ".join(TOOLS), file=sys.stderr)
                    return 2
                tools.append(value)
            else:
                dest = value
        else:
            print("unknown logs sessions recompress argument: %s" % arg, file=sys.stderr)
            return 2
        i += 1
    state = Path(dest or load_config()["dest"]) / "state"
    return recompress(state, apply=apply, limit=limit, tools=tools or None, out=out,
                      max_minutes=max_minutes, max_unit_mib=max_unit_mib)


def _cmd_manifest(args: list[str], out) -> int:
    """``logs sessions manifest compact [--apply] [--older-than-days N] [--dest DIR]``."""
    if not args or args[0] != "compact":
        print("usage: logs sessions manifest compact [--apply] [--older-than-days N] [--dest DIR]", file=sys.stderr)
        return 2
    apply = False
    days = MANIFEST_KEEP_DAYS
    dest = None
    i = 1
    while i < len(args):
        arg = args[i]
        if arg == "--apply":
            apply = True
        elif arg in ("--older-than-days", "--dest"):
            if i + 1 >= len(args):
                print("%s needs a value" % arg, file=sys.stderr)
                return 2
            value = args[i + 1]
            i += 1
            if arg == "--older-than-days":
                try:
                    days = float(value)
                except ValueError:
                    print("--older-than-days needs a number", file=sys.stderr)
                    return 2
            else:
                dest = value
        else:
            print("unknown logs sessions manifest argument: %s" % arg, file=sys.stderr)
            return 2
        i += 1
    state = Path(dest or load_config()["dest"]) / "state"
    return compact_manifest(state, apply=apply, older_than_days=days, out=out)


def main(argv=None, out=None) -> int:
    out = out or sys.stdout
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == "restore":
        return _cmd_restore(args[1:], out)
    if args and args[0] == "status":
        return _cmd_status(args[1:], out)
    if args and args[0] == "recompress":
        return _cmd_recompress(args[1:], out)
    if args and args[0] == "manifest":
        return _cmd_manifest(args[1:], out)
    opts = parse_args(args)
    if isinstance(opts, str):
        print(opts, file=sys.stderr)
        return 2
    return run(opts, out=out)
