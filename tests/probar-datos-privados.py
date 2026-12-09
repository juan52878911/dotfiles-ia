"""Casos del hook datos-privados con repos y listas de prueba. Términos inventados; las IPs y los correos se arman
por partes para que este fichero no dispare el propio hook."""
import json, os, subprocess, sys, tempfile
H = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'claude', 'hooks', 'datos-privados.py')
IP = '192.168.' + '7.9'
GMAIL = 'alguien' + '@' + 'gmail.com'
tmp = tempfile.mkdtemp(prefix='datos-privados-')
ofuscar = os.path.join(tmp, 'ofuscar.txt')
open(ofuscar, 'w').write('Quexotron==>cliente-a\nregex:(?i)\\bproyecto-zeta\\b==>repo-interno-1\nmirepo==>repo-interno-2\n')
os.makedirs(os.path.join(tmp, 'delega', 'perfil'))
open(os.path.join(tmp, 'delega', 'perfil', 'forbidden.txt'), 'w').write('# inventados\nBancoPlata\n')
ENV = dict(os.environ, DATOS_PRIVADOS_OFUSCAR=ofuscar, DATOS_PRIVADOS_PROHIBIDOS=os.path.join(tmp, 'delega', '*', 'forbidden.txt'),
           GIT_AUTHOR_NAME='t', GIT_AUTHOR_EMAIL='t@example.com', GIT_COMMITTER_NAME='t', GIT_COMMITTER_EMAIL='t@example.com')
n = 0


def repo(remoto='git@github.com:alguien/publico.git'):
    global n
    n += 1
    r = os.path.join(tmp, f'r{n}')
    g = lambda *a: subprocess.run(['git', '-C', r, *a], check=True, capture_output=True, env=ENV)
    subprocess.run(['git', 'init', '-q', r], check=True)
    open(os.path.join(r, 'base.txt'), 'w').write('base\n')
    g('add', '.'); g('commit', '-qm', 'base')
    if remoto:
        g('remote', 'add', 'origin', remoto)
        g('update-ref', 'refs/remotes/origin/main', 'HEAD')
    return r, g


def escribir(r, nombre, texto):
    open(os.path.join(r, nombre), 'w').write(texto)


def hook(cwd, cmd):
    ev = {'tool_name': 'Bash', 'tool_input': {'command': cmd}, 'cwd': cwd}
    p = subprocess.run(['python3', H], input=json.dumps(ev), capture_output=True, text=True, env=ENV)
    return ('bloquear' if p.returncode == 2 else 'pasar' if p.returncode == 0 else f'rc={p.returncode}'), p.stderr


casos = []


def caso(nombre, esperado, cwd, cmd, debe=(), nunca=()):
    obtenido, err = hook(cwd, cmd)
    ok = obtenido == esperado and all(d in err for d in debe) and not any(x.lower() in err.lower() for x in nunca)
    casos.append(ok)
    print(('ok   ' if ok else 'FALLO'), f'{obtenido:9}', nombre, '' if ok else err)


r, g = repo(); escribir(r, 'a.txt', 'hola\nel cliente es quexotron\n'); g('add', 'a.txt')
caso('término privado literal', 'bloquear', r, 'git commit -m x', ['a.txt:2', 'término privado'], ['quexotron'])
r, g = repo(); escribir(r, 'a.txt', 'ver Proyecto-Zeta\n'); g('add', 'a.txt')
caso('término privado regex', 'bloquear', r, 'git commit -m x', ['a.txt:1'], ['zeta'])
r, g = repo(); escribir(r, 'a.txt', 'pago de bancoplata\n'); g('add', 'a.txt')
caso('término prohibido de delega', 'bloquear', r, 'git commit -m x', ['término prohibido'], ['bancoplata'])
r, g = repo(); escribir(r, 'a.txt', f'host = "{IP}"\n'); g('add', 'a.txt')
caso('IP privada', 'bloquear', r, 'git commit -m x', ['IP privada', IP])
r, g = repo(); escribir(r, 'a.txt', f'autor {GMAIL}\n'); g('add', 'a.txt')
caso('correo personal', 'bloquear', r, 'git commit -m x', ['correo'])
r, g = repo(); escribir(r, 'a.txt', 'a@example.com JuanPBedoya@users.noreply.github.com git@github.com:x/y noreply@anthropic.com\n'); g('add', 'a.txt')
caso('correos de ejemplo y noreply', 'pasar', r, 'git commit -m x')
r, g = repo('git@github.com:trycore-co/api.git'); escribir(r, 'a.txt', 'quexotron\n'); g('add', 'a.txt')
caso('repo de Trycore: no actúa', 'pasar', r, 'git commit -m x')
r, g = repo('https://github.com/juanbedoya-trycore/x'); escribir(r, 'a.txt', f'{IP}\n'); g('add', 'a.txt')
caso('repo de juanbedoya-trycore: no actúa', 'pasar', r, 'git commit -m x')
r, g = repo('git@github.com:alguien/mirepo.git'); escribir(r, 'a.txt', 'cambios en mirepo\n'); g('add', 'a.txt')
caso('el nombre del propio repo no cuenta', 'pasar', r, 'git commit -m x')
r, g = repo(); escribir(r, 'a.txt', f'{IP}\n'); escribir(r, '.ofuscar-permitido', IP.replace('.', '\\.') + '\n'); g('add', '.')
caso('IP en .ofuscar-permitido', 'pasar', r, 'git commit -m x')
r, g = repo(); escribir(r, 'a.txt', 'nada raro\n'); g('add', 'a.txt')
caso('diff limpio', 'pasar', r, 'git commit -m "arreglo"')
caso('mensaje con término privado', 'bloquear', r, 'git commit -m "para Quexotron"', ['el comando'], ['quexotron'])
caso('git -C con término', 'pasar', tmp, f'git -C {r} status')
r2, g2 = repo(); escribir(r2, 'a.txt', 'quexotron\n'); g2('add', 'a.txt')
caso('git -C commit', 'bloquear', tmp, f'git -C {r2} commit -m x', ['a.txt:1'])
r, g = repo(); escribir(r, 'base.txt', 'quexotron\n')
caso('commit -am con cambio sin stage', 'bloquear', r, 'git commit -am x', ['base.txt:1'])
caso('commit sin -a ignora lo no staged', 'pasar', r, 'git commit -m x')
r, g = repo(); escribir(r, 'a.txt', 'quexotron\n'); g('add', 'a.txt'); g('commit', '-qm', 'x')
caso('push de un commit con término', 'bloquear', r, 'git push origin main', ['a.txt:1'], ['quexotron'])
r, g = repo(); escribir(r, 'a.txt', 'limpio\n'); g('add', 'a.txt'); g('commit', '-qm', f'ver {IP}')
caso('push con IP en el mensaje', 'bloquear', r, 'git push', ['mensaje del commit'])
r, g = repo(); escribir(r, 'viejo.txt', 'quexotron\n'); g('add', '.'); g('commit', '-qm', 'x'); g('update-ref', 'refs/remotes/origin/main', 'HEAD')
g('rm', '-q', 'viejo.txt'); g('commit', '-qm', 'quita viejo')
caso('push que borra un fichero con término', 'pasar', r, 'git push')
r, g = repo(); g('commit', '--allow-empty', '-qm', 'quexotron'); g('update-ref', 'refs/remotes/origin/main', 'HEAD')
caso('push de lo que ya está en el remoto', 'pasar', r, 'git push')
caso('otra orden', 'pasar', r, 'echo quexotron')
caso('fuera de un repo', 'pasar', tmp, 'git commit -m quexotron')
print('fallos:', casos.count(False))
sys.exit(1 if False in casos else 0)
