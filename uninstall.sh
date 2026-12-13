#!/bin/bash

# Remove umami. Omarchy runs stock from the next boot; the composed
# tree stays until then, because the running session still uses it.

set -euo pipefail

if pacman -Q umami &>/dev/null; then
  printf 'Umami is package-managed. Finish sudo umami remove and user cleanup, then run sudo pacman -R umami.\n' >&2
  exit 1
fi
if [[ -f /etc/umami/recipe.toml ]]; then
  sudo /usr/lib/umami/bin/umami remove
elif [[ -e /var/lib/umami/recovery.json || -e /var/lib/umami/package-action.json || -e /var/lib/umami/system-plan.json ]]; then
  printf 'A change is unfinished. Inspect sudo umami repair --dry-run before uninstalling.\n' >&2
  exit 1
fi
sudo systemctl disable --now umami-users.path 2>/dev/null || true
sudo rm -f /etc/pacman.d/hooks/90-umami.hook /etc/xdg/autostart/umami.desktop \
  /etc/systemd/system/umami-users.path /etc/systemd/system/umami-users.service
sudo git config --system --unset-all safe.directory /var/lib/umami/tree 2>/dev/null || true
sudo rm -rf /usr/lib/umami
echo "Reboot before cleaning up retired files. Preserve any remaining undo records."
