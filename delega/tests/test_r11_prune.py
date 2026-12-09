"""R11: review of G3 (`delega prune`). Each test is a real path by which prune deletes what its rule
protects; they fail against a6b29bd. Same harness as test_g3_prune: real git repos (GitHub = a local
bare), the fake ssh for the far node, fake docker/gh in PATH."""
import os
import sys
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "src"))

from test_g3_prune import URL, PruneCase, git  # noqa: E402
from delega import audit  # noqa: E402


class ComposeProjectNameTest(PruneCase):
    """prune.compose() decides with the working dir of the *first* container of a compose project and
    then acts on the whole project name (`docker compose -p <name> stop|down -v`). The name is not
    unique to a job: every job's worktree is `<chan>/wt`, so compose's default project name is `wt` for
    all of them, and a compose file with `name:` is shared by every job of the repo and by the
    developer's own stack on the node."""
    A, B = "20261101-000000-aaaa", "20261101-000000-bbbb"

    def chan(self, job):
        return f"delega/jobs/{job}"

    def test_stopping_an_ended_job_does_not_stop_a_running_job_with_the_same_project_name(self):
        self.job(self.A, NODE="far", CHANNEL=self.chan(self.A), END=int(time.time()) - 3600, PROFILE="acme")
        self.job(self.B, NODE="far", CHANNEL=self.chan(self.B), PROFILE="acme")          # still running
        self.containers(
            {"id": "a1", "project": "wt", "wd": os.path.join(self.nodehome, self.chan(self.A), "wt"),
             "state": "running", "restart": "unless-stopped"},
            {"id": "b1", "project": "wt", "wd": os.path.join(self.nodehome, self.chan(self.B), "wt"),
             "state": "running", "restart": "unless-stopped"})
        self.run_prune()
        self.assertEqual(self.docker()["b1"]["state"], "running",
                         "the running job's container was stopped:\n" + self.docker_calls())

    def test_down_v_of_an_ended_job_does_not_remove_a_foreign_stack_with_the_same_name(self):
        self.job(self.A, NODE="far", CHANNEL=self.chan(self.A), END=int(time.time()) - 3600, PROFILE="acme")
        self.containers(
            {"id": "a1", "project": "api", "wd": os.path.join(self.nodehome, self.chan(self.A), "wt"),
             "state": "exited", "restart": "no"},
            {"id": "u1", "project": "api", "wd": os.path.join(self.nodehome, "code", "api"),
             "state": "running", "restart": "always"})                                   # not delega's
        self.run_prune(days=8)
        self.assertIn("u1", self.docker(), "a stack outside delega's folders was removed (down -v):\n"
                      + self.docker_calls())


class RepoKeyTest(PruneCase):
    """collect() keys the memory's tasks by the basename of the flow's URL and the jobs' meta by REPO,
    which launch takes from the local checkout's directory name. With a checkout named differently
    (`[memoria.<org>].repos = {"acme/api" = "~/src/api-server"}`, or `git clone <url> api-server`) the
    same branch becomes two entries, and the job's one has no task state: an `arreglo` branch goes."""

    def test_task_state_protects_the_branch_also_through_the_jobs_meta(self):
        sha = self.branch("claude/t5")
        self.task("t5", "claude/t5", "arreglo")
        checkout = os.path.join(self.home, "src", "api-server")
        import subprocess
        subprocess.run(["git", "clone", "-q", URL, checkout], check=True, capture_output=True)
        git(checkout, "branch", "-q", "claude/t5", "origin/claude/t5")
        self.job("20261101-000000-5555", NODE="far", REPO="api-server", REPO_DIR=checkout,
                 BRANCH="claude/t5", END=int(time.time()), FETCHED=sha, PROFILE="acme")
        self.run_prune(days=8)
        self.assertTrue(self.on_github("claude/t5"), "a branch whose task is `arreglo` was deleted on GitHub")
        self.assertTrue(self.has(checkout, "claude/t5"), "a branch whose task is `arreglo` was deleted locally")


class AuditRecordTest(PruneCase):
    """Personal profile: the record goes to the audit, but audit.record() never raises on I/O errors
    (it prints a warning), so _event() returns normally and the branch is deleted with no sha kept."""
    MEMORY = False

    def test_no_branch_is_deleted_when_its_record_cannot_be_written(self):
        rama = "delega/20261101-000000-6666"
        sha = self.branch(rama)
        self.job("20261101-000000-6666", NODE="far", REPO="api", REPO_DIR=self.clone, END=int(time.time()),
                 BRANCH=rama, FETCHED=sha, PROFILE="acme")
        os.makedirs(audit.path(self.cfg))            # the audit cannot be appended to (stands for ENOSPC/EACCES)
        self.run_prune(days=8, client=None)
        recorded = any(r.get("event") == "prune.rama" and r.get("sha") == sha for r in audit.read(self.cfg))
        if not recorded:
            self.assertEqual(self.everywhere(rama), [True] * 4,
                             "the branch was deleted although its sha was never recorded:\n" + self.err)


if __name__ == "__main__":
    unittest.main()
