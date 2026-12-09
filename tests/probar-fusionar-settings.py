"""fusionar-settings.py: registra el despachador con el Python del nodo, retira los hooks que despacha y es idempotente."""
import json, os, subprocess, sys, tempfile

F = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "claude", "fusionar-settings.py")
d = tempfile.mkdtemp()
antes = {"hooks": {"PreToolUse": [
    {"matcher": "Bash", "hooks": [{"type": "command", "command": "python3 ~/.claude/hooks/damage-control.py"},
                                  {"type": "command", "command": "/otro/script.sh"},
                                  {"type": "command", "command": "python3 /proyecto/hooks/damage-control.py"}]},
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
if any((("damage-control" in c and "/proyecto/" not in c) or "no-cat-grande" in c) for c in cmds):
    fallos.append("quedan los hooks que despacha despachar.py")
if "python3 /proyecto/hooks/damage-control.py" not in cmds:
    fallos.append("se retiró un hook de otra carpeta con el mismo nombre")
if "/otro/script.sh" not in cmds:
    fallos.append("se borró un hook ajeno")
if "actualizado" in correr().stdout:
    fallos.append("no es idempotente")
# un Python con espacios en la ruta va entrecomillado
d2 = tempfile.mkdtemp()
py = os.path.join(d2, "mi python")
os.symlink(sys.executable, py)
with open(os.path.join(d2, "settings.json"), "w") as f:
    json.dump({}, f)
subprocess.run([py, F], env=dict(os.environ, CLAUDE_CONFIG_DIR=d2), capture_output=True, text=True)
with open(os.path.join(d2, "settings.json")) as f:
    h = json.load(f)["hooks"]
c2 = [x["command"] for ev in h.values() for e in ev for x in e["hooks"]]
if not any(c.startswith("'" + py + "' ") for c in c2):
    fallos.append(f"el Python con espacios no va entrecomillado: {c2}")
for n in fallos:
    print("FALLO", n)
print("ok" if not fallos else "")
sys.exit(1 if fallos else 0)
