"""doctor: the interpreter of every hook command in settings.json must exist."""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
from delega import doctor  # noqa: E402


class HookInterpreterTest(unittest.TestCase):
    def test_finds_the_first_word_of_each_command(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "settings.json")
            with open(p, "w") as f:
                json.dump({"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
                    {"type": "command", "command": f"'{sys.executable}' ~/.claude/hooks/despachar.py"},
                    {"type": "command", "command": "/no/existe/python3 x.py"}]}]}}, f)
            words = [w for _, w in doctor.hook_interpreters(p)]
        self.assertEqual(words, [sys.executable, "/no/existe/python3"])
        self.assertTrue(doctor.hook_interpreter_ok(sys.executable))
        self.assertFalse(doctor.hook_interpreter_ok("/no/existe/python3"))
        self.assertFalse(doctor.hook_interpreter_ok("no-existe-este-binario"))

    def test_missing_or_broken_settings_is_not_a_failure(self):
        self.assertEqual(doctor.hook_interpreters("/no/existe/settings.json"), [])


if __name__ == "__main__":
    unittest.main()
