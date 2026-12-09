#!/usr/bin/env bash
# Instala el temporizador diario de `delega clean --yes` (systemd --user) en la máquina donde corre delega.
# Idempotente. Uso: bash nodes/systemd/instalar.sh   (desinstalar: systemctl --user disable --now delega-clean.timer)
set -euo pipefail
aqui="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
dest="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
mkdir -p "$dest"
cp "$aqui/delega-clean.service" "$aqui/delega-clean.timer" "$dest/"
systemctl --user daemon-reload
systemctl --user enable --now delega-clean.timer
# Sin sesión abierta el temporizador solo corre si el usuario tiene linger: loginctl enable-linger "$USER"
systemctl --user list-timers delega-clean.timer --no-pager
