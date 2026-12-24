# Native agent-session archive

`agent_dash.py logs sessions` keeps the native session history of every
coding agent on the laptop in two places: a **lossless** `tar.zst` copy
under a destination folder, and searchable transcript rows in the loopback
VictoriaLogs store. After a longer idle window it deletes the original once
the archive has been re-verified, and any unit can be restored
byte-for-byte.

This is the companion to [log archive](log-archive.md). That one handles
agent-dash's own run streams and strips base64 images; this one handles the
agents' private session stores and strips nothing. The two share the
manifest/lock conventions, the `lsof` liveness probe and the zstd helpers
from `dash/logarchive.py`, but not the base64 filter.

## Pieces

| Piece | Where | What |
|---|---|---|
| Archive pass | `dash/sessionarchive.py` | Unit discovery, `tar.zst` packing, ingestion, reclaim, restore, census. |
| CLI | `agent_dash.py logs sessions` | `--apply`, `--no-reclaim`, `--scheduled`, `--tool`, `--limit`, `--max-minutes`, `--url`, `--dest`; plus `restore`, `status`, `recompress` and `manifest compact`. |
| Store client | `dash/vlogs.py` | `make_row(..., extra=...)` adds the native fields; redaction and truncation apply as before. |
| Store service | `scripts/vlogs_install.sh` | `VLOGS_DATA` feeds `-storageDataPath`; `VLOGS_MIN_FREE` (default 20GiB) feeds `-storage.minFreeDiskSpaceBytes`, so a full disk makes the store read-only and loud instead of evicting history. |
| Store rebuild | `dash/storebuild.py` | `logs rebuild-store` re-ingests both archives into a scratch store and verifies it; `logs cutover-store` swaps it in. See [store rebuild](store-rebuild.md). |
| Schedule | `scripts/session_archive_install.sh` | launchd agent `com.agent-dash.session-archive`, hourly, `ProcessType=Background`, `Nice=10`, under `taskpolicy -b` and `memcap.sh 4096`, running the deployed release (`~/.local/share/agent-dash/releases/CURRENT/tools/agent-dash`). The plist runs `agent_dash.py logs scheduled --apply`, which runs this pass and then the storage budget in one process, so both get the same taskpolicy, memcap and LowPriorityIO. |

## Config

`log_archive.sessions` in the agent-dash local config (`<state>/config.local.json`,
git-ignored), the same file `logarchive` reads `log_archive.roots` from:

```json
{"log_archive": {"sessions": {
  "dest": "~/.local/share/agent-sessions",
  "min_idle_hours": 6,
  "reclaim_days": 14,
  "reclaim_days_by_tool": {},
  "max_minutes": 90,
  "tools": null
}}}
```

All keys are optional; the values above are the defaults. `tools: null`
means every registered tool; a list narrows it (`["pi", "claude"]`).
`SESSION_ARCHIVE_DEST` overrides `dest`, and `--dest` overrides both (used
by tests and by a read-only census that must not create the real folder).

### macOS privacy (TCC): keep the dest and the code out of ~/Documents

A process started by launchd inherits no TCC ("privacy") grant. Reading
anything under `~/Documents`, `~/Desktop`, `~/Downloads` or
`~/Library/Mobile Documents` answers `EPERM` instead of prompting the user,
so a job pointed there hangs on its first read. That is exactly what broke
the first install: the plist ran `~/.claude/tools/agent-dash/agent_dash.py`
and `~/.claude/scripts/memcap.sh`, both symlinks into a checkout under
`~/Documents`, and its dest was `~/Documents/data/agent-sessions`.

So the real dest is `~/.local/share/agent-sessions` (a real directory, not
a symlink), the job runs the deployed release under
`~/.local/share/agent-dash/releases/CURRENT`, and
`~/Documents/data/agent-sessions` is only a browsing symlink to the real
dest. The installer resolves every path and refuses (exit 2) a code dir,
`memcap.sh` or dest whose realpath is inside a TCC-protected folder; a
symlink that points out of `~/Documents` is fine, because the realpath is
what launchd will read.

A `--scheduled` run also proves its access before doing any work: it
creates and removes a probe file in `<dest>/state/` and reads one tool
root. On `EPERM`/`EACCES` it prints one line and exits `6` instead of
waiting:

```
ERROR: no access to <path> (macOS privacy: launchd jobs cannot read ~/Documents; move the dest/code, see docs)
```

### Manifest paths are relative to the dest

Each record stores `archive_rel` (and a per-sequence `rel` in `archives`),
resolved against the *current* dest at read time, so moving the data and
changing `dest` keeps every record working without rewriting the manifest.
An older record that only carries an absolute `archive` path is used while
that path exists; once it is gone, the tail from its `archive/` (or
`state/trash/`) marker is resolved against the current dest. Nothing else
is guessed.

## Retention policy

Nothing this job writes is ever deleted for age or space:

- **Archives are kept forever.** `<dest>/archive/**/*.tar.zst` is never
  pruned by the pass, by `--scheduled`, or by the installer.
- **The store is a 90-day search index.** The archives above keep every row
  forever; the VictoriaLogs store keeps the last 90 days
  (`-retentionPeriod=90d`, owner decision 2026-11-21) and older months are
  re-loaded on demand with `logs rebuild-store`. It has no disk-usage cap: the installer writes no
  `-retention.maxDiskSpaceUsageBytes` (or `maxDiskUsagePercent`) line, so
  the store never evicts a partition to stay under a disk budget. Instead
  it runs with `-storage.minFreeDiskSpaceBytes=20GiB`: below that floor it
  refuses writes and logs loudly, and the owner frees space. An older
  plist's cap line is dropped on the next install.
- **Only original session files are reclaimed**, and only after
  `reclaim_days` of idleness and a full re-verify (see step 7 below).
  `--no-reclaim` disables even that.

## Layout

```
<dest>/                          mode 0700, holds .metadata_never_index
  archive/<tool>/<unit>.<seq>.tar.zst
  state/manifest.jsonl           append-only; last record per unit wins
  state/manifest-segments/*.jsonl.zst   rolled-off records (see below)
  state/archive.lock
  state/trash/<uid-safe>/<rel>   only during a reclaim (see the journal)
  state/last_success.json
  state/disk_warning.json        only while a scheduled run saw < 30 GB free
```

`<dest>` defaults to `~/.local/share/agent-sessions`;
`~/Documents/data/agent-sessions` is a symlink to it for browsing, never a
dest the job writes through (see *macOS privacy* above).

The unit path is the unit's path relative to the tool root, so a Claude
Code session archives to
`archive/claude/<proj>/<uuid>.0.tar.zst` and a Codex rollout to
`archive/codex/sessions/2026/11/03/rollout-....jsonl.0.tar.zst`. The tar
holds members relative to the unit's **parent** dir, so extract restores the
same names.

### Archive versioning

A pack **never replaces** an existing archive file. The sequence starts at
`0` and the next free number is used, so a later partial or changed pack
can never destroy an earlier complete archive. A retry
of unchanged content reuses the archive its failed attempt packed, and after
three failures it is tried once a day. The manifest record lists
every archive for the unit under `archives` (`seq`, `path`, `bytes`,
`members`); the newest verified one is current (`archive`, `archive_bytes`,
`members`). Old versions are kept forever, like every other archive.

`.metadata_never_index` stops Spotlight from indexing the archive.

### Compression level

New units are written with `zstd -19 --long=31 -T2`. A unit is written once
and read rarely, so the CPU is spent once and the bytes are saved for the
life of the archive. `--long=31` needs a 2 GiB window to decompress, so
every reader passes it (`zstd -dc --long=31`); a frame written with a long
window is not readable by a decoder that caps the window lower.

Units written before this change are at `-12 --long=27`. `logs sessions
recompress` upgrades them one at a time: it decompresses the old frame,
recompresses the stream to `-19 --long=31` beside it, decompresses the new
frame and compares the sha256 and length of the two decompressed streams,
and only then replaces the old file (`os.replace`, atomic on the same
filesystem) and appends a manifest record with the new `archive_bytes`,
`zstd_level` and `zstd_long`. A unit already at the current level is
skipped, so a second run is a no-op. Dry run unless `--apply`; a dry run
does the same work and deletes the temp file, so the reported saving is
measured, not estimated. The default sample is the 20 largest units.

### Manifest compaction

`state/manifest.jsonl` is append-only and grows with every pack, reclaim and
restore. `logs sessions manifest compact` rolls the records older than
`--older-than-days` (default 7) into
`state/manifest-segments/seg-<newest-ts-ms>-<seq>.jsonl.zst` and rewrites
the plain file with the live tail. It is lossless: every line is moved byte
for byte, never re-serialized, and a line whose `ts` cannot be read stays in
the plain file. The segment is verified (decompressed sha256 equals the
sha256 of the moved lines) before the plain file is replaced, and the plain
file is replaced atomically. `Manifest` reads the segments first, oldest
first, then the plain file, so "last record wins" is unchanged and
`status`, `restore` and `verify` read a compacted manifest exactly as they
read a plain one. It takes `archive.lock`, so it never races a pack. Dry
run unless `--apply`.

## Units per tool

| tool | root | unit | rows from |
|---|---|---|---|
| claude | `~/.claude/projects` | `<proj>/<uuid>.jsonl` plus sibling dir `<proj>/<uuid>/` (`subagents/`, `tool-results/`) | the `.jsonl` and `<uuid>/subagents/*.jsonl` |
| codex | `~/.codex` | exactly `sessions/YYYY/MM/DD/rollout-*.jsonl`, the same with `.zst`, and `archived_sessions/rollout-*.jsonl.zst` (no recursion under `archived_sessions`) | that file (`.zst` decompressed while reading; line counts come from the decompressed stream) |
| grok | `~/.grok/sessions` | each dir `<enc-cwd>/<id>/` | `*.jsonl` lines; `*.log` lines as text rows `type=log` |
| cursor | `~/.cursor` | each dir `chats/<ws>/<id>/` and each dir `projects/<proj>/` | chats: `store.db` via `sqlite3` read-only after copying db+wal+shm to a temp dir; projects: `*.jsonl` and `*.log` lines |
| commandcode | `~/.commandcode/projects` | files grouped by session stem `<proj>/<uuid>.*` | `*.jsonl` |
| pi | `~/.pi/agent/sessions` | each `<proj>/<file>.jsonl` | that file |
| muse | `~/.local/share/muse/sessions` | each dir `YYYY/MM/DD/<id>/` | `session.jsonl` only |

A root that does not exist is reported `absent` and skipped.

### Never touched

- muse `.msp-view-*`, `session-index.db`, `local-tracing`
- `~/.grok/worktrees`, `~/.grok/sessions/session_search.sqlite`
- `~/.codex/*.sqlite`
- `~/.claude/projects/*/<uuid>/memory/`
- any file in a tool root that is not part of a unit above
- symlinks (never followed, never packed)

### Live append-only histories (ingest only)

These are ingested but never packed or reclaimed:
`~/.claude/history.jsonl`, `~/.codex/history.jsonl`,
`~/.commandcode/history.jsonl`, `~/.grok/sessions/*/prompt_history.jsonl`.
Each keeps a stored byte offset and the sha256 of its first `min(size,
4096)` bytes; a shrink or a prefix-hash change restarts from offset 0 with
`rev+1`.

## Row shape

Each row is built with `vlogs.make_row(..., extra=...)`, so redaction and
the 1.8 MiB text cap apply. Per row:

| field | value |
|---|---|
| `_time` | the line's own time field, else the file mtime |
| `_msg` | the original line, lossless (text; for cursor, the decoded JSON) |
| `ws` | `native/<tool>` |
| `label` | the session id |
| `kind` | `native` |
| `type` | the line's type (`role`/`type`/`method`/`record_type`); `raw` if unparseable |
| `tool`, `session`, `project`, `model`, `subtype` | extracted per tool; empty fields omitted |
| `unit` | `<tool>/<unit path>` (relative to the tool root) |
| `member` | the file inside the unit |
| `rev` | starts `"0"`, bumped when a member is rewritten |
| `line` | 1-based line number within the member (for live histories, the line number in the file for that rev) |
| `truncated` | `"1"` only when a line exceeded the text cap (see below) |

### Ingest is at-least-once

Every row carries `unit`, `member`, `rev` and `line`. Verification is
`count_uniq(member, line)` over `unit:=<uid> rev:=<rev>` equals the expected
line count, so a resend after a crash stores duplicate rows that are
harmless and invisible to verification. On restart after a crash, a
transient mismatch or an `error` record, the pass does not compare raw
counts to the manifest: it resends from the last line the manifest
confirmed (or from line 1 of that rev) and verifies with `count_uniq`.
Error records keep the previous confirmed members and totals, so the next
run resumes. A rewrite bumps `rev`; verification and append planning use
only the current rev, so rows kept from an older rev never block growth.

Dedupe for analytics:

```logsql
unit:="<uid>" | uniq by (unit, member, rev, line)
```

A line longer than 64 MiB without a newline is emitted once with the first
`MAX_MSG_BYTES` bytes and `truncated=1`; the rest is discarded while
streaming, so RSS stays bounded.

Streams are keyed by `ws,label`, so each session is its own stream.

## The pass, per unit (`--apply`)

1. **eligible** when the newest member mtime is at least `min_idle_hours`
   old and no member has an open handle (`logarchive.open_paths`). A unit
   never becomes eligible while open.
2. **skip** when the manifest already has a `reclaimed` record whose
   fingerprint (sorted `(rel, size, mtime_ns)` per member) matches, or an
   `archived` record with a matching fingerprint and reclaim is not due.
3. **pack**: stream a PAX tar of the members into `zstd -12 --long=27 -T2`,
   hashing each member while reading (bounded RSS, 500 MB members
   included).
4. **verify**: stream the copy back through `tarfile` and compare every
   member's sha256 and size; then atomic rename to the final path.
5. **ingest**: base64 images are replaced by a marker before the row is
   built (the tar keeps the original bytes) and the row carries
   `path`/`label` only. If `count_uniq(member, line)` for the current rev
   already equals the expected count, send nothing. Otherwise send from the
   last confirmed line when a member's old bytes are a prefix of the new
   file (append growth); if the old bytes are not a prefix (rewrite), bump
   `rev` and resend every member. Then `flush()` and verify with
   `count_uniq`.
   The pass batches this: up to `BATCH_UNITS` units (or 64 MiB of raw
   bytes) are posted with no flush, one `flush()` covers the batch, and
   then each unit is verified and recorded on its own, so a flush per
   unit no longer makes VictoriaLogs seal and merge a part per unit.
   Any mismatch is `status: error` naming the unit, keeping the previous
   confirmed members; the pass continues and the batch's other units are
   still archived and reclaimed.
6. **record** `archived` with each member's `rel`, `size`, `mtime_ns`,
   `sha256`, `lines`, `rev`, the archive path and byte counts, the
   `archives` list, and the `stripped_bytes`/`stripped_rows` the base64
   filter removed.
7. **reclaim** (unless `--no-reclaim`) is a journaled two-phase move, never
   a straight unlink. Preconditions, all of them, else keep and record why:
   status `archived`; fingerprint unchanged; idle at least `reclaim_days`
   (per-tool override applies); no open handle; the store is reachable and
   the unit's ingest verified; the current archive exists, its size equals
   the recorded `archive_bytes`, and `verify_archive` passes against the
   recorded members; the delete guard passes (every path inside the tool
   root, none under the archive dest); and the member and trash dir are on
   the same device. Then:
   1. write manifest status `reclaiming` (with the archive seq and member
      list) **before** touching files;
   2. `os.rename` each member into `state/trash/<uid-safe>/<rel>`;
   3. re-hash every file now in trash against the manifest sha256 — any
      mismatch moves every trashed file back (refusing to overwrite a path
      that now exists, leaving it in trash and recording `error` with both
      paths) and records `archived`;
   4. all match: delete that unit's trash dir, then remove now-empty parent
      dirs of the members only (bottom-up, stopping at the unit dir / tool
      root, never walking siblings, never touching excluded subtrees such
      as Claude `memory/`), and record `reclaimed`.

   Recovery runs at the start of every `--apply`: for any unit whose latest
   status is `reclaiming`, or any leftover `state/trash/*`, if the trash
   hashes match the manifest and the archive verifies, step 4 is finished;
   otherwise the files are moved back. A unit in `reclaiming` is never
   re-packed. The trash dir is the only place under dest the code deletes
   from; the dest/root guard still covers every other path.

Exit codes: `0` ok, `1` failures or an empty dry run on real input, `2` bad
options, `3` another run holds the lock, `5` store unreachable (only for
`--apply`; the dry run works without the store), `6` a `--scheduled` run
cannot read its code roots or write its dest (macOS privacy, see above).

## Modes

`logs sessions` (default) is a **read-only census**: per tool it prints
units, raw bytes, eligible to archive, already archived, eligible to
reclaim (and bytes), absent roots, and the out-of-scope sizes (muse views,
grok worktrees). It measures a projected archive size by compressing the
first 3 eligible units per tool into a temp dir, then deletes it. A dry run
that plans zero actions on real, non-archived input exits 1.

`--scheduled` first proves its access (see *macOS privacy* above) and exits
`6` when it cannot. It then exits `0` immediately with a reason when any of
these hold:
`last_success.json` is under 20 h old, `memory_pressure` reports under 30 %
free, or `pmset -g batt` says `Battery Power`. When the dest volume has
less than 30 GB free it prints a `WARNING` line and records
`state/disk_warning.json` (shown by `status`), but still runs: archiving
frees space. `last_success.json` is
written only when a run finished with no error and did not stop on the time
budget (a budget stop leaves it unset so the next hourly tick continues the
backlog).

## LogsQL examples

```logsql
# every row of one session
label:="<session-id>"

# pi tool errors in the last day
ws:="native/pi" type:="error" _time:1d

# rows per tool and type over a week
_time:7d | stats by (tool, type) count() rows

# one unit's rows
unit:="claude/-Users-me-projects/1234-uuid" | stats count() n

# model usage by tool
model:* | stats by (tool, model) count() rows

# raw lines that did not parse
type:="raw" | stats by (tool) count() rows
```

## Restore

```sh
# by session id, unit path, or archive path
python3 ~/.claude/tools/agent-dash/agent_dash.py logs sessions restore <session-id>
python3 ~/.claude/tools/agent-dash/agent_dash.py logs sessions restore \
  pi/--Users-me-proj--/2026-11-03T18-25-46-002Z_01a1a2a8.jsonl
python3 ~/.claude/tools/agent-dash/agent_dash.py logs sessions restore \
  ~/.local/share/agent-sessions/archive/pi/....tar.zst --to /tmp/restore
```

It extracts to a temporary dir under the target's parent, accepts only
regular-file entries whose names are relative, contain no `..`, and are
listed in the manifest (symlinks, hardlinks and devices are rejected),
verifies every manifest member is present with matching sha256 and size,
then refuses (exit 2) if any final path already exists, and only then
renames into place. Any failure leaves the target untouched. The record
becomes `restored`; the next pass sees a matching fingerprint and does
nothing.

Read an archive by hand:

```sh
zstd -dc <dest>/archive/<tool>/<unit>.tar.zst | tar -tvf -
```

## Operate

```sh
# install / update the hourly agent (idempotent)
sh tools/agent-dash/scripts/session_archive_install.sh

# what the agent runs: sessions, then the storage budget, in one process
python3 ~/.claude/tools/agent-dash/agent_dash.py logs scheduled --apply

# census only (reads, writes nothing)
python3 ~/.claude/tools/agent-dash/agent_dash.py logs sessions

# one tool, 20 units, a 10-minute budget
python3 ~/.claude/tools/agent-dash/agent_dash.py logs sessions --apply \
  --tool pi --limit 20 --max-minutes 10

# archive without deleting originals
python3 ~/.claude/tools/agent-dash/agent_dash.py logs sessions --apply --no-reclaim

# status: per-tool counts (archived, reclaimed, restored, reclaiming, error),
# archive bytes, reclaimed bytes, trash size, last success and last errors
python3 ~/.claude/tools/agent-dash/agent_dash.py logs sessions status

# upgrade the 20 largest units to -19 --long=31 (dry run; --apply to keep)
python3 ~/.claude/tools/agent-dash/agent_dash.py logs sessions recompress

# roll manifest records older than 7 days into a zstd segment (dry run)
python3 ~/.claude/tools/agent-dash/agent_dash.py logs sessions manifest compact

# uninstall the schedule (keeps archives and state)
sh tools/agent-dash/scripts/session_archive_install.sh --uninstall
```

## Out of scope

- No network: the store is loopback only; the archive folder is local.
- No encryption, no compression of the store's row text beyond redaction
  and truncation.
- Not touched by this job: muse `.msp-view-*`/`session-index.db`/
  `local-tracing`, grok `worktrees` and `session_search.sqlite`, codex
  `*.sqlite`, Claude Code `memory/` dirs, symlinks, and any file in a tool
  root that is not part of a unit.
- No dashboard page. The rows are searchable with LogsQL; the archive is a
  directory tree.
