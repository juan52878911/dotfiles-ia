#!/usr/bin/env python3
"""PreToolUse(Agent): bloquea un agente lanzado sin `model`; sin modelo explícito hereda el de la sesión
(a menudo el más caro). Excepción: subagent_type "fork", que siempre corre en el modelo de la sesión.
Desactivar para una sesión: AGENTE_MODELO=0 en el entorno de Claude Code."""
import json
import os
import sys

MENSAJE = """agente-modelo bloqueó el agente: no fija `model`. Elige modelo y esfuerzo según la tarea y vuelve a lanzarlo:
  Buscar o entender código repartido (Explore) · Haiku o Sonnet · esfuerzo low
  Resumir, clasificar, triar · Haiku · low
  Implementación acotada con tests · Sonnet · medium
  Diseño, depuración difícil, revisar antes de fusionar, infraestructura · Opus · high
  Análisis grande que pida el usuario · Fable, un solo agente y con tope · high
Pon `model` (y `effort`) en la llamada. Un fork (subagent_type "fork") no lo necesita."""
DECIRLO = " Dile al usuario en una línea qué elegiste y por qué."   # solo en sesiones con persona delante


def main():
    if os.environ.get("AGENTE_MODELO") == "0":
        return 0
    try:
        ev = json.load(sys.stdin)
    except (ValueError, UnicodeDecodeError):
        return 0
    if ev.get("tool_name") not in ("Agent", "Task"):
        return 0
    ti = ev.get("tool_input") or {}
    if ti.get("model") or ti.get("subagent_type") == "fork":
        return 0
    # un trabajador de delega (DELEGA_JOB_ID) corre sin nadie delante: no hay a quién decírselo
    print(MENSAJE + ("" if os.environ.get("DELEGA_JOB_ID") else DECIRLO), file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
