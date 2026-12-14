#!/bin/sh
# Install or update master-runner on xps-server as a systemd user service (needs linger for boot:
# `loginctl enable-linger cg`, already on). Run from this folder: sh install.sh
set -eu
here=$(cd "$(dirname "$0")" && pwd)
dest="$HOME/ai-stack/runner"
mkdir -p "$dest" "$HOME/.config/systemd/user" "$HOME/ai-stack/data/runner"
install -m 0755 "$here/runner.py" "$dest/runner.py"
install -m 0755 "$here/start-session.sh" "$dest/start-session.sh"
install -m 0644 "$here/master-runner.service" "$HOME/.config/systemd/user/master-runner.service"
systemctl --user daemon-reload
systemctl --user enable master-runner.service >/dev/null
systemctl --user restart master-runner.service
sleep 1
systemctl --user --no-pager --lines=3 status master-runner.service | sed -n '1,3p;$p'
