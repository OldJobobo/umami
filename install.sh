#!/bin/bash

# Install umami and a recipe on this machine (prototype installer).
#
#   ./install.sh examples/zen
#
set -euo pipefail

src=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
recipe_dir=${1:-}

if [[ -z $recipe_dir || ! -f $recipe_dir/recipe.toml ]]; then
  echo "Usage: ./install.sh <recipe-dir containing recipe.toml>" >&2
  exit 1
fi

if pacman -Q umami &>/dev/null; then
  printf 'Umami is package-managed. Build with packaging/build and install the printed archive with sudo pacman -U.\n' >&2
  exit 1
fi

recipe_dir=$(realpath -- "$recipe_dir")
"$src/bin/umami" plan "$recipe_dir" --json --summary
sudo install -d -m 755 /usr/lib/umami/bin /usr/lib/umami/umami
sudo install -m 755 "$src/bin/umami" /usr/lib/umami/bin/
sudo install -m 644 "$src"/umami/*.py /usr/lib/umami/umami/

revision=$(git -C "$src" rev-parse --verify HEAD 2>/dev/null || echo unknown)
if [[ -n $(git -C "$src" status --porcelain 2>/dev/null) ]]; then revision="dirty-$revision"; fi
version=$(sed -n 's/^VERSION = "\([^"]*\)"$/\1/p' "$src/umami/build.py")
printf '%s %s\n' "$version" "$revision" | sudo tee /usr/lib/umami/BUILD >/dev/null

sudo install -D -m 644 "$src/system/90-umami.hook" /etc/pacman.d/hooks/90-umami.hook
sudo install -D -m 644 "$src/system/umami-login.desktop" /etc/xdg/autostart/umami.desktop
sudo install -D -m 644 -t /etc/systemd/system "$src/system/umami-users.path" "$src/system/umami-users.service"
sudo systemctl daemon-reload

sudo /usr/lib/umami/bin/umami flavor "$recipe_dir"
