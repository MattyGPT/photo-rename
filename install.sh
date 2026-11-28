#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="${HOME}/.local/bin"
SYSTEMD_DIR="${HOME}/.config/systemd/user"

mkdir -p "$BIN_DIR" "$SYSTEMD_DIR"

chmod +x "${REPO_DIR}/photo_rename.py"
ln -sfn "${REPO_DIR}/photo_rename.py" "${BIN_DIR}/photo-rename"

cp "${REPO_DIR}/systemd/photo-rename.service" "${SYSTEMD_DIR}/photo-rename.service"
cp "${REPO_DIR}/systemd/photo-rename.timer" "${SYSTEMD_DIR}/photo-rename.timer"

systemctl --user daemon-reload
systemctl --user enable --now photo-rename.timer

echo "Installed photo-rename and enabled 12-hour timer!"
systemctl --user list-timers photo-rename.timer --no-pager
