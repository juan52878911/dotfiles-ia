"""G3 prune: the 7-day life of delega's branches, job directories and docker leftovers.

Real git repos in a temp dir: a bare standing for GitHub, the node's bare (this node, `[relevo] node`),
another node's bare reached through the fake ssh, and the relevo clone. docker and gh are fakes in PATH.
"""
import contextlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "src"))   # run without PYTHONPATH

import nod_sandbox  # noqa: F401,E402  (Nod events of the tests go to a temp file)
from delega import audit, config, mem, prune  # noqa: E402

FAKES = os.path.join(HERE, "fakes")
DAY = 86400
GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
URL = "git@github.example:acme/api"          # rewritten (insteadOf) to the local bare standing for GitHub

TOML = """
[general]
default_profile = "acme"
[relevo]
node = "box"
[nodes.box]
ssh = "box"
profiles = ["acme"]
[nodes.far]
ssh = "far"
profiles = ["acme"]
[profiles.acme]
owner = "self"
nodes = ["box", "far"]
"""
MEMORIA = """
[memoria.acme]
path = "{db}"
"""


def git(path, *args, check=True):
    r = subprocess.run(["git", "-C", path, *args], capture_output=True, text=True)
    if check and r.returncode != 0:
        raise AssertionError(f"git {' '.join(args)}: {r.stderr}")
    return r.stdout.strip()


class PruneCase(unittest.TestCase):
    MEMORY = True

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        r = self.root = self.tmp.name
        self.home, self.nodehome, self.state = (os.path.join(r, x) for x in ("home", "nodehome", "state"))
        self.db = os.path.join(r, "m.db")
        for d in (self.home, self.nodehome, self.state):
            os.makedirs(d)
        bindir = os.path.join(r, "bin")
        os.makedirs(bindir)
        for tool in ("docker", "gh"):
            os.symlink(os.path.join(FAKES, tool), os.path.join(bindir, tool))
        self.docker_state = os.path.join(r, "docker.json")
        self.docker_log = os.path.join(r, "docker.log")
        locale = os.environ.get("DELEGA_LOCALE", "en")
        self._env = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(self._env)))
        for k in [k for k in os.environ if k.startswith(("DELEGA_", "ORQ_", "FAKE_"))]:
            del os.environ[k]
        self.conf = os.path.join(r, "config.toml")
        with open(self.conf, "w") as f:
            f.write(TOML + (MEMORIA.format(db=self.db) if self.MEMORY else ""))
        os.environ.update(GIT_ENV, HOME=self.home, PATH=bindir + os.pathsep + os.environ.get("PATH", ""),
                          DELEGA_STATE_DIR=self.state, DELEGA_CONFIG=self.conf, DELEGA_LOCALE=locale,
                          DELEGA_SSH=os.path.join(FAKES, "ssh"), FAKE_NODE_HOME=self.nodehome,
                          FAKE_DOCKER_STATE=self.docker_state, FAKE_DOCKER_LOG=self.docker_log,
                          DELEGA_MEM_OWNER="box:tick")
        # GitHub, the two bares and the relevo clone
        self.gh = os.path.join(r, "gh", "acme", "api.git")
        os.makedirs(self.gh)
        os.environ.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0=f"url.{self.gh}.insteadOf", GIT_CONFIG_VALUE_0=URL)
        git(self.gh, "init", "-q", "--bare", "-b", "main")
        seed = os.path.join(r, "seed")
        subprocess.run(["git", "clone", "-q", URL, seed], check=True, capture_output=True)
        git(seed, "checkout", "-q", "-b", "main")
        git(seed, "commit", "-q", "--allow-empty", "-m", "c0")
        git(seed, "push", "-q", "origin", "main")
        self.clone = os.path.join(self.home, "delega", "relevo", "api")
        self.bare_box = os.path.join(self.home, "delega", "api.git")
        self.bare_far = os.path.join(self.nodehome, "delega", "api.git")
        subprocess.run(["git", "clone", "-q", URL, self.clone], check=True, capture_output=True)
        for b in (self.bare_box, self.bare_far):
            subprocess.run(["git", "clone", "-q", "--bare", self.gh, b], check=True, capture_output=True)
        if self.MEMORY:
            self.mem("init", "--org", "acme")
            self.mem("add-flow", "--repo", URL, "--id", "f1", "--org", "acme")
        self.cfg = config.load()

    # helpers -----------------------------------------------------------------------------------
    def mem(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = mem.main([*args, "--db", self.db]) or 0
        self.assertEqual(rc, 0, out.getvalue())

    def client(self):
        return prune._client(self.cfg, "acme")

    def branch(self, rama, merged=False, sites=None):
        """A branch with one commit, on GitHub, both bares and the clone. Returns its sha."""
        base = "origin/" + rama if self.on_github(rama) else "origin/main"
        git(self.clone, "fetch", "-q", "origin")
        git(self.clone, "checkout", "-q", "-B", rama, base)
        with open(os.path.join(self.clone, rama.replace("/", "_")), "a") as f:
            f.write(rama + "\n")
        git(self.clone, "add", "-A")
        git(self.clone, "commit", "-q", "-m", "work on " + rama)
        sha = git(self.clone, "rev-parse", "HEAD")
        for dest in sites or ("origin", self.bare_box, self.bare_far):
            git(self.clone, "push", "-q", dest, f"{rama}:{rama}")
        git(self.clone, "checkout", "-q", "main")
        git(self.clone, "reset", "-q", "--hard", "origin/main")
        if merged:
            git(self.clone, "merge", "-q", "--no-ff", "-m", "merge " + rama, rama)
            git(self.clone, "push", "-q", "origin", "main")
        return sha

    def task(self, tid, rama, estado, flow="f1"):
        self.mem("add-task", "--flow", flow, "--brief", "do " + tid, "--id", tid, "--org", "acme")
        conn = mem.connect(self.db)
        try:
            mem.set_task(conn, tid, estado, rama=rama, force=True)
        finally:
            conn.close()

    def has(self, path, rama):
        return bool(git(path, "rev-parse", "-q", "--verify", "refs/heads/" + rama, check=False))

    def on_github(self, rama):
        return self.has(self.gh, rama)

    def everywhere(self, rama):
        return [self.on_github(rama), self.has(self.bare_box, rama), self.has(self.bare_far, rama),
                self.has(self.clone, rama)]

    def first_sight(self, c):
        """delega has not seen a branch before its first pass: that pass (dry-run) starts its clock."""
        if not os.path.exists(os.path.join(self.cfg.state_dir, "prune.json")):
            prune.run(self.cfg, c, yes=False, out=io.StringIO(), err=io.StringIO(), now=time.time())

    def run_prune(self, yes=True, days=0, client="default", prime=True):
        out, err = io.StringIO(), io.StringIO()
        c = self.client() if client == "default" else client
        if prime:
            self.first_sight(c)
        rep = prune.run(self.cfg, c, yes=yes, out=out, err=err, now=time.time() + days * DAY)
        self.out, self.err = out.getvalue(), err.getvalue()
        return rep

    def decision(self, rep, rama):
        return next((d for d in rep["ramas"] if d["rama"] == rama), None)

    def events(self, que):
        conn = mem.connect(self.db)
        try:
            return [e for e in mem.log_events(conn, limit=0) if e["que"] == que]
        finally:
            conn.close()

    def job(self, job_id, **meta):
        d = os.path.join(self.state, f"{job_id}-api")
        os.makedirs(d)
        with open(os.path.join(d, "meta"), "w") as f:
            for k, v in meta.items():
                f.write(f"{k}={v}\n")
        return d

    def containers(self, *items):
        with open(self.docker_state, "w") as f:
            json.dump(list(items), f)

    def docker(self):
        with open(self.docker_state) as f:
            return {c["id"]: c for c in json.load(f)}

    def docker_calls(self):
        if not os.path.exists(self.docker_log):
            return ""
        with open(self.docker_log) as f:
            return f.read()


class BranchTest(PruneCase):
    def test_merged_and_expired_is_deleted_everywhere_with_the_event_first(self):
        sha = self.branch("claude/t1", merged=True)
        self.task("t1", "claude/t1", "hecha")
        self.assertEqual(self.everywhere("claude/t1"), [True] * 4)
        rep = self.run_prune(days=8)
        self.assertEqual(self.everywhere("claude/t1"), [False] * 4, self.err)
        d = self.decision(rep, "claude/t1")
        self.assertEqual(d["accion"], "borrar")
        self.assertTrue(d["fusionada"])
        ev = self.events("prune.rama")
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0]["datos"]["sha"], sha)
        self.assertEqual(ev[0]["datos"]["repo"], "api")
        self.assertTrue(ev[0]["datos"]["fusionada"])
        self.assertEqual(set(ev[0]["datos"]["donde"]),
                         {"github", "bare:box", "bare:far", f"clone:{os.path.realpath(self.clone)}"})
        self.assertIn("claude/t1", self.out)

    def test_merged_by_ancestry_without_a_hecha_task(self):
        self.branch("claude/t9", merged=True)
        self.task("t9", "claude/t9", "bloqueada")
        d = self.decision(self.run_prune(days=8), "claude/t9")
        self.assertTrue(d["fusionada"])
        self.assertEqual(self.everywhere("claude/t9"), [False] * 4)

    def test_merged_not_expired_stays(self):
        self.branch("claude/t1", merged=True)
        self.task("t1", "claude/t1", "hecha")
        rep = self.run_prune(days=6)
        self.assertEqual(self.everywhere("claude/t1"), [True] * 4)
        self.assertEqual(self.decision(rep, "claude/t1")["accion"], "queda")
        self.assertEqual(self.events("prune.rama"), [])

    def test_ttl_override_and_project_exception(self):
        self.branch("claude/t1", merged=True)
        self.task("t1", "claude/t1", "hecha")
        out, err = io.StringIO(), io.StringIO()
        self.first_sight(self.client())
        prune.run(self.cfg, self.client(), ttl="2d", yes=True, out=out, err=err, now=time.time() + 3 * DAY)
        self.assertEqual(self.everywhere("claude/t1"), [False] * 4)
        cfg = config.Config({"retention": {"ttl": "3d"}, "projects": {"acme/api": {"ttl": "30d"}}})
        self.assertEqual(prune.ttl_seconds(cfg), 3 * DAY)
        self.assertEqual(prune.ttl_seconds(cfg, "acme/api"), 30 * DAY)
        self.assertEqual(prune.ttl_seconds(config.Config({})), 7 * DAY)

    def test_unmerged_expired_is_deleted_and_restore_brings_it_back(self):
        sha = self.branch("claude/t2")
        self.task("t2", "claude/t2", "bloqueada")
        self.assertEqual(self.decision(self.run_prune(days=6), "claude/t2")["accion"], "queda")
        rep = self.run_prune(days=8)
        d = self.decision(rep, "claude/t2")
        self.assertFalse(d["fusionada"])
        self.assertEqual(self.everywhere("claude/t2"), [False] * 4)
        out, err = io.StringIO(), io.StringIO()
        rc = prune.restore(self.cfg, self.client(), "claude/t2", out=out, err=err)
        self.assertEqual(rc, 0, err.getvalue())
        self.assertEqual(git(self.bare_box, "rev-parse", "refs/heads/claude/t2"), sha)
        self.assertEqual(git(self.bare_far, "rev-parse", "refs/heads/claude/t2"), sha)

    def test_restore_of_an_unknown_branch_fails(self):
        out, err = io.StringIO(), io.StringIO()
        self.assertEqual(prune.restore(self.cfg, self.client(), "claude/nunca", out=out, err=err), 1)

    def test_unknown_human_branch_is_never_touched(self):
        self.branch("claude/x", merged=True)
        rep = self.run_prune(days=30)
        self.assertEqual(self.everywhere("claude/x"), [True] * 4)
        self.assertIsNone(self.decision(rep, "claude/x"))

    def test_branch_without_a_delega_prefix_is_not_a_candidate(self):
        self.branch("feature/t1", merged=True)
        self.task("t1", "feature/t1", "hecha")
        rep = self.run_prune(days=30)
        self.assertEqual(self.everywhere("feature/t1"), [True] * 4)
        self.assertIsNone(self.decision(rep, "feature/t1"))

    def test_launched_task_stays(self):
        for i, st in enumerate(("lanzada", "pendiente", "ok", "arreglo")):
            self.branch(f"claude/l{i}", merged=True)
            self.task(f"l{i}", f"claude/l{i}", st)
        rep = self.run_prune(days=30)
        for i in range(4):
            self.assertEqual(self.everywhere(f"claude/l{i}"), [True] * 4)
            self.assertEqual(self.decision(rep, f"claude/l{i}")["accion"], "queda")

    def test_open_pr_keeps_it(self):
        self.branch("claude/t1", merged=True)
        self.task("t1", "claude/t1", "hecha")
        os.environ["FAKE_GH_PRS"] = json.dumps({"claude/t1": [7]})
        rep = self.run_prune(days=8)
        self.assertEqual(self.everywhere("claude/t1"), [True] * 4)
        self.assertEqual(self.decision(rep, "claude/t1")["accion"], "queda")
        self.assertEqual(self.events("prune.rama"), [])

    def test_gh_failing_keeps_it_on_github_only_and_warns(self):
        self.branch("claude/t1", merged=True)
        self.task("t1", "claude/t1", "hecha")
        os.environ["FAKE_GH_FAIL"] = "1"
        rep = self.run_prune(days=8)
        self.assertEqual(self.everywhere("claude/t1"), [True, False, False, False])
        self.assertTrue(any("claude/t1" in w for w in rep["avisos"]))

    def test_moved_tip_stays_and_the_clock_restarts(self):
        self.branch("claude/t2")
        self.task("t2", "claude/t2", "bloqueada")
        self.run_prune(yes=False)                      # delega sees the tip
        new = self.branch("claude/t2")                 # someone pushed on it afterwards
        rep = self.run_prune(days=8)
        self.assertEqual(self.everywhere("claude/t2"), [True] * 4)
        self.assertEqual(self.decision(rep, "claude/t2")["accion"], "queda")
        # the change was seen "now" (+8 d): it only expires 7 days after that
        self.assertEqual(self.decision(self.run_prune(days=14), "claude/t2")["accion"], "queda")
        self.run_prune(days=16)
        self.assertEqual(self.everywhere("claude/t2"), [False] * 4)
        self.assertEqual(self.events("prune.rama")[-1]["datos"]["sha"], new)

    def test_destination_of_an_active_flow_stays(self):
        self.branch("claude/base", merged=True)
        self.mem("add-flow", "--repo", URL, "--id", "f2", "--branch", "claude/base", "--org", "acme")
        self.task("t3", "claude/base", "hecha")
        rep = self.run_prune(days=30)
        self.assertEqual(self.everywhere("claude/base"), [True] * 4)
        self.assertEqual(self.decision(rep, "claude/base")["accion"], "queda")

    def test_main_is_never_deleted(self):
        self.task("t4", "main", "hecha")
        self.run_prune(days=30)
        self.assertTrue(self.on_github("main"))
        self.assertTrue(self.has(self.bare_box, "main"))

    def test_worktree_with_changes_is_skipped(self):
        self.branch("claude/t1", merged=True)
        self.task("t1", "claude/t1", "hecha")
        wt = os.path.join(self.root, "wt")
        git(self.clone, "worktree", "add", "-q", wt, "claude/t1")
        with open(os.path.join(wt, "sin-commit"), "w") as f:
            f.write("x")
        rep = self.run_prune(days=8)
        self.assertEqual(self.everywhere("claude/t1"), [False, False, False, True])
        self.assertTrue(os.path.isdir(wt))
        self.assertTrue(any(wt in w for w in rep["avisos"]))

    def test_clean_worktree_is_removed(self):
        self.branch("claude/t1", merged=True)
        self.task("t1", "claude/t1", "hecha")
        wt = os.path.join(self.root, "wt")
        git(self.clone, "worktree", "add", "-q", wt, "claude/t1")
        self.run_prune(days=8)
        self.assertEqual(self.everywhere("claude/t1"), [False] * 4)
        self.assertFalse(os.path.isdir(wt))

    def test_without_yes_nothing_is_deleted(self):
        self.branch("claude/t1", merged=True)
        self.task("t1", "claude/t1", "hecha")
        rep = self.run_prune(yes=False, days=8)
        self.assertEqual(self.everywhere("claude/t1"), [True] * 4)
        d = self.decision(rep, "claude/t1")
        self.assertEqual(d["accion"], "borrar")
        self.assertIn("github", d["donde"])
        self.assertEqual(self.events("prune.rama"), [])
        self.assertIn("claude/t1", self.out)

    def test_unreachable_node_is_skipped_and_retried(self):
        self.branch("claude/t1", merged=True)
        self.task("t1", "claude/t1", "hecha")
        with open(os.path.join(self.nodehome, ".ssh.fail"), "w") as f:
            f.write("always")
        self.run_prune(days=8)
        self.assertEqual(self.everywhere("claude/t1"), [False, False, True, False])
        os.remove(os.path.join(self.nodehome, ".ssh.fail"))
        self.run_prune(days=9)
        self.assertFalse(self.has(self.bare_far, "claude/t1"))

    def test_cli_json_lists_only(self):
        self.branch("claude/t1", merged=True)
        self.task("t1", "claude/t1", "hecha")
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            rc = prune.main(["--org", "acme", "--json", "--ttl", "0s"])
        self.assertEqual(rc, 0)
        rep = json.loads(out.getvalue().strip().splitlines()[-1])
        self.assertEqual(self.decision(rep, "claude/t1")["accion"], "borrar")
        self.assertEqual(self.everywhere("claude/t1"), [True] * 4)


class DaemonTest(PruneCase):
    def test_daemon_does_not_repeat_before_24h(self):
        self.branch("claude/t1", merged=True)
        self.task("t1", "claude/t1", "hecha")
        c = self.client()
        self.first_sight(c)
        t0 = time.time() + 8 * DAY
        with mock.patch.object(prune, "run", wraps=prune.run) as run, \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertFalse(prune.daemon_pass(self.cfg, c, now=t0 - DAY))   # first sight: the clock starts
            self.assertEqual(run.call_count, 0)
            self.assertTrue(prune.daemon_pass(self.cfg, c, now=t0))
            self.assertFalse(prune.daemon_pass(self.cfg, c, now=t0 + 23 * 3600))
            self.assertTrue(prune.daemon_pass(self.cfg, c, now=t0 + 25 * 3600))
        self.assertEqual(run.call_count, 2)
        self.assertEqual(self.everywhere("claude/t1"), [False] * 4)
        conn = sqlite3.connect(self.db)
        try:
            val = conn.execute("SELECT valor FROM meta WHERE clave = 'prune.ultima'").fetchone()[0]
        finally:
            conn.close()
        self.assertAlmostEqual(float(val), t0 + 25 * 3600, delta=1)

    def test_a_failing_prune_never_stops_the_tick(self):
        c = self.client()
        err = io.StringIO()
        with mock.patch.object(prune, "run", side_effect=RuntimeError("boom")), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            prune.daemon_pass(self.cfg, c, now=time.time() - 2 * DAY)
            self.assertTrue(prune.daemon_pass(self.cfg, c))
        self.assertIn("boom", err.getvalue())
        self.assertEqual(len(self.events("prune.error")), 1)

    def test_daemon_cycle_calls_it_only_as_lease_owner(self):
        from delega import queue
        c = queue.MemClient(self.cfg, "acme", "box:tick")
        other = queue.MemClient(self.cfg, "acme", "otro:tick")
        with mock.patch.object(prune, "daemon_pass") as dp, \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            queue.daemon_cycle(self.cfg, c)
            queue.daemon_cycle(self.cfg, other)
        self.assertEqual(dp.call_count, 1)
        self.assertIs(dp.call_args[0][1], c)


class DockerTest(PruneCase):
    JOB = "20261101-000000-1111"

    def setUp(self):
        super().setUp()
        chan = f"delega/jobs/{self.JOB}"
        self.job(self.JOB, NODE="far", CHANNEL=chan, END=int(time.time()) - 3600, PROFILE="acme")
        self.containers(
            {"id": "c1", "project": "e2e", "wd": os.path.join(self.nodehome, chan, "wt"), "state": "running",
             "restart": "unless-stopped"},
            {"id": "c2", "project": "e2e", "wd": os.path.join(self.nodehome, chan, "wt"), "state": "restarting",
             "restart": "unless-stopped"},
            {"id": "x1", "project": "ajeno", "wd": os.path.join(self.root, "otro"), "state": "running",
             "restart": "always"})

    def test_compose_of_an_ended_job_is_stopped_then_removed_after_ttl(self):
        self.run_prune()
        cs = self.docker()
        self.assertEqual((cs["c1"]["state"], cs["c1"]["restart"]), ("exited", "no"))
        self.assertEqual((cs["c2"]["state"], cs["c2"]["restart"]), ("exited", "no"))
        self.assertNotIn("down", self.docker_calls())
        self.run_prune(days=8)
        cs = self.docker()
        self.assertNotIn("c1", cs)
        self.assertNotIn("c2", cs)
        self.assertIn("compose -p e2e down --remove-orphans", self.docker_calls())
        self.assertNotIn("down -v", self.docker_calls())
        self.assertNotIn("builder prune", self.docker_calls())

    def test_foreign_compose_is_untouched(self):
        self.run_prune(days=30)
        cs = self.docker()
        self.assertEqual((cs["x1"]["state"], cs["x1"]["restart"]), ("running", "always"))
        self.assertNotIn("ajeno", self.docker_calls())

    def test_running_job_compose_is_untouched(self):
        job = os.path.join(self.state, f"{self.JOB}-api", "meta")
        with open(job) as f:
            lines = [ln for ln in f if not ln.startswith("END=")]
        with open(job, "w") as f:
            f.writelines(lines)
        self.run_prune(days=30)
        self.assertEqual(self.docker()["c1"]["state"], "running")

    def test_daemon_stops_it_as_soon_as_the_job_ends(self):
        prune._last_compose.clear()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            prune.daemon_pass(self.cfg, self.client())
        self.assertEqual(self.docker()["c1"]["restart"], "no")

    def test_without_yes_docker_is_only_listed(self):
        self.run_prune(yes=False, days=8)
        self.assertEqual(self.docker()["c1"]["state"], "running")
        self.assertNotIn("update", self.docker_calls())


class PersonalTest(PruneCase):
    """No memory of the org: the branch comes from a job's meta and the record goes to the audit."""
    MEMORY = False

    def test_ended_job_branch_goes_and_the_audit_keeps_the_sha(self):
        sha = self.branch("delega/20261101-000000-2222")
        self.job("20261101-000000-2222", NODE="far", REPO="api", REPO_DIR=self.clone, END=int(time.time()),
                 BRANCH="delega/20261101-000000-2222", FETCHED=sha, PROFILE="acme")
        self.run_prune(days=8, client=None)
        self.assertEqual(self.everywhere("delega/20261101-000000-2222"), [False] * 4, self.err)
        rec = [r for r in audit.read(self.cfg) if r.get("event") == "prune.rama"]
        self.assertEqual(rec[-1]["sha"], sha)
        out, err = io.StringIO(), io.StringIO()
        self.assertEqual(prune.restore(self.cfg, None, "delega/20261101-000000-2222", out=out, err=err), 0,
                         err.getvalue())
        self.assertEqual(git(self.bare_far, "rev-parse", "refs/heads/delega/20261101-000000-2222"), sha)

    def test_job_whose_tip_moved_after_fetch_stays(self):
        self.branch("delega/20261101-000000-3333")
        self.job("20261101-000000-3333", NODE="far", REPO="api", REPO_DIR=self.clone, END=int(time.time()),
                 BRANCH="delega/20261101-000000-3333", FETCHED="0" * 40, PROFILE="acme")
        self.run_prune(days=8, client=None, prime=False)
        self.assertEqual(self.everywhere("delega/20261101-000000-3333"), [True] * 4)

    def test_running_job_branch_stays(self):
        self.branch("delega/20261101-000000-4444")
        self.job("20261101-000000-4444", NODE="far", REPO="api", REPO_DIR=self.clone,
                 BRANCH="delega/20261101-000000-4444", PROFILE="acme")
        self.run_prune(days=30, client=None)
        self.assertEqual(self.everywhere("delega/20261101-000000-4444"), [True] * 4)


if __name__ == "__main__":
    unittest.main()
