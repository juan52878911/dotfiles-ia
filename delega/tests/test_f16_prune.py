"""F16: closing R11's important and minor findings in `delega prune`. One test per finding, each fails
without its fix. Same harness as test_g3_prune: real git repos (GitHub = a local bare), the fake ssh for
the far node, fake docker/gh in PATH."""
import contextlib
import io
import os
import sqlite3
import sys
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "src"))

from test_g3_prune import DAY, PruneCase, git  # noqa: E402
from delega import audit, prune, queue  # noqa: E402


class FastForwardTest(PruneCase):
    """A fast-forward merge leaves no merge commit: the clock starts when delega first sees it merged,
    not at the (old) date of the branch's commit."""

    def test_ff_merge_counts_from_when_delega_saw_it(self):
        old = str(int(time.time()) - 30 * DAY)
        with mock.patch.dict(os.environ, GIT_AUTHOR_DATE=old, GIT_COMMITTER_DATE=old):
            sha = self.branch("claude/ff")
        git(self.clone, "push", "-q", "origin", f"{sha}:refs/heads/main")          # fast-forward
        git(self.clone, "fetch", "-q", "origin")
        self.task("ff", "claude/ff", "bloqueada")
        d = self.decision(self.run_prune(), "claude/ff")
        self.assertTrue(d["fusionada"])
        self.assertEqual(d["accion"], "queda", "a 30-day-old commit fast-forwarded today went at once")
        self.assertEqual(self.everywhere("claude/ff"), [True] * 4)
        self.run_prune(days=3)
        self.assertEqual(self.everywhere("claude/ff"), [True] * 4)
        self.run_prune(days=8)                                                      # 8 days after first sight
        self.assertEqual(self.everywhere("claude/ff"), [False] * 4, self.err)


class DeletedRecordTest(PruneCase):
    """`donde` of prune.rama is the plan; a second event, prune.borrada, says where it really went."""

    def test_borrada_lists_only_the_sites_where_it_went_and_restore_uses_it(self):
        sha = self.branch("claude/t1", merged=True)
        self.task("t1", "claude/t1", "hecha")
        wt = os.path.join(self.root, "wt")
        git(self.clone, "worktree", "add", "-q", wt, "claude/t1")
        with open(os.path.join(wt, "sin-commit"), "w") as f:
            f.write("x")
        rep = self.run_prune(days=8)
        self.assertEqual(self.everywhere("claude/t1"), [False, False, False, True])
        ev = self.events("prune.borrada")
        self.assertEqual(len(ev), 1, "no prune.borrada event")
        gone = ev[0]["datos"]["borrada_en"]
        self.assertEqual(ev[0]["datos"]["sha"], sha)
        self.assertIn("github", gone)
        self.assertFalse([w for w in gone if w.startswith("clone:")], gone)
        self.assertEqual(self.decision(rep, "claude/t1")["donde"], gone)
        out, err = io.StringIO(), io.StringIO()
        self.assertEqual(prune.restore(self.cfg, self.client(), "claude/t1", out=out, err=err), 0, err.getvalue())
        self.assertEqual(err.getvalue(), "", "restore tried a site the branch never left")
        self.assertEqual(self.everywhere("claude/t1"), [True] * 4)


class LeaseTest(PruneCase):
    """daemon_cycle claims the lease at the start; the launch round can outlast it, or a promotion can
    fence this owner (old epoch, rc 9). The lease is checked again right before the prune pass."""

    def _cycle_with(self, during_round):
        c = queue.MemClient(self.cfg, "acme", "box:tick")

        def launch_round(*a, **k):
            conn = sqlite3.connect(self.db)
            try:
                during_round(conn)
                conn.commit()
            finally:
                conn.close()
            return 0

        with mock.patch.object(prune, "daemon_pass") as dp, mock.patch.object(queue, "launch_round", launch_round), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            queue.daemon_cycle(self.cfg, c)
        return dp

    def test_no_pass_when_the_lease_was_taken_during_the_round(self):
        dp = self._cycle_with(lambda conn: conn.execute(
            "UPDATE leases SET dueno = 'otro:tick', vence_en = ?", (time.time() + 3600,)))
        self.assertEqual(dp.call_count, 0)

    def test_no_pass_with_an_old_epoch(self):
        dp = self._cycle_with(lambda conn: conn.execute(
            "INSERT INTO meta (clave, valor) VALUES ('epoca', '2') "
            "ON CONFLICT(clave) DO UPDATE SET valor = excluded.valor"))
        self.assertEqual(dp.call_count, 0)

    def test_pass_while_the_lease_is_held(self):
        dp = self._cycle_with(lambda conn: None)
        self.assertEqual(dp.call_count, 1)


class RestoreTest(PruneCase):
    def test_restore_recreates_it_on_github(self):
        sha = self.branch("claude/t1", merged=True)
        self.task("t1", "claude/t1", "hecha")
        self.run_prune(days=8)
        self.assertEqual(self.everywhere("claude/t1"), [False] * 4)
        out, err = io.StringIO(), io.StringIO()
        self.assertEqual(prune.restore(self.cfg, self.client(), "claude/t1", out=out, err=err), 0, err.getvalue())
        self.assertEqual(self.everywhere("claude/t1"), [True] * 4)
        self.assertEqual(git(self.gh, "rev-parse", "refs/heads/claude/t1"), sha)

    def test_restore_takes_the_latest_record_by_ts(self):
        sha = self.branch("claude/t1", merged=True)
        self.task("t1", "claude/t1", "hecha")
        self.run_prune(days=8)                          # the record (memory) has `sha`
        old = git(self.clone, "rev-parse", "origin/main~1")
        with open(audit.path(self.cfg), "a") as f:      # an older record of the same branch, read last
            f.write('{"ts": "2020-01-01T00:00:00", "event": "prune.rama", "repo": "api", "rama": "claude/t1", '
                    f'"sha": "{old}", "donde": ["bare:far"]}}\n')
        out, err = io.StringIO(), io.StringIO()
        self.assertEqual(prune.restore(self.cfg, self.client(), "claude/t1", out=out, err=err), 0, err.getvalue())
        self.assertEqual(git(self.bare_far, "rev-parse", "refs/heads/claude/t1"), sha)


class IntoTest(PruneCase):
    """A job's BASE may be the sha it started from: never a destination branch."""
    MEMORY = False

    def _job(self, rama):
        base = git(self.clone, "rev-parse", "origin/main")
        sha = self.branch(rama, merged=True)
        git(self.clone, "fetch", "-q", "origin")
        self.job("20261101-000000-7777", NODE="far", REPO="api", REPO_DIR=self.clone, END=int(time.time()),
                 BRANCH=rama, FETCHED=sha, BASE=base, PROFILE="acme")

    def test_base_sha_is_not_the_destination(self):
        self._job("delega/20261101-000000-7777")
        d = self.decision(self.run_prune(yes=False, days=8, client=None), "delega/20261101-000000-7777")
        self.assertTrue(d["fusionada"], "merged into the default branch, but `into` was the BASE sha")

    def test_unknown_destination_is_not_merged(self):
        self._job("delega/20261101-000000-7777")
        git(self.clone, "remote", "set-head", "origin", "-d")       # no origin/HEAD: the destination is unknown
        d = self.decision(self.run_prune(yes=False, days=8, client=None), "delega/20261101-000000-7777")
        self.assertFalse(d["fusionada"])


class IgnoredFilesTest(PruneCase):
    def test_worktree_with_ignored_files_is_kept_with_a_warning(self):
        self.branch("claude/t1", merged=True)
        self.task("t1", "claude/t1", "hecha")
        wt = os.path.join(self.root, "wt")
        git(self.clone, "worktree", "add", "-q", wt, "claude/t1")
        with open(os.path.join(self.clone, ".git", "info", "exclude"), "a") as f:
            f.write("*.env\n")
        with open(os.path.join(wt, "secreto.env"), "w") as f:
            f.write("TOKEN=inventado\n")
        rep = self.run_prune(days=8)
        self.assertTrue(os.path.isfile(os.path.join(wt, "secreto.env")), "the ignored file was deleted")
        self.assertEqual(self.everywhere("claude/t1"), [False, False, False, True])
        self.assertTrue(any(wt in w for w in rep["avisos"]))


class GhRepoTest(PruneCase):
    """gh is told the repo (-R); the fake fails when it is missing or not the expected one."""

    def test_gh_gets_the_repo_of_the_branch(self):
        self.branch("claude/t1", merged=True)
        self.task("t1", "claude/t1", "hecha")
        self.run_prune(days=8)
        self.assertEqual(self.everywhere("claude/t1"), [False] * 4, self.err)

    def test_a_wrong_repo_keeps_it_on_github(self):
        os.environ["FAKE_GH_REPO"] = "acme/otro"
        self.branch("claude/t1", merged=True)
        self.task("t1", "claude/t1", "hecha")
        rep = self.run_prune(days=8)
        self.assertEqual(self.everywhere("claude/t1"), [True, False, False, False])
        self.assertTrue(rep["avisos"])


class ComposeByIdTest(PruneCase):
    """A shared compose project: the ended job's containers and their own volumes go by id."""
    A = "20261101-000000-aaaa"

    def test_shared_project_removes_only_the_jobs_containers_and_volumes(self):
        chan = f"delega/jobs/{self.A}"
        self.job(self.A, NODE="far", CHANNEL=chan, END=int(time.time()) - 3600, PROFILE="acme")
        self.containers(
            {"id": "a1", "project": "api", "wd": os.path.join(self.nodehome, chan, "wt"), "state": "running",
             "restart": "unless-stopped", "volumes": ["api_a", "api_comun"]},
            {"id": "u1", "project": "api", "wd": os.path.join(self.nodehome, "code", "api"), "state": "running",
             "restart": "always", "volumes": ["api_u", "api_comun"]})
        self.run_prune()
        cs = self.docker()
        self.assertEqual((cs["a1"]["state"], cs["a1"]["restart"]), ("exited", "no"))
        self.assertEqual((cs["u1"]["state"], cs["u1"]["restart"]), ("running", "always"))
        self.run_prune(days=8)
        cs = self.docker()
        self.assertNotIn("a1", cs)
        self.assertIn("u1", cs)
        self.assertNotIn("compose -p", self.docker_calls())
        import json
        with open(self.docker_state + ".vol") as f:
            vols = json.load(f)
        self.assertEqual(sorted(vols), ["api_comun", "api_u"])


if __name__ == "__main__":
    unittest.main()
