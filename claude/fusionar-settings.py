#!/usr/bin/env python3
"""Fusiona settings-base.json en ~/.claude/settings.json (y limpia settings.local.json) sin pisar nada más.
Idempotente: añade las reglas deny y los hooks que falten (con la ruta absoluta del Python que lo ejecuta), retira
los hooks que settings-base.json declara en hooks_retirados (los que ya despacha despachar.py), deja attribution sin firmas (commit y PR), quita de allow los comodines peligrosos y solo
escribe si algo cambia (con copia .bak-dotfiles-ia la primera vez que toca cada fichero).
Uso: fusionar-settings.py [--seco]"""
import json, os, re, shlex, shutil, sys

BASE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "settings-base.json")
CLAUDE = os.path.expanduser(os.environ.get("CLAUDE_CONFIG_DIR", "~/.claude"))
seco = "--seco" in sys.argv


def cargar(p):
    try:
        with open(p) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def guardar(p, d, antes):
    if d == antes:
        return False
    if seco:
        print(f"cambiaría {p}")
        return True
    if os.path.exists(p) and not os.path.exists(p + ".bak-dotfiles-ia"):
        shutil.copy2(p, p + ".bak-dotfiles-ia")
    tmp = p + ".tmp-dotfiles-ia"
    with open(tmp, "w") as f:
        json.dump(d, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, p)
    print(f"actualizado {p}")
    return True


base = cargar(BASE)
quitar = set(base["permisos"].get("quitar_de_allow", []))

p = os.path.join(CLAUDE, "settings.json")
d = cargar(p)
antes = json.loads(json.dumps(d))
perm = d.setdefault("permissions", {})
deny = perm.setdefault("deny", [])
deny += [r for r in base["permisos"]["deny"] if r not in deny]
if "allow" in perm:
    perm["allow"] = [r for r in perm["allow"] if r not in quitar]
d.setdefault("attribution", {}).update(base["attribution"])
hooks = d.setdefault("hooks", {})
retirados = set(base.get("hooks_retirados", []))


DIRS_HOOKS = ("~/.claude/hooks/", "$HOME/.claude/hooks/", "$CLAUDE_CONFIG_DIR/hooks/",
              os.path.join(CLAUDE, "hooks") + "/", os.path.expanduser("~/.claude/hooks/"))


def script(comando):
    """Nombre del script que ejecuta un comando de hooks/ (sin ruta ni .py), o None. Solo cuentan los
    de ~/.claude/hooks/ o $CLAUDE_CONFIG_DIR/hooks/: un hook de otro sitio con el mismo nombre no es nuestro."""
    m = re.search(r"([^\s'\"]*/hooks/)([\w.-]+?)\.py\b", comando or "")
    return m.group(2) if m and m.group(1) in DIRS_HOOKS else None


for evento, entradas in hooks.items():           # fuera lo que ya despacha otro (despachar.py) o se retiró
    for e in entradas:
        e["hooks"] = [h for h in e.get("hooks", []) if script(h.get("command")) not in retirados]
    hooks[evento] = [e for e in entradas if e.get("hooks")]
for evento, lista in base["hooks"].items():
    actuales = hooks.setdefault(evento, [])
    for i, h in enumerate(lista):
        orden = re.sub(r"^python3 ", lambda _: shlex.quote(sys.executable) + " ", h["command"])
        dueño = [x for e in actuales for x in e.get("hooks", []) if script(x.get("command")) == script(h["command"])]
        if dueño:
            for x in dueño:
                x["command"] = orden             # misma ruta del hook, Python de este nodo
        else:
            actuales.insert(i, {"matcher": h["matcher"], "hooks": [{"type": "command", "command": orden}]})
guardar(p, d, antes)

pl = os.path.join(CLAUDE, "settings.local.json")
l = cargar(pl)
if l:
    antes_l = json.loads(json.dumps(l))
    if "allow" in l.get("permissions", {}):
        l["permissions"]["allow"] = [r for r in l["permissions"]["allow"] if r not in quitar]
    guardar(pl, l, antes_l)
