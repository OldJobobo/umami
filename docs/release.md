# Release checks

Use a full Git checkout. The release tag is `v` followed by the version in `umami/build.py`. The Arch package keeps the commit count and short hash in its version, so pacman can order successive builds of the same release. The installed `BUILD` file contains the complete revision. Keep the version in `packaging/arch/PKGBUILD` synchronized with the Python version string.

## Rebuild the source package

Download the `.src.tar.gz` asset and `SHA256SUMS` into a new directory. This Arch source package includes the prepared PKGBUILD, install script, source metadata and an archive of the exact commit. GitHub's automatic source downloads contain the repository files and lack the full Git history needed by `packaging/build`.

With Arch's `base-devel` installed, run these commands as a regular user in that directory.

```sh
sha256sum --check --ignore-missing SHA256SUMS &&
  bsdtar -xf ./umami-*.src.tar.gz &&
  cd umami &&
  makepkg --verifysource &&
  makepkg
```

Check the resulting package with `pacman -Qip ./umami-*-any.pkg.tar.zst`. On Omarchy, install it with `sudo pacman -U ./umami-*-any.pkg.tar.zst`. This does not select a flavor.

## Package and interpreters

```sh
test -z "$(git status --porcelain)"
git diff --check origin/main...HEAD
shellcheck install.sh uninstall.sh packaging/build packaging/verify
shellcheck -s bash packaging/arch/umami.install
ruff check --select F umami tests bin/umami packaging/compatibility
src=$(packaging/build --source)
test "$(packaging/build --source)" = "$src"
pkg=$(packaging/build)
test "$(packaging/build)" = "$pkg"
packaging/verify "$pkg" python3.11 python3.12 python3.13 python3.14
```

Give `packaging/verify` explicit interpreter paths if needed. With no interpreter arguments it uses `python3`. It extracts the archive into a temporary directory, checks the stamp and installed files, then runs the matching revision's tests against the extracted modules. It runs `namcap` when available. Investigate errors and review dependency warnings. Umami shells out to Git and expects an Omarchy installation.

The build excludes uncommitted edits. The second build compares the archive byte for byte and leaves an existing package alone. Use the same build environment and temporary directory root. Each revision uses a private staging directory under `TMPDIR` or `/tmp`. If it already exists, check for an active build before moving an interrupted one aside.

Keep the previous verified archive and the candidate in separate files. Check the previous package's version with `pacman -Qp` and compare its extracted files against your working installation. Equal version numbers alone are insufficient for older builds. Record both SHA-256 hashes. Test the downgrade in the disposable guest.

## Prepare downloads

1. Build the public binary from the source package in a clean Arch build environment. Arch records the working directory, packager and every installed package in `.BUILDINFO`. A personal workstation build includes that workstation's inventory.
2. Extract the source package twice in fresh environments. In each, set `SOURCE_DATE_EPOCH` to the release commit's Unix timestamp from `git show -s --format=%ct HEAD`. Use the same build path, tools and makepkg configuration. For a build environment without Omarchy, use `makepkg --nodeps`. Check dependencies during installation in the guest.
3. Compare both archives with `cmp`. Inspect `bsdtar -xOf "$pkg" .BUILDINFO` and `pacman -Qip "$pkg"`. Set `pkg` to the public binary for the interpreter checks above, the matrix and the desktop test below.
4. Stage only the verified binary and the matching source package in an empty downloads directory. Run `sha256sum umami-*-any.pkg.tar.zst umami-*.src.tar.gz > SHA256SUMS` there, then `sha256sum --check SHA256SUMS`. Keep local recipes, rollback archives and test logs separate.
5. Check that the tag, package stamp, source commit and release notes agree. If merging changes the release commit, rebuild and repeat verification before publishing.

## Preview parity

```sh
packaging/compatibility "$pkg" --source /usr/share/omarchy \
  --cache /var/cache/pacman/pkg > compatibility.json
```

Use `--collection /path/to/flavors` for an additional collection. The checker pairs a cached Omarchy archive with the settings archive of the same version, release and architecture. Absolute symlinks are redirected into the unpacked tree. Unresolved external targets fail the check. Use trusted archives and recipes.

For each base, compare batch previews to independent full compositions. Outcomes, notes, paths, diffs, hashes and mode bits must agree. Every generated Hyprland file must parse with `luac -p`. The checker also verifies that source contents and modes remain untouched. It reports full-only recipes and optional degradation. A pass establishes parity. Review actual compatibility separately with `umami check --all --strict` or a reviewed baseline for each supported base.

For latency, warm the filesystem once and alternate at least eleven pairs of `plan zen --json` and `plan zen --json --full`, using the same executable, source and recipe. Measure elapsed time including process startup. Compare medians and record host load. The warm Zen target is under 200 ms. A reduction in staged bytes does not directly predict elapsed time.

## Disposable desktop

Use a fresh, headless VM overlay on a frozen stock stable installation. Check that a newer stable Omarchy and its matching settings package are available. Keep the VM bootable and leave the baseline untouched. Run these commands in the guest. Use a real Hyprland session to check a live switch. An SSH shell alone does not inherit its environment.

1. Install the verified previous package with `sudo pacman -U`. Upgrade to the candidate with the same command. Verify `pacman -Qkk umami`, `umami --version` and `umami check --all --collection /usr/share/umami/flavors`.
2. Create the following two small recipes. They exercise the shared configuration without third-party plugin prompts.

```sh
mkdir -p ~/suite/{quiet,second,shared/effects}
cat > ~/suite/shared/effects/recipe.toml <<'GROUP'
[[transform]]
id = "animations"
type = "lua.set"
path = "animations.enabled"
value = false
required = true

[[transform]]
id = "inner-gap"
type = "lua.set"
path = "general.gaps_in"
value = 3
required = true
GROUP
cat > ~/suite/quiet/recipe.toml <<'FIRST'
[flavor]
name = "quiet"
include = ["effects"]
FIRST
cat > ~/suite/second/recipe.toml <<'SECOND'
[flavor]
name = "second"
include = ["effects"]

[[transform]]
id = "gaps"
type = "lua.set"
path = "general.gaps_out"
value = 6
required = true
SECOND
umami check --all --collection ~/suite --strict
sudo umami flavor ~/suite/quiet
```

3. Reboot into the flavor. Confirm both paths in `umami status` point to the composed tree. Verify `hyprctl getoption animations:enabled` is false, `hyprctl getoption general:gaps_in` reports 3 and `hyprctl configerrors` is empty. Software rendering may already disable animations on stock.
4. Run `umami plan ~/suite/second --against active --diff` and `sudo umami flavor ~/suite/second`. Wait for the matching user receipt. Verify `hyprctl getoption general:gaps_out` reports 6 without a reboot. A requested refresh alone is insufficient.
5. Run `omarchy update -y` and record the old and new package versions, hook result and migration output. Verify the active report matches `/var/lib/umami/tree/.flavor/report.json` and the new base. Reboot as directed by the update. Verify the same settings and the current user's receipt.
6. In this disposable guest, save the installed recipe outside `/etc/umami`. Add a deliberately missing required change to the installed recipe.

```sh
sudo cp /etc/umami/recipe.toml /root/umami-working.toml
sudo tee -a /etc/umami/recipe.toml >/dev/null <<'FAILURE'

[[transform]]
id = "missing-test-binding"
type = "bind.replace"
keys = "SUPER + ALT + CTRL + SHIFT + F24"
description = "Required test binding"
action = { focus = "l" }
required = true
FAILURE
sudo umami recompose --hook
umami status --json
```

7. The hook must exit successfully while the last attempt records a failure. Verify the earlier report and current tree survive, and stock is selected for the next boot. Restore the recipe with `sudo cp /root/umami-working.toml /etc/umami/recipe.toml`. Run `sudo umami flavor ~/suite/second` to reselect the verified flavor.
8. Run `sudo umami remove`, reboot and run `sudo umami remove` again if the old tree is still present. Check the stock paths, absence of flavor-owned settings and boot files, `sudo umami repair --dry-run`, and `umami user-sync --remove --dry-run --json`. Verify the previous package can be reinstalled. Upgrade to the candidate again, then run `sudo pacman -R umami`. Check that Python caches belonging to the candidate are gone and recovery records remain. On stock, the package must leave `/etc/omarchy.conf` unchanged and skip the reboot prompt.
9. In a disposable guest with a flavor active, test direct package removal with `sudo pacman -R umami`. Verify that it selects stock for the next boot, prints one reboot notice and leaves the current tree available to the running session. Reboot to confirm the stock path. Shut down and discard only the disposable overlays.

The automated fault tests cover independent edits, interrupted publication and cleanup, per-action undo, missing shell IPC, declined plugin deletion, package receipts, and preservation of user-owned files. Run them alongside the real desktop test.
