#!/usr/bin/env python3
"""PreToolUse: un solo proceso Python para todos los hooks de Bash (y Agent), en vez de uno por hook.
Ejecuta en proceso, en este orden, cada script de hooks/ con la misma entrada y lo que haría solo:
damage-control, chrono-primero, delega-scan, delega-pr-gate, no-cat-grande, datos-privados, agente-modelo.
Gana el primer bloqueo (exit 2 o permissionDecision "deny"): sale con su stderr/stdout tal cual. Si nadie
bloquea y alguno pregunta ("ask"), responde con la primera pregunta. Los avisos de stderr de los que
pasan se reenvían. Un hook ausente o que lanza una excepción bloquea (exit 2, `despachar: <hook> falló: <error>`):
sin él no se sabe qué se habría decidido. Cada hook sigue funcionando suelto."""
import io
import json
import os
import runpy
import sys

AQUI = os.path.dirname(os.path.abspath(__file__))
# (script, herramientas que mira; None = todas las del matcher)
HOOKS = [
    ("damage-control", None),
    ("chrono-primero", {"Bash"}),
    ("delega-scan", {"Bash"}),
    ("delega-pr-gate", {"Bash"}),
    ("no-cat-grande", {"Bash"}),
    ("datos-privados", {"Bash"}),
    ("agente-modelo", {"Agent", "Task"}),
]


def ejecutar(nombre, entrada):
    """(rc, stdout, stderr) del script ejecutado en proceso con `entrada` como stdin."""
    out, err = io.StringIO(), io.StringIO()
    viejos = sys.stdin, sys.stdout, sys.stderr
    sys.stdin, sys.stdout, sys.stderr = io.StringIO(entrada), out, err
    rc = 0
    try:
        runpy.run_path(os.path.join(AQUI, nombre + ".py"), run_name="__main__")
    except SystemExit as e:
        if isinstance(e.code, int):
            rc = e.code
        elif e.code is not None:                 # sys.exit("texto"): como solo, el texto va a stderr con rc 1
            rc = 1
            err.write(f"{e.code}\n")
    except Exception as e:  # noqa: BLE001 — un hook que se rompe bloquea con el motivo
        rc = 2
        err.write(f"despachar: {nombre} falló: {e}\n")
    finally:
        sys.stdin, sys.stdout, sys.stderr = viejos
    return rc, out.getvalue(), err.getvalue()


def decision(salida):
    try:
        return json.loads(salida)["hookSpecificOutput"]["permissionDecision"]
    except (ValueError, KeyError, TypeError):
        return None


def main():
    entrada = sys.stdin.read()
    try:
        herramienta = json.loads(entrada).get("tool_name", "")
    except (ValueError, AttributeError):
        return 0                                  # entrada que no es JSON: no hay nada que juzgar
    pregunta, avisos = None, []
    for nombre, solo in HOOKS:
        if solo is not None and herramienta not in solo:
            continue
        rc, out, err = ejecutar(nombre, entrada)
        d = decision(out)
        if rc == 2 or d == "deny":
            sys.stdout.write(out)
            sys.stderr.write(err)
            return 2 if rc == 2 else 0
        if d == "ask" and pregunta is None:
            pregunta = out
        if err:
            avisos.append(err)
    sys.stderr.write("".join(avisos))
    if pregunta:
        sys.stdout.write(pregunta)
    return 0


if __name__ == "__main__":
    sys.exit(main())
