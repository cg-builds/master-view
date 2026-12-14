#!/bin/sh
# Run by master-runner inside tmux: $1 claude binary, $2 prompt file, $3 Remote Control session name.
# Keeps a shell open after Claude exits so the window can still be read with `tmux attach`.
"$1" --remote-control "$3" "$(cat "$2")"
echo "claude exited with $?; this tmux window stays open. Close it with: exit"
exec "${SHELL:-/bin/bash}" -l
