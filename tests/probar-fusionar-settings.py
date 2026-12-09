"""fusionar-settings.py: registra el despachador con el Python del nodo, retira los hooks que despacha y es idempotente."""
import json, os, subprocess, sys, tempfile

F = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "claude", "fusionar-settings.py")
d = tempfile.mkdtemp()
antes = {"hooks": {"PreToolUse": [
    {"matcher": "Bash", "hooks": [{"type": "command", "command": "python3 ~/.claude/hooks/damage-control.py"},
                                  {"type": "command", "command": "/otro/script.sh"}]},
    {"matcher": "Bash", "hooks": [{"type": "command", "command": "python3 ~/.claude/hooks/no-cat-grande.py"}]}]}}
with open(os.path.join(d, "settings.json"), "w") as f:
    json.dump(antes, f)


def correr():
    return subprocess.run([sys.executable, F], env=dict(os.environ, CLAUDE_CONFIG_DIR=d), capture_output=True, text=True)


def comandos():
    with open(os.path.join(d, "settings.json")) as f:
        h = json.load(f)["hooks"]
    return [x["command"] for ev in h.values() for e in ev for x in e["hooks"]]


fallos = []
r = correr()
cmds = comandos()
if r.returncode != 0:
    fallos.append("falló: " + r.stderr)
if not any(c == f"{sys.executable} ~/.claude/hooks/despachar.py" for c in cmds):
    fallos.append("el despachador no usa sys.executable")
if any(("damage-control" in c or "no-cat-grande" in c) for c in cmds):
    fallos.append("quedan los hooks que despacha despachar.py")
if "/otro/script.sh" not in cmds:
    fallos.append("se borró un hook ajeno")
if "actualizado" in correr().stdout:
    fallos.append("no es idempotente")
for n in fallos:
    print("FALLO", n)
print("ok" if not fallos else "")
sys.exit(1 if fallos else 0)
