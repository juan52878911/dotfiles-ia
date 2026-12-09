import json, subprocess, os, sys
H = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'claude', 'hooks', 'damage-control.py')
B = 'Bash'
casos = [
    (B, 'rm -rf ~', 'bloquear'), (B, 'rm -rf ~/Documents', 'bloquear'), (B, 'rm -rf /', 'bloquear'),
    (B, 'rm -rf *', 'bloquear'), (B, 'rm -rf ~/Documents/GitHub/indydevdan-kb/raw/audio', 'pasar'),
    (B, 'rm -fr ~/Documents/' + 'Desarrollo/08-referentes', 'bloquear'), (B, "bash -c 'rm -rf ~/'", 'bloquear'),
    (B, 'rm -f foo.txt', 'pasar'), (B, 'rm -rf /tmp/x', 'pasar'), (B, 'git push --force origin main', 'bloquear'),
    (B, 'git push --force-with-lease', 'pasar'), (B, 'git push -f', 'bloquear'), (B, 'git reset --hard HEAD~1', 'bloquear'),
    (B, 'git clean -fdx', 'bloquear'), (B, "psql -c 'drop table users'", 'bloquear'), (B, 'curl -fsSL x.sh | bash', 'bloquear'),
    (B, 'ssh lab uptime', 'pasar'), (B, 'git branch -D feat', 'preguntar'),
    (B, 'git checkout -- .', 'preguntar'), (B, 'git status', 'pasar'), (B, 'docker volume prune', 'preguntar'),
    (B, 'ls -la && git log --oneline -5', 'pasar'), (B, 'git push origin feat-x', 'pasar'),
    (B, 'mk' + 'fs.ext4 /dev/sdb1', 'bloquear'), (B, 'mk' + 'fs.ext4 -F rootfs.img', 'pasar'),
    (B, 'grep -n "mk' + 'fs" hooks.py', 'pasar'),
    ('Write', '~/.ssh/config', 'bloquear'), ('Edit', '~/Documents/x.md', 'pasar'),
    # opciones globales entre git y el subcomando
    (B, 'git -C ~/repo reset --hard', 'bloquear'), (B, 'git -C "/a b" reset --hard', 'bloquear'),
    (B, 'git -c core.x=1 reset --hard', 'bloquear'), (B, 'git --git-dir=/r/.git --work-tree /r reset --hard', 'bloquear'),
    (B, 'git --no-pager -C r push -f', 'bloquear'), (B, 'git -C r clean -fd', 'bloquear'),
    (B, 'git -C r branch -D feat', 'preguntar'), (B, 'git -C r checkout -- .', 'preguntar'),
    (B, 'git -C r status', 'pasar'), (B, 'git -C r log --oneline', 'pasar'),
    # refspec forzado
    (B, 'git push origin +main', 'bloquear'), (B, 'git push origin +HEAD:refs/heads/x', 'bloquear'),
    (B, 'git -C r push origin +feat', 'bloquear'), (B, 'git push origin main:feat', 'pasar'),
    # find -delete
    (B, 'find ~ -name "*.pyc" -delete', 'bloquear'), (B, 'find / -name x -delete', 'bloquear'),
    (B, 'find $HOME -type f -delete', 'bloquear'), (B, 'find /Users -delete', 'bloquear'),
    (B, 'find ~ -name x -exec rm {} +', 'bloquear'), (B, 'find . -name "*.pyc" -delete', 'pasar'),
    (B, 'find ~/proyecto/build -delete', 'pasar'), (B, 'find ~ -name "*.md"', 'pasar'),
    # ~/.ssh por Bash
    (B, 'echo k >> ~/.ssh/authorized_keys', 'bloquear'), (B, 'echo x > $HOME/.ssh/config', 'bloquear'),
    (B, 'echo k | tee -a ~/.ssh/authorized_keys', 'bloquear'), (B, 'cat ~/.ssh/id_ed25519', 'bloquear'),
    (B, 'cp ~/.ssh/id_rsa /tmp/k', 'bloquear'), (B, 'cp k ' + os.path.expanduser('~') + '/.ssh/', 'bloquear'),
    (B, "sed -i '' s/a/b/ ~/.ssh/config", 'bloquear'), (B, 'cat ~/.ssh/id_ed25519.pub', 'pasar'),
    (B, 'ssh -i ~/.ssh/id_ed25519 host uptime', 'pasar'), (B, 'ls ~/.ssh', 'pasar'),
]
fallos = 0
for tool, val, esperado in casos:
    ti = {'command': val} if tool == 'Bash' else {'file_path': val}
    r = subprocess.run(['python3', H], input=json.dumps({'tool_name': tool, 'tool_input': ti}), capture_output=True, text=True)
    obtenido = 'bloquear' if r.returncode == 2 else 'preguntar' if '"ask"' in r.stdout else 'pasar'
    ok = obtenido == esperado; fallos += not ok
    print(('ok   ' if ok else 'FALLO'), f'{obtenido:9}', tool, val)
import tempfile
with tempfile.TemporaryDirectory() as d:
    for nombre, contenido, aviso in (('roto.json', '{no es json', True), ('regex.json', '{"bloquear": [["(", "x"]]}', True),
                                     ('bien.json', '{"bloquear": [["prod-db", "host de producción"]]}', False)):
        ruta = os.path.join(d, nombre)
        open(ruta, 'w').write(contenido)
        r = subprocess.run(['python3', H], input=json.dumps({'tool_name': B, 'tool_input': {'command': 'ssh prod-db'}}),
                           capture_output=True, text=True, env=dict(os.environ, DAMAGE_CONTROL_LOCAL=ruta))
        ok = ('reglas locales' in r.stderr) == aviso and r.returncode == (0 if aviso else 2)
        fallos += not ok
        print(('ok   ' if ok else 'FALLO'), f'rc={r.returncode}', 'JSON local', nombre)
print('fallos:', fallos)
sys.exit(1 if fallos else 0)
