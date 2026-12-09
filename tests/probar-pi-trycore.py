import os, re, subprocess, sys, tempfile
NIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'nix', 'modulo.nix')
texto = open(NIX).read()
guion = re.search(r'home\.file\."\.local/bin/pi" = \{.*?text = \'\'\n(.*?)\n\s*\'\';', texto, re.S).group(1)
guion = '\n'.join(l.strip() for l in guion.splitlines())
guion = guion.replace('${cfg.pi.llavero}', 'nada').replace("''$", '$')
guion = re.sub(r'exec \S+/bin/node \S+', 'echo EJECUTA', guion)
casos = [
    ('git@github.com:trycore-co/api.git', 'bloquear'),
    ('https://github.com/juanbedoya-trycore/x', 'bloquear'),
    ('https://github.com/TryCore-Co/x.git', 'bloquear'),
    ('git@github.com:JuanPBedoya/dotfiles-ia.git', 'pasar'),
    ('git@github.com:otra/trycore-co-fan.git', 'pasar'),
    (None, 'pasar'),
]
fallos = 0
with tempfile.TemporaryDirectory() as d:
    pi = os.path.join(d, 'pi')
    open(pi, 'w').write(guion + '\n')
    os.chmod(pi, 0o755)
    for i, (remoto, esperado) in enumerate(casos):
        repo = os.path.join(d, f'r{i}')
        subprocess.run(['git', 'init', '-q', repo], check=True)
        if remoto:
            subprocess.run(['git', '-C', repo, 'remote', 'add', 'upstream', remoto], check=True)
        r = subprocess.run([pi], cwd=repo, capture_output=True, text=True, env=dict(os.environ, MINIMAX_API_KEY='x'))
        obtenido = 'bloquear' if r.returncode == 2 else 'pasar' if 'EJECUTA' in r.stdout else f'rc={r.returncode}'
        ok = obtenido == esperado; fallos += not ok
        print(('ok   ' if ok else 'FALLO'), f'{obtenido:9}', remoto)
print('fallos:', fallos)
sys.exit(1 if fallos else 0)
