"""start_worker sets the guest clock from the host before running the job (stale golden clock)."""
import os
import subprocess
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from delega import kindling, remote  # noqa: E402


class StartWorkerClock(unittest.TestCase):
    def test_clock_set_from_host_before_runuser(self):
        node = {"name": "k", "vm": "delega-x", "host": "khost", "ssh": "khost"}
        seen = {}

        def fake_ssh(target, cmd, input=None, timeout=None):
            seen["cmd"], seen["input"] = cmd, input
            return subprocess.CompletedProcess([], 0, "", "")

        with mock.patch.object(remote, "ssh", fake_ssh), \
             mock.patch.object(remote, "host_node", lambda n: n), \
             mock.patch.object(remote, "vm_home", lambda n: "/home/u"), \
             mock.patch.object(remote, "vm_user", lambda n: "u"), \
             mock.patch.object(remote, "vm_path", lambda n, p: "/home/u/" + p):
            kindling.start_worker(node, "chan/j1", "tok")
        cmd = seen["cmd"]
        self.assertIn("DELEGA_HOST_NOW=$(date +%s)", cmd)           # taken on the host
        self.assertIn("-e DELEGA_HOST_NOW", cmd)                    # passed into the VM
        self.assertLess(cmd.index("date -u -s"), cmd.index("runuser"))  # set as root, before the drop
        self.assertNotIn("tok", cmd)                                # the token still goes by stdin
        self.assertEqual(seen["input"], "tok\n")

    def test_inner_script_runs_and_ignores_a_clock_failure(self):
        # the VM-side line is valid sh and a failing `date -s` (not root here) does not stop it
        r = subprocess.run(["sh", "-c", 'date -u -s "@$DELEGA_HOST_NOW" >/dev/null 2>&1 || true; echo ok'],
                           env=dict(os.environ, DELEGA_HOST_NOW="1700000000"), capture_output=True, text=True)
        self.assertEqual(r.stdout.strip(), "ok")


if __name__ == "__main__":
    unittest.main()
