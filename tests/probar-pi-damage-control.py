"""La extensión damage-control de Pi con hooks falsos: rc 0 deja pasar, rc 2 bloquea y cualquier otro rc
(el hook falló) también bloquea. Necesita un Node que quite tipos (>= 22.6): NODE=/ruta/a/node si no es el del PATH."""
import json, os, subprocess, sys, tempfile
EXT = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'pi', 'extensions', 'damage-control.ts')
NODE = os.environ.get('NODE', 'node')
casos = [(0, 'pasar'), (2, 'bloquear'), (1, 'bloquear'), (3, 'bloquear')]
fallos = 0
with tempfile.TemporaryDirectory() as d:
    ext = os.path.join(d, 'ext.ts')
    open(ext, 'w').write(open(EXT).read().replace('import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";\n',
                                                  'type ExtensionAPI = any;\n'))
    prueba = os.path.join(d, 'prueba.mjs')
    open(prueba, 'w').write(f'''import ext from {json.dumps(ext)};
let h; ext({{ on: (_e, f) => (h = f) }});
const r = await h({{ toolName: "bash", input: {{ command: "ls" }} }}, {{ hasUI: false }});
console.log(JSON.stringify(r ?? null));
''')
    for rc, esperado in casos:
        hook = os.path.join(d, f'hook{rc}.py')
        open(hook, 'w').write(f'import sys\nsys.stderr.write("motivo")\nsys.exit({rc})\n')
        r = subprocess.run([NODE, '--experimental-strip-types', '--no-warnings', prueba], capture_output=True, text=True,
                           env=dict(os.environ, DAMAGE_CONTROL_HOOK=hook))
        salida = json.loads(r.stdout or 'null') if r.returncode == 0 else {'error': r.stderr[-300:]}
        obtenido = 'bloquear' if (salida or {}).get('block') else 'pasar' if salida is None else str(salida)
        ok = obtenido == esperado; fallos += not ok
        print(('ok   ' if ok else 'FALLO'), f'{obtenido:9}', f'hook rc={rc}')
print('fallos:', fallos)
sys.exit(1 if fallos else 0)
