#!/usr/bin/env python3
"""PreToolUse(Bash): antes de `git commit` o `git push`, busca datos privados en lo que se va a publicar y bloquea.
Mira las líneas añadidas del diff (staged, o HEAD con -a; en push, los commits que no están en ningún remoto),
los mensajes de commit y el propio comando. Busca:
  - los términos de ~/.config/dotfiles-ia/ofuscar.txt (parte izquierda, formato de git filter-repo --replace-text)
    y de ~/.config/delega/*/forbidden.txt: nunca se imprimen, solo fichero:línea y tipo;
  - IPs privadas (10., 172.16-31., 192.168.) y correos que no sean noreply ni de dominios de ejemplo.
No actúa en repos de Trycore (remoto de trycore-co o juanbedoya-trycore): allí manda delega-scan.
Un término que forma parte del remoto del propio repo (su nombre) no cuenta. Para IPs o correos de ejemplo que
deban quedarse, el repo puede listar regex en `.ofuscar-permitido` (una por línea).
Sin red. Desactivar para una sesión: DATOS_PRIVADOS=0 en el entorno de Claude Code."""
import glob, json, os, re, subprocess, sys

OFUSCAR = os.path.expanduser(os.environ.get("DATOS_PRIVADOS_OFUSCAR", "~/.config/dotfiles-ia/ofuscar.txt"))
PROHIBIDOS = os.path.expanduser(os.environ.get("DATOS_PRIVADOS_PROHIBIDOS", "~/.config/delega/*/forbidden.txt"))
GIT = r"""\bgit(?:\s+(?:-[Cc]\s+(?:"[^"]*"|'[^']*'|\S+)|--(?:git-dir|work-tree|namespace)(?:=|\s+)\S+|-{1,2}[\w-]+(?:=\S+)?))*\s+"""
TRYCORE = re.compile(r"[:/](trycore-co|juanbedoya-trycore)/", re.I)
IP = re.compile(r"\b(?:10\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])|192\.168)\.\d{1,3}\.\d{1,3}\b")
CORREO = re.compile(r"\b[A-Za-z0-9][\w.+-]*@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}\b")
CORREO_OK = re.compile(r"^(?:no-?reply@|git@)|@(?:[\w-]+\.)*(?:example\.(?:com|org|net)|users\.noreply\.github\.com)$"
                       r"|\.(?:example|test|invalid|localhost)$", re.I)
MAX = 10


def git(cwd, *args):
    r = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, timeout=15)
    return r.stdout if r.returncode == 0 else ""


def reglas_privadas(remoto):
    reglas = []
    try:
        for l in open(OFUSCAR, encoding="utf-8"):
            izq = l.rstrip("\n").split("==>", 1)[0]
            if not izq or izq.startswith("#"):
                continue
            if izq.startswith("glob:"):
                continue
            rx = re.compile(izq[6:]) if izq.startswith("regex:") else re.compile(re.escape(izq.removeprefix("literal:")), re.I)
            if not rx.search(remoto):
                reglas.append((rx, "término privado (ofuscar.txt)"))
    except FileNotFoundError:
        pass
    except (OSError, re.error) as e:
        print(f"datos-privados: no se pudo leer {OFUSCAR} ({e})", file=sys.stderr)
    for f in glob.glob(PROHIBIDOS):
        try:
            for l in open(f, encoding="utf-8"):
                t = l.strip()
                rx = re.compile(r"(?<![\w-])" + re.escape(t) + r"(?![\w-])", re.I)
                if t and not t.startswith("#") and not rx.search(remoto):
                    reglas.append((rx, "término prohibido (delega)"))
        except OSError as e:
            print(f"datos-privados: no se pudo leer {f} ({e})", file=sys.stderr)
    return reglas


def permitidos(raiz):
    try:
        return [re.compile(l.strip()) for l in open(os.path.join(raiz, ".ofuscar-permitido"), encoding="utf-8")
                if l.strip() and not l.startswith("#")]
    except (OSError, re.error):
        return []


def lineas_diff(texto):
    """(lugar, línea añadida) de un diff -U0; en `git log -p` también las líneas del mensaje."""
    fichero, n, sha = None, 0, ""
    for l in texto.splitlines():
        if l.startswith("COMMIT "):
            fichero, sha = None, l[7:14]
        elif l.startswith("diff --git "):
            fichero, sha = None, ""
        elif l.startswith("+++ "):
            fichero = l[6:] if l.startswith("+++ b/") else None
        elif l.startswith("@@"):
            m = re.search(r"\+(\d+)", l)
            n = int(m.group(1)) if m else 0
        elif sha:
            yield f"mensaje del commit {sha}", l
        elif fichero and l.startswith("+"):
            yield f"{fichero}:{n}", l[1:]
            n += 1


def hallazgos(lineas, privadas, ok):
    for lugar, texto in lineas:
        for rx, tipo in privadas:
            if rx.search(texto):
                yield f"{lugar} — {tipo}"
        for rx, tipo in ((IP, "IP privada"), (CORREO, "correo")):
            for m in rx.finditer(texto):
                v = m.group(0)
                if (tipo == "correo" and CORREO_OK.search(v)) or any(p.search(v) for p in ok):
                    continue
                yield f"{lugar} — {tipo} «{v}»"


def main():
    if os.environ.get("DATOS_PRIVADOS") == "0":
        return
    ev = json.load(sys.stdin)
    if ev.get("tool_name") != "Bash":
        return
    cmd = (ev.get("tool_input") or {}).get("command", "")
    m = re.search(GIT + r"(commit|push)\b", cmd)
    if not m:
        return
    cwd = ev.get("cwd") or os.getcwd()
    c = re.search(r"\bgit\s+-C\s+(\"[^\"]*\"|'[^']*'|\S+)", m.group(0))
    if c:
        cwd = os.path.join(cwd, os.path.expanduser(c.group(1).strip("\"'")))
    raiz = git(cwd, "rev-parse", "--show-toplevel").strip()
    if not raiz:
        return
    remoto = git(raiz, "remote", "-v").lower()
    if TRYCORE.search(remoto):
        return
    if m.group(1) == "commit":
        todo = re.search(r"\bcommit\b[^;&|\n]*\s(-[b-zA-Z]*a[a-zA-Z]*|--all)\b", cmd)
        diff = git(raiz, "diff", "HEAD" if todo else "--cached", "-U0", "--no-color", "--no-ext-diff")
    else:
        diff = git(raiz, "log", "-p", "-U0", "--no-color", "--no-ext-diff", "--format=COMMIT %H%n%B", "HEAD", "--not", "--remotes")
    lineas = list(lineas_diff(diff)) + [("el comando", cmd)]
    encontrados = list(dict.fromkeys(hallazgos(lineas, reglas_privadas(remoto), permitidos(raiz))))
    if encontrados:
        extra = f"\n  … y {len(encontrados) - MAX} más" if len(encontrados) > MAX else ""
        print("datos-privados bloqueó el " + m.group(1) + ": hay datos privados en lo que se va a publicar.\n  "
              + "\n  ".join(encontrados[:MAX]) + extra
              + "\nOfúscalos (repo-interno-N, cliente-a, 10.0.0.x, USD X…) o quítalos y vuelve a intentarlo.", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
