"""prune after the review: another org's jobs, first sight, a tip nobody here has, no org, volumes, worktrees."""
import io
import json
import os
import subprocess
import sys
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "src"))

import test_g3_prune as g3  # noqa: E402
from delega import config, prune  # noqa: E402

DAY = g3.DAY


class OtherOrgTest(g3.PruneCase):
    def setUp(self):
        super().setUp()
        with open(self.conf, "a") as f:
            f.write('[profiles.otra]\nowner = "self"\nnodes = ["far"]\n')
        self.cfg = config.load()

    def test_a_job_of_another_org_is_not_touched(self):
        sha = self.branch("delega/20261101-000000-9999")
        self.job("20261101-000000-9999", NODE="far", REPO="api", REPO_DIR=self.clone, END=int(time.time()),
                 BRANCH="delega/20261101-000000-9999", FETCHED=sha, PROFILE="otra")
        self.run_prune(days=8)
        self.assertEqual(self.everywhere("delega/20261101-000000-9999"), [True] * 4)

    def test_a_job_of_this_org_goes(self):
        sha = self.branch("delega/20261101-000000-8888")
        self.job("20261101-000000-8888", NODE="far", REPO="api", REPO_DIR=self.clone, END=int(time.time()),
                 BRANCH="delega/20261101-000000-8888", FETCHED=sha, PROFILE="acme")
        self.run_prune(days=8)
        self.assertEqual(self.everywhere("delega/20261101-000000-8888"), [False] * 4)


class FirstSightTest(g3.PruneCase):
    def test_first_sight_starts_the_clock_even_if_it_looks_old(self):
        self.branch("claude/t1", merged=True)
        self.task("t1", "claude/t1", "hecha")
        rep = self.run_prune(days=8, prime=False)
        self.assertEqual(self.everywhere("claude/t1"), [True] * 4)
        self.assertEqual(self.decision(rep, "claude/t1")["accion"], "queda")
        self.run_prune(days=16, prime=False)
        self.assertEqual(self.everywhere("claude/t1"), [False] * 4)

    def test_github_only_tip_unknown_here_is_kept(self):
        self.branch("claude/t2", sites=("origin",))
        self.task("t2", "claude/t2", "bloqueada")
        git = g3.git
        git(self.clone, "branch", "-D", "claude/t2", check=False)
        for b in (self.bare_box, self.bare_far):
            git(b, "update-ref", "-d", "refs/heads/claude/t2", check=False)
        self.run_prune(days=0)
        with mock.patch.object(prune, "_anchor_path", return_value=None):
            rep = self.run_prune(days=30, prime=False)
        d = self.decision(rep, "claude/t2")
        self.assertEqual(d["accion"], "queda")
        self.assertTrue(g3.git(self.gh, "rev-parse", "-q", "--verify", "refs/heads/claude/t2"))


class AnchorTest(g3.PruneCase):
    def test_the_commit_is_anchored_before_the_branch_goes(self):
        sha = self.branch("claude/t1", merged=True)
        self.task("t1", "claude/t1", "hecha")
        self.run_prune(days=8)
        self.assertEqual(self.everywhere("claude/t1"), [False] * 4)
        for repo in (self.bare_box, self.bare_far):
            self.assertEqual(g3.git(repo, "rev-parse", "refs/delega/pruned/claude/t1"), sha)

    def test_red_task_protects_the_branch(self):
        self.branch("claude/t1")
        self.task("t1", "claude/t1", "rojo")
        self.run_prune(days=30)
        self.assertEqual(self.everywhere("claude/t1"), [True] * 4)

    def test_worktree_list_failing_keeps_the_local_sites(self):
        self.branch("claude/t1", merged=True)
        self.task("t1", "claude/t1", "hecha")
        self.run_prune(days=0)
        with mock.patch.object(prune, "_worktrees", return_value=None):
            self.run_prune(days=8, prime=False)
        self.assertTrue(self.has(self.bare_box, "claude/t1"))
        self.assertTrue(self.has(self.bare_far, "claude/t1"))
        self.assertTrue(self.has(self.clone, "claude/t1"))
        self.assertIn("worktree list", self.err)


class GhEmptyAnswerTest(g3.PruneCase):
    def test_gh_exit_zero_with_no_output_is_not_no_pr(self):
        site = {"path": self.clone}
        en = {"url": g3.URL, "rama": "claude/t1"}
        ok = prune._R(0, "", "")
        with mock.patch.object(prune, "_local", return_value=ok):
            self.assertIsNone(prune._open_pr(en, site))
        with mock.patch.object(prune, "_local", return_value=prune._R(0, "[]", "")):
            self.assertFalse(prune._open_pr(en, site))


class VolumesTest(g3.PruneCase):
    JOB = "20261101-000000-1111"

    def test_down_removes_only_the_volumes_its_containers_mounted(self):
        chan = f"delega/jobs/{self.JOB}"
        self.job(self.JOB, NODE="far", CHANNEL=chan, END=int(time.time()) - 3600, PROFILE="acme")
        wd = os.path.join(self.nodehome, chan, "wt")
        self.containers({"id": "c1", "project": "e2e", "wd": wd, "state": "exited", "restart": "no",
                         "volumes": ["v-mine"]})
        with open(self.docker_state + ".vol", "w") as f:
            json.dump({"v-mine": "e2e", "v-orphan": "e2e"}, f)
        self.run_prune(days=8)
        with open(self.docker_state + ".vol") as f:
            vols = json.load(f)
        self.assertNotIn("v-mine", vols)
        self.assertIn("v-orphan", vols)
        self.assertNotIn("down -v", self.docker_calls())


class NoOrgTest(g3.PruneCase):
    def test_prune_with_memory_and_no_org_exits_2(self):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {"DELEGA_ORG": ""}), \
                mock.patch.object(config.Config, "resolve_org", side_effect=config.ConfigError("cannot tell the org")), \
                mock.patch("sys.stderr", err), mock.patch.object(prune, "run") as run:
            rc = prune.main(["--yes"])
        self.assertEqual(rc, 2)
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
