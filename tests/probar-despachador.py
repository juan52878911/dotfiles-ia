"""El despachador debe decidir igual que los hooks sueltos: mismo bloqueo, mismo mensaje, mismo orden."""
import json, os, subprocess, sys, tempfile

RAIZ = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "claude", "hooks")
sys.path.insert(0, RAIZ)
import despachar

tmp = tempfile.mkdtemp()
subprocess.run(["git", "init", "-q", tmp], check=True)
grande = os.path.join(tmp, "grande.txt")
with open(grande, "w") as f:
    f.write("linea\n" * 5000)
ofuscar = os.path.join(tmp, "ofuscar.txt")
with open(ofuscar, "w") as f:
    f.write("literal:zorgblat-privado==>termino-a\n")
ENV = dict(os.environ, DATOS_PRIVADOS_OFUSCAR=ofuscar, DATOS_PRIVADOS_PROHIBIDOS=os.path.join(tmp, "no-hay-*.txt"),
           DAMAGE_CONTROL_LOCAL=os.path.join(tmp, "sin-reglas.json"), CHRONO_PRIMERO="0")
os.environ.update(ENV)


def suelto(entrada):
    """Lo que dicen los hooks sueltos en el orden del despachador: bloqueo > pregunta > pasa."""
    try:
        herr = json.loads(entrada)["tool_name"]
    except ValueError:
        return 0, "", ""
    pregunta = None
    for nombre, solo in despachar.HOOKS:
        if solo is not None and herr not in solo:
            continue
        r = subprocess.run([sys.executable, os.path.join(RAIZ, nombre + ".py")], input=entrada, capture_output=True,
                           text=True, env=ENV, cwd=tmp)
        d = despachar.decision(r.stdout)
        if r.returncode == 2 or d == "deny":
            return (2 if r.returncode == 2 else 0), r.stdout, r.stderr
        if d == "ask" and pregunta is None:
            pregunta = r.stdout
    return 0, pregunta or "", ""


def con_despachador(entrada):
    r = subprocess.run([sys.executable, os.path.join(RAIZ, "despachar.py")], input=entrada, capture_output=True,
                       text=True, env=ENV, cwd=tmp)
    return r.returncode, r.stdout, r.stderr


def bash(cmd):
    return json.dumps({"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": tmp})


casos = [
    ("damage-control bloquea", bash("git reset " + "--hard HEAD~1"), "bloquea"),
    ("damage-control pregunta", bash("git branch " + "-D feat"), "pregunta"),
    ("damage-control Write", json.dumps({"tool_name": "Write", "tool_input": {"file_path": "~/.ssh/config"}}), "bloquea"),
    ("pasa", bash("git status"), "pasa"),
    ("no-cat-grande bloquea", bash("cat " + grande), "bloquea"),
    ("datos-privados bloquea", bash('git commit -m "zorgblat-privado"'), "bloquea"),
    ("agente sin modelo", json.dumps({"tool_name": "Agent", "tool_input": {"prompt": "x"}}), "bloquea"),
    ("agente con modelo", json.dumps({"tool_name": "Agent", "tool_input": {"prompt": "x", "model": "haiku"}}), "pasa"),
    ("agente fork", json.dumps({"tool_name": "Agent", "tool_input": {"subagent_type": "fork"}}), "pasa"),
    ("entrada rota", "{no es json", "pasa"),
]
fallos = 0
for nombre, entrada, esperado in casos:
    a, b = suelto(entrada), con_despachador(entrada)
    obtenido = "bloquea" if (b[0] == 2 or '"deny"' in b[1]) else "pregunta" if '"ask"' in b[1] else "pasa"
    ok = a == b and obtenido == esperado
    fallos += not ok
    print(("ok   " if ok else "FALLO"), f"{obtenido:9}", nombre)
    if a != b:
        print("   sueltos:", a, "\n   despachador:", b)

# hook ausente, hook que lanza y sys.exit("texto"): el primero y el segundo bloquean con el motivo
falsos = tempfile.mkdtemp()
for nombre, cuerpo in (("lanza", "raise RuntimeError('roto')"), ("sale", "import sys; sys.exit('mensaje del hook')")):
    with open(os.path.join(falsos, nombre + ".py"), "w") as f:
        f.write(cuerpo + "\n")
despachar.AQUI = falsos
for nombre, rc_ok, texto in (("no-existe", 2, "despachar: no-existe falló"), ("lanza", 2, "despachar: lanza falló: roto"),
                             ("sale", 1, "mensaje del hook")):
    rc, _, err = despachar.ejecutar(nombre, "{}")
    ok = rc == rc_ok and texto in err
    fallos += not ok
    print(("ok   " if ok else "FALLO"), f"rc={rc}", "hook", nombre, "->", err.strip()[:60])
# en un trabajador de delega el aviso no manda hablar con nadie
for job, quiere in (("", True), ("20261209-000000-1", False)):
    r = subprocess.run([sys.executable, os.path.join(RAIZ, "agente-modelo.py")], capture_output=True, text=True,
                       input=json.dumps({"tool_name": "Agent", "tool_input": {"prompt": "x"}}),
                       env=dict(ENV, DELEGA_JOB_ID=job))
    ok = r.returncode == 2 and (("Dile al usuario" in r.stderr) == quiere)
    fallos += not ok
    print(("ok   " if ok else "FALLO"), "agente-modelo", "con persona" if quiere else "en un trabajador")
sys.exit(1 if fallos else 0)
