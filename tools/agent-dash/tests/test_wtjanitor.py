"""Worktree disk janitor: temp repos prove reaps, artifact deletes and every guard.

Each test builds throwaway git repos under a temp dir (never the live
checkout) and asserts what the janitor frees: merged lanes are reaped,
stale unmerged lanes lose only their regenerable folders, recent or busy
worktrees and git-tracked artifact names are kept, disk pressure lowers
the artifact age, and a dry-run deletes nothing.
"""
import contextlib
import io
import json
import os
import plistlib

os.environ["AGENT_DASH_IGNORE_LOCAL"] = "1"

import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from dash import worktrees, wtjanitor  # noqa: E402
import agent_dash  # noqa: E402
from test_worktrees import (  # noqa: E402
    add_worktree,
    commit_in,
    git,
    make_repo,
    merge_into_main,
)


def make_old_tree(path, hours=30.0):
    """Backdate every file and folder under ``path`` except .git."""
    stamp = time.time() - hours * 3600.0
    for root, dirs, files in os.walk(str(path)):
        if ".git" in dirs:
            dirs.remove(".git")
        for name in list(dirs) + list(files):
            target = os.path.join(root, name)
            if os.path.islink(target):
                continue
            try:
                os.utime(target, (stamp, stamp))
            except OSError:
                pass
    os.utime(str(path), (stamp, stamp))


def add_venv(path, name=".venv", size=8192):
    """Create a fake dependency checkout at ``path/name`` with one blob."""
    target = Path(path) / name
    (target / "lib").mkdir(parents=True, exist_ok=True)
    (target / "lib" / "blob.bin").write_bytes(b"x" * size)
    return target


def run_janitor(repo, *extra):
    """Run the janitor in-process. Returns exit code and captured stdout."""
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = wtjanitor.cmd_janitor(["--repo", str(repo), *extra])
    return code, out.getvalue()


def answer_field(text, key):
    """Value of one ``key=`` field on the ANSWER line."""
    for line in text.splitlines():
        if line.startswith("ANSWER:"):
            for token in line.split():
                if token.startswith(key + "="):
                    return token.split("=", 1)[1]
    return None


class JanitorTest(unittest.TestCase):
    def setUp(self):
        self.repos = []
        self.procs = []
        patcher = mock.patch.object(worktrees, "gh_pr_merged", return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        for proc in self.procs:
            try:
                proc.terminate()
            except OSError:
                pass
        for proc in self.procs:
            try:
                proc.wait(timeout=10)
            except (OSError, subprocess.TimeoutExpired):
                pass
        for repo in self.repos:
            subprocess.run(["rm", "-rf", str(repo)], check=False, timeout=60)
            sibling = repo.parent / (repo.name + "-wt")
            subprocess.run(["rm", "-rf", str(sibling)], check=False, timeout=60)

    def _repo(self):
        repo = make_repo()
        self.repos.append(repo)
        return repo

    def test_merged_old_worktree_is_reaped(self):
        """A merged, clean, old worktree goes with its branch."""
        repo = self._repo()
        path = add_worktree(repo, "wt", "lane-merged")
        commit_in(path, "lane.txt")
        merge_into_main(repo, "lane-merged")
        make_old_tree(path, 5)
        code, text = run_janitor(repo, "--apply")
        self.assertEqual(code, 0)
        self.assertFalse(Path(path).exists())
        self.assertEqual(git(repo, "branch", "--list", "lane-merged"), "")
        self.assertIn("reaped=", text)
        self.assertEqual(answer_field(text, "reaped"), "1")

    def test_unmerged_old_keeps_code_and_loses_venv(self):
        """An old unmerged lane keeps its commits and branch but loses .venv."""
        repo = self._repo()
        path = add_worktree(repo, "wt", "lane-open")
        commit_in(path, "lane.txt")
        venv = add_venv(path)
        make_old_tree(path, 30)
        code, text = run_janitor(repo, "--apply")
        self.assertEqual(code, 0)
        self.assertTrue(Path(path).exists())
        self.assertTrue((Path(path) / "lane.txt").exists())
        self.assertFalse(venv.exists())
        self.assertIn("deleted " + os.path.realpath(str(venv)), text)
        self.assertEqual(answer_field(text, "artifacts"), "1")
        self.assertNotEqual(git(repo, "branch", "--list", "lane-open"), "")
        self.assertNotEqual(answer_field(text, "freed_bytes"), "0")

    def test_report_separates_apparent_size_from_physical_reclaim(self):
        """A run that frees 1 GB of clones says how much the disk gave back."""
        repo = self._repo()
        path = add_worktree(repo, "wt", "lane-clones")
        commit_in(path, "lane.txt")
        add_venv(path)
        make_old_tree(path, 30)
        reads = iter([10_000_000_000, 10_400_000_000])
        with mock.patch.object(
            worktrees, "disk_free_bytes", side_effect=lambda _p: next(reads)
        ):
            code, text = run_janitor(repo, "--apply")
        self.assertEqual(code, 0)
        self.assertNotEqual(answer_field(text, "freed_bytes"), "0")
        self.assertEqual(answer_field(text, "disk_freed_bytes"), "400000000")
        self.assertIn("reclaimed on disk", text)

    def test_shared_blocks_are_called_out(self):
        """A big apparent total with a small disk delta names the sharing."""
        repo = self._repo()
        path = add_worktree(repo, "wt", "lane-shared")
        commit_in(path, "lane.txt")
        add_venv(path)
        make_old_tree(path, 30)
        reads = iter([10_000_000_000, 10_003_000_000])
        with mock.patch.object(
            wtjanitor, "dir_size_bytes", return_value=5 * 1024**3
        ):
            with mock.patch.object(
                worktrees, "disk_free_bytes", side_effect=lambda _p: next(reads)
            ):
                code, text = run_janitor(repo, "--apply")
        self.assertEqual(code, 0)
        self.assertIn("was never occupying the volume", text)

    def test_report_says_zero_when_a_clone_frees_nothing(self):
        """A 1 GB apparent removal that frees no disk space says 0 B."""
        repo = self._repo()
        path = add_worktree(repo, "wt", "lane-zero")
        commit_in(path, "lane.txt")
        add_venv(path)
        make_old_tree(path, 30)
        with mock.patch.object(worktrees, "disk_free_bytes", return_value=10_000_000_000):
            code, text = run_janitor(repo, "--apply")
        self.assertEqual(code, 0)
        self.assertEqual(answer_field(text, "disk_freed_bytes"), "0")
        self.assertIn("0 B reclaimed on disk", text)

    def test_dry_run_reports_no_physical_reclaim(self):
        """A dry run removes nothing, so it claims no disk reclaim."""
        repo = self._repo()
        path = add_worktree(repo, "wt", "lane-dry")
        commit_in(path, "lane.txt")
        add_venv(path)
        make_old_tree(path, 30)
        code, text = run_janitor(repo)
        self.assertEqual(code, 0)
        self.assertEqual(answer_field(text, "disk_freed_bytes"), "unknown")

    def test_recent_worktree_is_untouched(self):
        """A worktree with fresh source files keeps its artifacts."""
        repo = self._repo()
        path = add_worktree(repo, "wt", "lane-recent")
        venv = add_venv(path)
        code, text = run_janitor(repo, "--apply")
        self.assertEqual(code, 0)
        self.assertTrue(venv.exists())
        self.assertEqual(answer_field(text, "artifacts"), "0")

    def test_tracked_artifact_name_is_kept(self):
        """A .venv holding tracked files is never deleted."""
        repo = self._repo()
        path = add_worktree(repo, "wt", "lane-tracked")
        venv = Path(path) / ".venv"
        venv.mkdir()
        (venv / "pyvenv.cfg").write_text("tracked\n", encoding="utf-8")
        git(path, "add", ".venv/pyvenv.cfg")
        git(path, "commit", "-m", "track a venv file")
        make_old_tree(path, 30)
        code, text = run_janitor(repo, "--apply")
        self.assertEqual(code, 0)
        self.assertTrue((venv / "pyvenv.cfg").exists())
        self.assertEqual(answer_field(text, "artifacts"), "0")

    def test_dist_is_deleted_only_when_gitignored(self):
        """dist/build count as artifacts only once git ignores them."""
        repo = self._repo()
        path = add_worktree(repo, "wt", "lane-dist")
        dist = Path(path) / "dist"
        dist.mkdir()
        (dist / "app.js").write_text("built\n", encoding="utf-8")
        make_old_tree(path, 30)
        code, text = run_janitor(repo, "--apply")
        self.assertEqual(code, 0)
        self.assertTrue(dist.exists())
        (Path(path) / ".gitignore").write_text("dist/\n", encoding="utf-8")
        make_old_tree(path, 30)
        code, text = run_janitor(repo, "--apply")
        self.assertEqual(code, 0)
        self.assertFalse(dist.exists())
        self.assertEqual(answer_field(text, "artifacts"), "1")

    def test_pressure_mode_lowers_the_artifact_age(self):
        """Below the free-space threshold an 8h-old lane loses its venv."""
        repo = self._repo()
        path = add_worktree(repo, "wt", "lane-pressure")
        venv = add_venv(path)
        make_old_tree(path, 8)
        with mock.patch.object(wtjanitor, "disk_free_pct", return_value=50.0):
            code, text = run_janitor(repo, "--apply")
            self.assertEqual(code, 0)
            self.assertTrue(venv.exists())
            self.assertEqual(answer_field(text, "pressure"), "0")
            with mock.patch.object(wtjanitor, "disk_free_pct", return_value=5.0):
                code, text = run_janitor(repo, "--apply", "--pressure-pct", "12")
        self.assertEqual(code, 0)
        self.assertFalse(venv.exists())
        self.assertIn("disk pressure", text)
        self.assertEqual(answer_field(text, "pressure"), "1")
        self.assertEqual(answer_field(text, "artifact_age"), str(int(wtjanitor.DEFAULT_PRESSURE_AGE_S)) + "s")

    def test_kept_worktrees_are_counted_by_reason(self):
        repo = self._repo()
        for name, note in (("one", "a"), ("two", "b")):
            path = add_worktree(repo, name, "lane-" + name)
            (Path(path) / "note.md").write_text(note)
        top = worktrees.toplevel_of(repo)
        _, rows = worktrees.collect(top, 0.0, set(), time.time(), 0.0)
        labels = [wtjanitor.kept_label(row) for row in rows if row["decision"] == "keep"]
        self.assertEqual(labels.count("dirty worktree with uncommitted changes"), 2)
        self.assertEqual(wtjanitor.kept_label({"reason": "git status failed: x"}), "git status failed")

    def test_dry_run_deletes_nothing_and_reports_projection(self):
        """Without --apply the venv stays and the ANSWER line projects the bytes."""
        repo = self._repo()
        path = add_worktree(repo, "wt", "lane-dry")
        commit_in(path, "lane.txt")
        venv = add_venv(path)
        make_old_tree(path, 30)
        code, text = run_janitor(repo)
        self.assertEqual(code, 0)
        self.assertTrue(venv.exists())
        self.assertIn("would delete " + os.path.realpath(str(venv)), text)
        self.assertEqual(answer_field(text, "apply"), "0")
        self.assertEqual(answer_field(text, "artifacts"), "1")
        self.assertGreater(int(answer_field(text, "freed_bytes")), 0)

    def test_busy_worktree_keeps_its_artifacts(self):
        """A live process inside the worktree blocks the artifact delete."""
        repo = self._repo()
        path = add_worktree(repo, "wt", "lane-busy")
        commit_in(path, "lane.txt")
        venv = add_venv(path)
        make_old_tree(path, 30)
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            cwd=str(path),
        )
        self.procs.append(proc)
        time.sleep(1.0)
        self.assertIsNone(proc.poll())
        code, text = run_janitor(repo, "--apply")
        self.assertEqual(code, 0)
        self.assertTrue(venv.exists())
        self.assertEqual(answer_field(text, "artifacts"), "0")

    def test_branch_skip_protects_the_artifacts_too(self):
        """A branch-only --skip keeps the worktree and its .venv."""
        repo = self._repo()
        path = add_worktree(repo, "wt", "lane-skip")
        commit_in(path, "lane.txt")
        venv = add_venv(path)
        make_old_tree(path, 30)
        code, text = run_janitor(repo, "--apply", "--skip", "lane-skip")
        self.assertEqual(code, 0)
        self.assertTrue(Path(path).exists())
        self.assertTrue(venv.exists())
        self.assertEqual(answer_field(text, "artifacts"), "0")

    def test_activity_during_measurement_prevents_deletion(self):
        """A process that starts after the busy scan keeps the artifacts."""
        repo = self._repo()
        path = add_worktree(repo, "wt", "lane-race")
        commit_in(path, "lane.txt")
        venv = add_venv(path)
        make_old_tree(path, 30)
        real_measure = wtjanitor.measure_rows

        def measuring(rows, workers=4):
            proc = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                cwd=str(path),
            )
            self.procs.append(proc)
            time.sleep(1.0)
            self.assertIsNone(proc.poll())
            real_measure(rows, workers)

        with mock.patch.object(wtjanitor, "measure_rows", side_effect=measuring):
            code, text = run_janitor(repo, "--apply")
        self.assertEqual(code, 0)
        self.assertTrue(venv.exists())
        self.assertEqual(answer_field(text, "artifacts"), "0")
        self.assertIn("became busy", text)

    def test_source_scan_error_reads_as_unknown(self):
        """An unreadable subdirectory makes source_mtime unknown, so nothing goes."""
        repo = self._repo()
        path = add_worktree(repo, "wt", "lane-perm")
        commit_in(path, "lane.txt")
        sub = Path(path) / "sub"
        sub.mkdir()
        (sub / "file.txt").write_text("x", encoding="utf-8")
        venv = add_venv(path)
        make_old_tree(path, 30)
        real_scandir = os.scandir

        def fake_scandir(target):
            if os.path.realpath(str(target)) == os.path.realpath(str(sub)):
                raise PermissionError(13, "permission denied", str(target))
            return real_scandir(target)

        with mock.patch.object(wtjanitor.os, "scandir", side_effect=fake_scandir):
            self.assertIsNone(wtjanitor.source_mtime(path, time.monotonic() + 30.0))
            rows, note = wtjanitor.plan_artifacts(
                str(path), wtjanitor.DEFAULT_ARTIFACT_AGE_S, time.time(),
                time.monotonic() + 30.0, set(), "lane-perm",
            )
        self.assertEqual(rows, [])
        self.assertEqual(note, "source scan did not finish")
        self.assertTrue(venv.exists())

    def test_source_scan_deadline_overrun_reads_as_unknown(self):
        """An expired deadline keeps the worktree instead of reporting an old mtime."""
        repo = self._repo()
        path = add_worktree(repo, "wt", "lane-deadline")
        commit_in(path, "lane.txt")
        self.assertIsNone(wtjanitor.source_mtime(path, time.monotonic() - 1.0))

    def test_apply_cooldown_downgrades_a_second_apply_run(self):
        """--apply-cooldown runs dry after a recent apply and deletes after zero."""
        repo = self._repo()
        path = add_worktree(repo, "wt", "lane-cool")
        commit_in(path, "lane.txt")
        add_venv(path)
        make_old_tree(path, 30)
        state = Path(tempfile.mkdtemp(prefix="dash-janitor-cool-")) / "janitor_state.json"
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(state.parent)], check=False, timeout=60))
        code, text = run_janitor(repo, "--apply", "--state-file", str(state), "--apply-cooldown", "1h")
        self.assertEqual(code, 0)
        self.assertEqual(answer_field(text, "apply"), "1")
        venv = add_venv(path)
        make_old_tree(path, 30)
        code, text = run_janitor(repo, "--apply", "--state-file", str(state), "--apply-cooldown", "1h")
        self.assertEqual(code, 0)
        self.assertIn("apply cooldown", text)
        self.assertEqual(answer_field(text, "apply"), "0")
        self.assertTrue(venv.exists())
        code, text = run_janitor(repo, "--apply", "--state-file", str(state), "--apply-cooldown", "0s")
        self.assertEqual(code, 0)
        self.assertEqual(answer_field(text, "apply"), "1")
        self.assertFalse(venv.exists())

    def test_usage_and_wiring(self):
        """The janitor is reachable through agent_dash and refuses bad flags."""
        repo = self._repo()
        self.assertEqual(wtjanitor.cmd_janitor([]), 2)
        self.assertEqual(wtjanitor.cmd_janitor(["--repo", str(repo), "--artifact-age", "soon"]), 2)
        self.assertEqual(wtjanitor.cmd_janitor(["--repo", str(repo), "--pressure-pct", "101"]), 2)
        self.assertEqual(wtjanitor.cmd_janitor(["--repo", str(repo / "missing")]), 3)
        self.assertEqual(
            agent_dash.main(["worktrees", "janitor", "--repo", str(repo)]),
            0,
        )


class DiscoverJanitorTest(unittest.TestCase):
    """--discover finds main checkouts with linked worktrees to depth 2."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="dash-discover-"))
        self.gh_patch = mock.patch.object(worktrees, "gh_pr_merged", return_value=False)
        self.gh_patch.start()
        self.addCleanup(self.gh_patch.stop)
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(self.root)], check=False, timeout=60))
        self.addCleanup(worktrees._MERGED_HEADS.clear)

    def _repo_at(self, path):
        path.mkdir(parents=True, exist_ok=True)
        git(path, "init", "-b", "main")
        (path / "base.txt").write_text("base\n", encoding="utf-8")
        git(path, "add", ".")
        git(path, "commit", "-m", "base commit")
        git(path, "update-ref", "refs/remotes/origin/main", "HEAD")
        return path

    def _merged_lane(self, repo, branch="lane-x"):
        worktree = add_worktree(repo, "wt", branch)
        commit_in(worktree, "lane.txt")
        merge_into_main(repo, branch)
        make_old_tree(worktree, 30)
        return worktree

    def _run_discover(self, root, *extra):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = wtjanitor.cmd_janitor(["--discover", str(root), *extra])
        return code, out.getvalue()

    def test_discover_finds_repos_up_to_depth_two(self):
        repo_a = self._repo_at(self.root / "repo-a")
        self._merged_lane(repo_a, "lane-a")
        repo_b = self._repo_at(self.root / "group" / "repo-b")
        self._merged_lane(repo_b, "lane-b")
        self._repo_at(self.root / "repo-c")
        deep = self._repo_at(self.root / "group" / "deeper" / "repo-deep")
        self._merged_lane(deep, "lane-deep")
        (self.root / "notrepo").mkdir()
        found = wtjanitor.discover_repos([str(self.root)])
        self.assertEqual(found, sorted([os.path.realpath(str(repo_a)), os.path.realpath(str(repo_b))]))
        self.assertEqual(wtjanitor.discover_repos([str(repo_a)]), [os.path.realpath(str(repo_a))])
        self.assertEqual(
            wtjanitor.discover_repos([str(self.root), str(self.root), str(self.root / "missing")]),
            found,
        )

    def test_discover_sweeps_each_repo_with_the_same_flags(self):
        repo_a = self._repo_at(self.root / "repo-a")
        lane_a = self._merged_lane(repo_a, "lane-a")
        repo_b = self._repo_at(self.root / "group" / "repo-b")
        lane_b = self._merged_lane(repo_b, "lane-b")
        code, text = self._run_discover(self.root, "--apply", "--min-age", "2h")
        self.assertEqual(code, 0, text)
        self.assertFalse(lane_a.exists(), text)
        self.assertFalse(lane_b.exists(), text)
        self.assertEqual(text.count("ANSWER:"), 2, text)
        self.assertIn("== " + os.path.realpath(str(repo_a)), text)
        self.assertIn("== " + os.path.realpath(str(repo_b)), text)

    def test_discover_dry_run_removes_nothing(self):
        repo_a = self._repo_at(self.root / "repo-a")
        lane_a = self._merged_lane(repo_a, "lane-a")
        code, text = self._run_discover(self.root)
        self.assertEqual(code, 0, text)
        self.assertTrue(lane_a.is_dir())
        self.assertIn("would reap", text)

    def test_discover_json_wraps_each_repo_payload(self):
        repo_a = self._repo_at(self.root / "repo-a")
        self._merged_lane(repo_a, "lane-a")
        repo_b = self._repo_at(self.root / "group" / "repo-b")
        self._merged_lane(repo_b, "lane-b")
        code, text = self._run_discover(self.root, "--json")
        self.assertEqual(code, 0, text)
        payload = json.loads(text)
        self.assertEqual(len(payload["repos"]), 2)
        self.assertEqual(payload["counts"]["reaped"], 2)

    def test_repo_without_a_remote_or_gh_still_sweeps(self):
        repo_b = self._repo_at(self.root / "group" / "repo-b")
        self.assertEqual(git(repo_b, "remote"), "")
        lane_b = self._merged_lane(repo_b, "lane-b")
        real_run = subprocess.run

        def fake_run(args, **kwargs):
            if args and args[0] == "gh":
                raise OSError("gh unavailable")
            return real_run(args, **kwargs)

        self.gh_patch.stop()
        worktrees._MERGED_HEADS.clear()
        try:
            with mock.patch.object(worktrees.subprocess, "run", side_effect=fake_run):
                self.assertEqual(worktrees.merged_pr_heads(repo_b), frozenset())
                worktrees._MERGED_HEADS.clear()
                code, text = self._run_discover(self.root, "--apply")
        finally:
            self.gh_patch.start()
        self.assertEqual(code, 0, text)
        self.assertFalse(lane_b.exists(), text)

    def test_discover_missing_root_reports_none_found(self):
        code, text = self._run_discover(self.root / "missing")
        self.assertEqual(code, 0, text)
        self.assertIn("no repositories with linked worktrees", text)

    def test_plist_template_uses_hourly_discovery(self):
        """The launchd template sweeps by discovery hourly, not a repo loop."""
        plist_path = Path(__file__).resolve().parents[1] / "launchd" / "com.agent-dash.wtreap.plist"
        with open(plist_path, "rb") as handle:
            plist = plistlib.load(handle)
        self.assertEqual(plist["StartInterval"], 3600)
        arguments = " ".join(plist["ProgramArguments"])
        self.assertIn("--discover __HOME__/Documents/projects", arguments)
        self.assertIn("--min-age 2h", arguments)
        self.assertIn("--purge-age 2h", arguments)
        self.assertIn("--apply-cooldown 45m", arguments)
        self.assertIn("--unmarked-age 24h", arguments)
        self.assertNotIn("__REPOS__", arguments)


class MaintenanceTest(unittest.TestCase):
    def setUp(self):
        self.state = Path(tempfile.mkdtemp(prefix="dash-janitor-state-")) / "janitor_state.json"
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(self.state.parent)], check=False, timeout=60))

    def _fake(self):
        calls = []

        def fake_run(args, **kwargs):
            calls.append(list(args))
            return subprocess.CompletedProcess(args=args, returncode=0, stdout="cleaned", stderr="")

        return calls, fake_run

    def test_daily_maintenance_runs_once_per_day(self):
        """uv runs at most once per 24h, tracked in the state file."""
        calls, fake_run = self._fake()
        base = time.time()
        with mock.patch.object(wtjanitor.shutil, "which", side_effect=lambda name: "/usr/bin/" + name), \
                mock.patch.object(wtjanitor.subprocess, "run", side_effect=fake_run):
            first = wtjanitor.run_maintenance(self.state, True, now=base)
            second = wtjanitor.run_maintenance(self.state, True, now=base + 3600.0)
            third = wtjanitor.run_maintenance(self.state, True, now=base + 25 * 3600.0)
        self.assertEqual([row["decision"] for row in first], ["run"])
        self.assertEqual([row["decision"] for row in second], ["skip"])
        self.assertEqual([row["decision"] for row in third], ["run"])
        uv_calls = [call for call in calls if call == ["uv", "cache", "prune"]]
        self.assertEqual(len(uv_calls), 2)

    def test_dry_run_plans_without_running(self):
        """Without --apply nothing runs and nothing is recorded."""
        calls, fake_run = self._fake()
        with mock.patch.object(wtjanitor.shutil, "which", side_effect=lambda name: "/usr/bin/" + name), \
                mock.patch.object(wtjanitor.subprocess, "run", side_effect=fake_run):
            rows = wtjanitor.run_maintenance(self.state, False, now=time.time())
        self.assertEqual([row["decision"] for row in rows], ["run"])
        self.assertIn("would run", rows[0]["reason"])
        self.assertEqual(calls, [])
        self.assertFalse(self.state.exists())

if __name__ == "__main__":
    unittest.main()
