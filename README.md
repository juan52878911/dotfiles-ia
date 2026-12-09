# dotfiles-ia

Mi configuración de IA en un solo sitio. De momento, Claude Code: hooks, subagentes y las reglas que deben estar siempre en `settings.json`. Los dotfiles (`~/dotfiles`) lo consumen como input del flake.

## Qué hay

| Ruta | Qué es |
|---|---|
| `claude/hooks/damage-control.py` | Suelo de seguridad (patrón *damage-control* de IndyDevDan): bloquea lo irreversible (`rm -rf` amplio, `git push --force`, `reset --hard`, `DROP`, borrado de discos, `curl \| sh`, `find -delete` sobre el home o la raíz, escrituras y lecturas de claves de `~/.ssh` por Bash…, también con `git -C dir` y demás opciones globales y con refspecs `+rama`; si las reglas locales no cargan, avisa) y pregunta antes de lo delicado (`git branch -D`, `terraform destroy`, `docker prune`…). |
| `claude/hooks/datos-privados.py` | Antes de `git commit` o `git push` en repos que no son de Trycore, busca en lo que se va a publicar (líneas añadidas, mensajes y el comando) los términos de `~/.config/dotfiles-ia/ofuscar.txt` y de `~/.config/delega/*/forbidden.txt`, IPs privadas y correos que no sean noreply o de ejemplo, y bloquea. De los términos privados solo dice fichero:línea y tipo. Excepciones del repo en `.ofuscar-permitido`. |
| `claude/hooks/no-cat-grande.py` | Impide volcar ficheros grandes enteros al contexto. |
| `claude/hooks/chrono-primero.py` | En repos con índice de chrono, corta una vez `git blame`, `git log -L` y `git log -- <ruta>` y propone `chrono explain`. |
| `claude/hooks/delega-scan.py` | Antes de `git commit`, `git push` o un `gh` que publica, pasa `delega scan` por lo que sale y bloquea si hay términos prohibidos del perfil. |
| `claude/hooks/delega-pr-gate.py` | Bloquea `gh pr create` desde `delega/*` u `orq/*` sin un `delega integrate` correcto de esa rama en su sha actual. |
| `claude/hooks/despachar.py` | Despachador único de PreToolUse: ejecuta en un solo proceso damage-control, chrono-primero, delega-scan, delega-pr-gate, no-cat-grande, datos-privados y agente-modelo. Gana el primer bloqueo y los mensajes son los de cada hook; los scripts sueltos siguen funcionando. Es lo único que registra `settings-base.json`. |
| `claude/hooks/agente-modelo.py` | Bloquea una llamada a `Agent` sin `model` (salvo `subagent_type: fork`) y recuerda la tabla de modelo y esfuerzo. `AGENTE_MODELO=0` lo desactiva. |
| `claude/hooks/modelo-orquestador.py` | Avisa al arrancar si una sesión orquestadora de delega usa un modelo `[1m]` o un `autoCompactWindow` por encima de 300000 (también en `modelSettings.*`). |
| `claude/agents/` | Subagentes, cada uno con su modelo (Sonnet o Haiku; Opus queda para la sesión principal). |
| `claude/settings-base.json` | Lo que se garantiza en `~/.claude/settings.json`: reglas `deny`, hooks, comodines que se quitan de `allow` y `attribution` vacío (commits y PR sin firmas de Claude). |
| `claude/fusionar-settings.py` | Fusiona lo anterior sin pisar lo que escriben Claude Code, Nod u Orbit. Idempotente. Registra el despachador con la ruta absoluta del Python que lo ejecuta y retira las entradas sueltas que lista `hooks_retirados`. |
| `claude/skills/` | Skills propias: `humanizer-es`, `code-humanizer` y las de animación y diseño de interfaces (`animate`, `animation-performance`, `animation-vocabulary`, `choreograph`, `emil-design-eng`, `gestures`, `improve-animations`, `review-animations`). |
| `pi/extensions/damage-control.ts` | Extensión de Pi que pasa cada herramienta por el hook damage-control y bloquea si el hook falla. Se enlaza en `~/.pi/agent/extensions`. |
| `claude/web-moderna/SKILL.md` | Skill de `web-moderna`: busca en local las 187 guías de Modern Web Guidance (Chrome) fijadas por los dotfiles, sin red ni telemetría, y las combina con el DESIGN.md de plumb. |
| `claude/activar-plugin.py` | Declara un marketplace local de Claude Code y activa su plugin en `~/.claude` y en otros `CLAUDE_CONFIG_DIR` (con `--quitar`, retira uno anterior); lo usa `programs.dotfiles-ia.tokeneconomizer` (TokenEconomizer desde un input del flake, en todas las cuentas y en Pi). |
| `nix/modulo.nix` | Módulo de home-manager (`programs.dotfiles-ia`). Enlaza hooks, agentes, skills y la extensión de Pi. Con `chronoIa.enable`, instala `chrono-ia` (chrono sobre un índice de operaciones de IA: delega, Nod y transcripciones de Claude) y un agente de launchd que lo sincroniza cada 5 min. Con `diseno.plumb.enable`, empaqueta [plumb](https://github.com/juan52878911/plumb) (mantiene la UI fiel a su DESIGN.md, con su binario Rust compilado por Nix), lo activa en Claude Code y retira el nombre anterior (`diseno-studio`). Con `diseno.webModerna.enable`, añade `web-moderna`: las guías de Modern Web Guidance de Chrome como plugin local, con una skill que las busca en los ficheros en vez de llamar a `npx …@latest`. |
| `tests/probar-damage-control.py` | Casos de prueba del hook. |
| `tests/probar-datos-privados.py` | Casos del hook datos-privados con repos y listas inventadas. |
| `tests/probar-despachador.py` | El despachador frente a los hooks sueltos: mismo bloqueo y mismo mensaje, en 10 casos. |
| `tests/probar-fusionar-settings.py` | `fusionar-settings.py`: registra el despachador, retira las entradas antiguas y es idempotente. |
| `tests/probar-hooks-delega.py`, `tests/probar-no-cat-grande.py`, `tests/probar-chrono-primero.py` | Los hooks de delega, no-cat-grande y chrono-primero. |
| `tests/probar-pi-trycore.py`, `tests/probar-pi-damage-control.py` | El envoltorio `pi` se niega en repos de Trycore; la extensión de Pi bloquea si el hook falla. |
| `delega/` | Orquestador de trabajadores de Claude Code en otras cuentas y máquinas (topes, presupuesto, cupo, auditoría). Genérico y sin datos personales: la configuración vive fuera, en `~/.config/delega`. Ver `delega/README.md`. |

## Uso con home-manager

```nix
# flake.nix de los dotfiles
inputs.dotfiles-ia.url = "github:juan52878911/dotfiles-ia";   # en local: git+file:///ruta/al/clon (path: no, su hash incluye .git)

# home.nix
imports = [ dotfiles-ia.homeManagerModules.default ];
programs.dotfiles-ia = {
  enable = true;
  checkout = "/Users/<usuario>/Documents/GitHub/dotfiles-ia";   # editable sin rebuild
};
```

## Reglas locales (no versionadas)

Hosts de producción, rutas de clientes o cualquier cosa de empresa van en
`~/.config/dotfiles-ia/damage-control.local.json`, que el hook lee si existe:

```json
{ "preguntar": [["\\bssh\\s+[^;&|\\n]*\\bmi-servidor-prod\\b", "producción"]],
  "bloquear":  [] }
```

**Datos para análisis, siempre ofuscados.** Ningún dato privado ni de la empresa entra en este repo: ni clientes, ni repos o proyectos internos, ni personas, ni correos (salvo el noreply de GitHub), ni IPs de la LAN, ni hosts internos, ni cifras de gasto, ni rutas personales. Si un análisis necesita alguno, va ofuscado y estable (`cliente-a`, `repo-interno-1`, `10.0.0.x`, `USD X`). El mapeo vive fuera del repo, en `~/.config/dotfiles-ia/ofuscar.txt` (formato de `git filter-repo --replace-text`), y el hook `datos-privados` lo usa como lista de lo que no puede salir.

**Nada de Trycore se versiona aquí ni pasa por Pi/MiniMax.** La configuración de la empresa vive en sus propios repos. El envoltorio `pi` se niega si un remoto del repo actual es de `trycore-co` o `juanbedoya-trycore`, y en delega Pi solo corre en perfiles que lo pongan en `allowed_engines` (por defecto solo `claude`).

## Probar

```bash
DAMAGE_CONTROL_LOCAL=/dev/null python3 tests/probar-damage-control.py
python3 tests/probar-pi-trycore.py
python3 tests/probar-datos-privados.py
python3 tests/probar-despachador.py
python3 tests/probar-fusionar-settings.py
python3 tests/probar-hooks-delega.py
python3 tests/probar-no-cat-grande.py
python3 tests/probar-chrono-primero.py
NODE=<node >= 22.6> python3 tests/probar-pi-damage-control.py
python3 claude/fusionar-settings.py --seco
(cd delega && PYTHONPATH=src python3 -m unittest discover -s tests)
```

Desactivar el hook en una sesión: `DAMAGE_CONTROL=0` en el entorno de Claude Code.
