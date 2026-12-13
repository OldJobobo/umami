# Umami Flavors

Keep your desktop changes through Omarchy updates. A flavor is a recipe for settings, key bindings, bar layout, plugins and patches to Omarchy's own files. Umami applies your recipe to a separate copy of stock Omarchy and rebuilds that copy when Omarchy updates.

Each change checks for a setting, key chord or line of code before editing it. If an optional change no longer fits, Umami skips it and tells you why. If a required change fails during an update, the current session keeps its files and Umami tries to select stock for the next boot.

Umami is an unofficial Omarchy add-on. It needs Omarchy, Git and Python 3.11 or newer. [Read the 0.2.0 changes and upgrade notes](CHANGELOG.md).

## First preview

From a checkout, try the bundled recipes without installing anything. With the package installed, use `umami` in place of `bin/umami`.

```sh
bin/umami plan zen
bin/umami plan zen --diff
bin/umami check --all
```

A preview builds in a temporary directory. It checks the recipe against the installed Omarchy files and looks up installed packages. It leaves your desktop, user preferences and package database alone. A successful preview can still require packages, plugin consent or a live Hyprland check.

## Install or upgrade

Keep the previous package for rollback. Installing the package alone leaves your current flavor in place.

### From a release

Download the Arch package ending in `-any.pkg.tar.zst` and `SHA256SUMS` from the same [release](https://github.com/OldJobobo/umami/releases). Put only those two files in a new directory and run the following there.

```sh
sha256sum --check --ignore-missing SHA256SUMS &&
  sudo pacman -U ./umami-*-any.pkg.tar.zst
```

### From Git

Build from a full Git clone on Arch with `base-devel`. The build uses the current commit and prints the path to the archive. For a source package download, follow the [source package instructions](docs/release.md#rebuild-the-source-package).

```sh
pkg=$(packaging/build) &&
  packaging/verify "$pkg" &&
  sudo pacman -U "$pkg"
```

### After installation

```sh
umami --version
umami status
umami check --all
```

To try Zen, inspect `umami plan zen --diff` first. Run `sudo umami flavor zen` only when you want to switch. Review recipes that run code as carefully as a package you would install.

If Omarchy is dev-linked, run `omarchy dev unlink` before switching.

Reboot when moving from stock Omarchy to a flavor. Between active flavors, Umami requests a live reload. Run `umami status` from the desktop to check that Hyprland, the shell and your user settings finished. A separate user prompt handles plugins and suites.

## Return to stock

- `sudo umami disable` selects stock for the next boot and keeps the flavor for `sudo umami enable`.
- `sudo umami remove` restores owned machine changes and offers to uninstall packages that Umami installed. It checks dependencies and lists the proposed removal. `--yes` answers the package question only.
- Each user reviews their own plugins and suites. Choose **Keep** to take ownership across later flavor changes and pin updates. Review again with `umami user-sync --remove --review`. A user who is signed out gets cleanup at the next stock login. Preview with `umami user-sync --remove --dry-run`.
- Reboot if the current session still uses the tree. A later update or another `sudo umami remove` cleans up the retired files. A separate dev checkout stays linked.
- To uninstall Umami itself, finish removal and any user cleanup first, then run `sudo pacman -R umami`. Preserve any remaining undo records until you have verified the result.

Before switching or removing, Umami requests a Snapper snapshot. Check the reported subvolume and number. A snapshot of `/` may leave a separate home subvolume untouched. If the snapshot was unavailable, Umami reports that outcome. The undo records only cover changes Umami recorded.

## Flavors that come with it

| Flavor | What it is |
| --- | --- |
| [`zen`](examples/zen/recipe.toml) | Quiet and keyboard-first: the Vantablack theme, no animations, blur or shadows, square gapless tiles that share their borders like tmux panes, vim keys, a which-key guide, and a calmer bar |
| [`shibumi`](examples/shibumi/recipe.toml) | HANCORE's Shibumi Shell, installed as a package, with the Solitude theme and softly rounded windows to match |
| [`mac-switcher`](examples/mac-switcher/recipe.toml) | For people coming from macOS: a dock, Spotlight on Super+Space, Alt+Tab, a menu bar with the clock on the right, and a light theme |
| [`command-palette`](examples/command-palette/recipe.toml) | The Omarchy menu replaced by Keystroke, a Raycast-style palette, without changing any Omarchy file |
| [`company`](examples/company/recipe.toml) | Omarchy as an employer might hand it out: a theme put back at every login, keys and a setting users can't override, a widget that isn't there |
| [`server`](examples/server/recipe.toml) | For a machine that runs services: boots to a console instead of the desktop, never sleeps, runs SSH (keys only), Tailscale and Docker, turns off Bluetooth and printing, and installs tools for disks, temperatures, backups and the network. Start the desktop when a screen is plugged in, and it's a quiet one |

Each recipe's comments say what it changes and which keys move.

## Everyday use

| Goal | Command |
| --- | --- |
| Check this session, next boot, active build and last attempt | `umami status` |
| Compare a recipe with the published tree | `umami plan zen --against active --diff` |
| See files and permission changes against stock | `umami plan zen --files` |
| Trace a change back to its recipe | `umami explain zen no-animations` |
| Make a self-contained copy to edit | `umami export zen --out ./my-zen` |
| Apply the edited copy | `sudo umami flavor ./my-zen` |
| Inspect unfinished machine changes | `sudo umami repair --dry-run` |
| Retry a failed user setup | `umami user-sync` |
| Answer pending plugin questions | `umami user-sync --review` |

Names resolve first in `~/.config/umami/flavors`, then in the bundled flavors. A checkout uses `examples/` for its bundled recipes. Use an explicit path like `./my-zen` to select a directory elsewhere. The name in `[flavor]` identifies the flavor in reports. Give your copy its own name before switching. Reapply edits with `sudo umami flavor ./my-zen` to update the installed copy in `/etc/umami`.

## After an Omarchy update

The pacman hook recomposes the installed recipe. Optional changes can be skipped while the rest applies. If a required change fails, the last published tree remains available to the running session. Umami tries to select stock for the next boot. Confirm the boot target in `umami status`.

```sh
umami status
umami explain /etc/umami
umami plan ./my-zen --source /usr/share/omarchy --diff
```

`explain` shows where each change came from, which diff variant applied and which settings need checking in Hyprland. For a stale patch it looks for exact evidence or tests an alternative with the same ID from another flavor. A suggestion still needs review. Compare the actual behavior before retiring a change. Edit the source recipe, preview again and reapply it.

If an update arrives during another machine change, the hook records a pending update and returns to pacman. After that change finishes, check `umami status`. Run `sudo umami recompose` if the pending update remains.

An interrupted package update can stop before the hook runs. `umami status` compares installed Omarchy and settings versions with those recorded for the tree. A mismatch appears in `base_changes` in JSON. Finish the system update first, then run `umami repair --dry-run`. Recompose only if the mismatch remains.

### Recover an interrupted switch

1. Run `umami status` in the affected desktop session. The active flavor and the last attempted switch can differ.
2. Run `sudo umami repair --dry-run` to inspect the machine journal. Check the operation, paths and suggested actions.
3. Run `sudo umami repair` for the verified steps and inspect status again. A staged rollback or completed package transaction can require another check. Umami leaves independent edits in place and asks for review when it cannot prove that a retry is safe.
4. Use `umami refresh` to retry a failed shell refresh. A successful `umami user-sync` can finish settings while an earlier shell failure still needs attention.

Root checks machine state. Each user keeps their own private sync and undo records. One user's completion cannot confirm another user's session.

## Writing a flavor

A recipe is a TOML file. This one starts each user on Tokyo Night, tightens the gaps around windows and frees the weather key:

```toml
[flavor]
name = "mine"

[defaults]
theme = "Tokyo Night"

[[transform]]
id = "tight-gaps"
type = "lua.set"
path = "general.gaps_out"
value = 4

[[transform]]
id = "no-weather-key"
type = "bind.remove"
keys = "SUPER + CTRL + ALT + W"
```

Save it as `~/.config/umami/flavors/mine/recipe.toml`, check it with `umami plan ~/.config/umami/flavors/mine/recipe.toml`, and start it with `sudo umami flavor mine`.

### Shared changes

Put a group in `shared/<group>/recipe.toml` next to your flavor directories. The bundled [reduced effects group](examples/shared/reduced-effects/recipe.toml) is used by both Zen and Server. A group contains only `[[transform]]` and `[[plugin]]` tables. Its source paths are relative to the group.

```toml
[flavor]
name = "reading"
include = ["reduced-effects"]
exclude = ["reduced-effects:no-blur"]
```

Groups apply in list order, then local changes apply. Resolve a duplicate ID, overlapping binding, setting, JSON key or competing plugin pin explicitly. Exclude the old change with `group:id` or the plugin with `group:plugin:id` before adding your replacement. The consuming recipe must opt into code even when a group supplies it. A group cannot include another group.

Use `umami export reading --out ./portable` to copy a flavor and its selected groups. Export and installation copy the recipe directory and group assets, excluding Git internals. Keep unrelated private files outside these folders. The embedded `shared/` directory travels with the copy. Later edits to the original collection need a new export or switch.

### Check a collection

```sh
umami check --all --collection ./flavors
umami check --all --collection ./flavors --json --summary > reviewed.json
umami check --all --collection ./flavors --source ./next-omarchy --baseline reviewed.json --strict
```

Only use a baseline whose issues you have reviewed. The comparison matches flavor directories and change IDs, reports new and cleared issues, and names changed fallback selections. `--strict` fails on new degradation, including stale built-in edits and missing baseline flavors during `--all`. A required failure always blocks. Without a baseline, every current issue counts. Omit `--collection` to use the usual search directories.

### Declarative flavors, and flavors that run code

A flavor is declarative unless its `[flavor]` table says `code = true`. A declarative recipe is data: umami checks it and turns it into configuration itself, the way Omarchy treats a theme, and nothing in it runs as written. Declarative recipes can use:

- `lua.set` on how windows look and are laid out (`general`, `decoration`, `animations`, `dwindle`, `master`, `scrolling`, `group`, `misc`) and how the keyboard, touchpad and cursor behave (`input`, `cursor`), with plain values. Your own `~/.config/hypr/input.lua` loads after the flavor and wins
- `bind.remove`, and `bind.add` or `bind.replace` with an `action`: `focus` or `swap` (`l`, `r`, `u`, `d`), `layout` (a layout message), `omarchy` (an Omarchy command with plain arguments), `menu` or `panel`
- `shell.plugins.remove` and `[defaults.bar] remove` of bar widgets, panels, overlays and menus (not services such as the lock screen or idle)
- `window.rule`: where and how windows open and how they look, through Omarchy's own `o.window`
- `plugin.hypr`, which loads a Hyprland Lua file that one of the recipe's own plugins ships (`plugin = "<id>"`, `file = "hypr/x.lua"`), from the user's install of it. It loads only if the user said yes to the plugin, and it runs as that user inside Hyprland, never as root. The code is the plugin's, not the flavor's.
- `[defaults]`, `[locked]`, `[system]`, `[[plugin]]`, `[[package]]` and `[[suite]]`

Everything else runs code someone wrote: diffs, patches, replaced or wrapped commands, added or removed files, raw Lua, a binding that runs a shell command or raw Lua, and removing a service. A recipe that uses any of these must say `code = true`, and `umami plan` says so on its first line. Omarchy also runs through sudo, so trust a flavor that runs code the way you'd trust a package: install it from a signed package, never from a bare URL.

### Defaults: where users start

```toml
[defaults]
theme = "Vantablack"

[defaults.bar]
remove = ["omarchy.menu"]                                         # omarchy plugin disable
add = [{ id = "omarchy.tailscale", section = "right" }]           # omarchy bar put
move = [{ id = "omarchy.clock", section = "left", index = 0 }]    # omarchy bar move
set = [{ id = "omarchy.clock", key = "format", value = "HH:mm" }] # omarchy bar set
```

Defaults live in each user's own settings. umami applies them once, at the user's first login on the flavor, through Omarchy's own commands, and again only if a new version of the flavor changes a value. A theme or bar layout the user picks afterwards stays. Each bar entry is tracked on its own, so a changed entry is applied again without the others, and a widget this Omarchy doesn't have is skipped.

The other settings Omarchy has a command for work the same way, in `[defaults]` or `[locked]`:

```toml
[defaults]
font = "Iosevka Nerd Font"            # omarchy font set
background = "wallpaper.jpg"          # omarchy theme bg set: a file beside the recipe
terminal = "foot"                     # omarchy default terminal
browser = "firefox"                   # omarchy default browser
editor = "nvim"                       # omarchy default editor
text_size = 14                        # omarchy display text size
power_profile = "performance"         # omarchy powerprofiles set, on AC power
idle = { screensaver = 0, lock = 300 } # seconds; 0 turns it off

[defaults.apps]
hide = ["YouTube", "WhatsApp"]        # out of the app launcher
webapps = [{ name = "Wiki", url = "https://wiki.example.com", icon = "https://wiki.example.com/icon.png" }]
tuis = [{ name = "Disk usage", command = "ncdu /", style = "float", icon = "disk" }]  # requires code = true

[defaults.apps.open]                  # what opens a kind of file or link (xdg-mime)
"application/pdf" = "org.gnome.Papers.desktop"
```

A hidden launcher gets `NoDisplay=true` in the user's own copy, so it still opens the files it handles; web apps and TUIs are added with `omarchy-webapp-install` and `omarchy-tui-install`, and a launcher the user already has by that name is left alone. An app for `open` that isn't installed is skipped until it is. `umami remove` puts each setting back unless the user changed it since, shows the hidden launchers again, removes what it added, and gives each file type back to the app that opened it before.

### Locks: what users can't change

A flavor can also lock things, for a company that wants some features simply not there:

```toml
[locked]                  # put back at every login
theme = "Tokyo Night"

[[transform]]             # loaded after the user's ~/.config/hypr files, so it wins
id = "no-screen-recording"
type = "bind.remove"
keys = "ALT + PRINT"
locked = true
```

| | Default | Locked |
| --- | --- | --- |
| Widgets and panels | `[defaults.bar] remove`: switched off once, and can be turned back on | `shell.plugins.remove`: taken out of Omarchy, with nothing to turn back on |
| Theme, bar and settings | `[defaults]`: applied once | `[locked]`: put back at every login |
| Settings, keys and window rules | loaded before `~/.config/hypr`, so the user wins | `locked = true` on `lua.set`, `lua`, `bind.*`, `window.rule` or `plugin.hypr`: loaded after it, so the flavor wins |

The first time a lock changes something, umami records what it replaced, and `umami remove` puts that back. `umami plan` and `umami status` list what is locked, so a missing feature reads as a decision rather than a fault. A widget the flavor removed answers `omarchy plugin enable` with "this machine's flavor removes it". A lock holds against Omarchy's settings, bar, menus and commands. It is not a security boundary: anyone with sudo can switch the flavor off. For that, give people accounts without admin rights.

### Over the theme

A flavor's settings normally load before the theme's, so a theme that sets its own border size or gaps replaces the flavor's. With `over_theme = true` (on `lua.set` and `lua`), a setting loads right after the theme's and still before the user's `~/.config/hypr` files: it wins over the theme, and the user still wins over it. Zen uses it so its seamless borders hold under any theme:

```toml
[[transform]]
id = "seamless-gaps-in"
type = "lua.set"
path = "general.gaps_in"
value = -1
over_theme = true
```

If Omarchy's `omarchy.lua` has no theme line to follow, the setting loads with the flavor's others, and `umami plan` says that a theme still wins.

### Plugins

```toml
[[plugin]]
id = "evindor.keystroke"
repo = "https://github.com/evindor/keystroke"
commit = "0c74f2dd7466f25faf2cda4a39697f237afbe774"   # the full commit the marketplace validated
section = "left"                                     # optional bar placement
index = 0
```

Marketplace plugins are installed for each user, the way `omarchy plugin add` would install them, and never into the composed Omarchy. There they would count as first-party, and the shell grants a first-party plugin every capability its manifest asks for. As user plugins they get none.

Nothing is installed without the user's yes. At login, plugins the user hasn't decided on open a terminal with Omarchy's own plugin warning and a Yes/No question, and a no is remembered. After a yes, umami checks the URL with `omarchy-git-url-check`, clones the repository at exactly the pinned commit, checks the manifest's id, runs `omarchy-plugin-validate`, moves the plugin into `~/.config/omarchy/plugins`, and enables it with its placement. A plugin you remove stays removed, one you installed yourself is left alone, and a new pin updates only what umami installed.

A plugin that needs a step of its own after install, such as which-key adding its block to `~/.config/hypr/bindings.lua`, can name the script it ships for that:

```toml
[[plugin]]
id = "huacnlee.which-key"
repo = "https://github.com/huacnlee/omarchy-which-key"
commit = "a80451064fb1f354cb86ecad0a3d610218e75bd5"
setup = "scripts/enable-integration"      # run once, as the user, after their yes
teardown = "scripts/disable-integration"  # run before umami removes the plugin
```

The script must be inside the plugin, from the user's install of it, so the code that runs is the plugin's, as with `plugin.hypr`. If the teardown fails, the plugin stays rather than leave its setup pointing at files that are gone. Plugins keep their own settings in different places (a bar entry, their own file), so umami sets only what goes through the bar, with `[defaults.bar] set`.

### Packages and plugin suites

```toml
[[package]]
name = "shibumi-shell"            # from a pacman repository this machine already uses

[[suite]]
id = "shibumi"
package = "shibumi-shell"         # one of this recipe's [[package]]s
command = "shibumi-shell"         # must belong to that package
install = ["install", "--yes"]
update = ["update", "--yes"]      # when the package version changes
uninstall = ["uninstall", "--yes"] # offered when a flavor without it takes over
```

A flavor can also leave out apps Omarchy installed:

```toml
[[package]]
name = "libreoffice-fresh"
remove = true
```

`sudo umami flavor` lists them, with any dependencies that go along, and asks before removing them (`--yes` skips the question). Only an app installed on its own goes, never one something else needs, and an app the machine doesn't have is skipped. Omarchy's updates don't put a removed app back. umami records each one: switching to a flavor that keeps it reinstalls it, and `umami remove` reinstalls them all.

Some shells and plugin sets ship as a pacman package with their own installer. `sudo umami flavor` installs a recipe's packages before it changes anything else, and only from a repository in `pacman.conf`, whose signatures pacman checks. umami never installs from the AUR, a file or a URL. A package no repository has stops the switch and leaves the current flavor as it was. Packages stay when another flavor takes over, since other software may need them.

A `[[suite]]` runs that package's installer as each user. It is asked about together with the flavor's plugins, under Omarchy's plugin warning, and nothing runs before a yes. The command must belong to the named package (`pacman -Qo`), so the code that runs is the package's, and the recipe only names its steps. When a package update changes the version, the next login runs `update`. Switching to a flavor without the suite offers its `uninstall` once.

### The machine: `[system]`

```toml
[system]
boot = "console"                  # a text login; sudo systemctl start sddm starts the desktop
sleep = false                     # never suspend: not on idle, the lid or a key

groups = ["docker"]               # the machine's users join these
timezone = "Europe/Amsterdam"
channel = "stable"                # checked, not switched
firewall = { allow = ["80/tcp", "443/tcp"] }  # opened with ufw
wake_on_lan = true                # wakes on a magic packet, through any wired card that can

[system.services]
enable = ["sshd", "tailscaled", "docker"]   # enabled and started
disable = ["bluetooth", "cups"]             # disabled and stopped
```

`sudo umami flavor` applies these after the flavor composes, and records what each was before. A service must already be installed, by Omarchy or one of the recipe's `[[package]]`s, or the switch stops before anything changes. `sleep = false` writes a drop-in to `/etc/systemd/logind.conf.d` and Omarchy's own `/etc/systemd/sleep.conf.d/omarchy-sleep-disabled.conf`, so the system menu leaves out Suspend and Hibernate too; the lid setting takes effect from the next boot. If Omarchy already wrote that file, on hardware that can't sleep, umami never deletes it. `groups` adds every account with a login shell, from its next login, and anyone created later as they are created (the `umami-users.path` unit watches `/etc/passwd`); someone taken out of a group by hand stays out. `firewall` opens each port with `ufw allow` unless a rule for it is already there, and only the ports umami opened close again. `wake_on_lan` adds a drop-in to systemd's default `.link` settings, so it holds from the next boot, and turns it on now with `ethtool`. `channel` is only checked: a switch updates the whole system, so umami says which command to run.

Enabling `sshd` turns password logins off first, the way `omarchy-setup-security-sshd` does, and checks with `sshd -T` that sshd really applies it; if another config overrides it, sshd stays off. Port 22 opens in the firewall, rate limited. Authorize a key with `omarchy-setup-security-sshd`.

Switching to another flavor undoes what it doesn't also set, and `umami remove` undoes all of it: each service goes back to how it was, the boot target and sleep come back, and umami's sshd and firewall settings go. A service the flavor started is disabled but not stopped, so an SSH or Tailscale session running the removal isn't cut off; it stops at the next boot.

### Translated strings and menu entries

Use `json.add` for top-level literal keys in a JSON or JSONC object. `menu.add` targets Omarchy's menu, keeps its comments and places a group of entries before or after an existing menu ID. Both require `code = true`. Missing anchors and already occupied keys make the edit stale.

```toml
[flavor]
name = "tools"
code = true

[[transform]]
id = "tools-menu"
type = "menu.add"
before = "setup.default"
entries = { "setup.tools" = { label = "Tools", action = "omarchy-menu" } }

[[transform]]
id = "tools-label"
type = "json.add"
file = "default/i18n/en/menu.json"
entries = { "setup.tools" = { label = "Tools" } }
```

When a command patch and its menu entry need to apply together, attach one or more `[[transform.edits]]` tables under a `diff`. Each edit uses the fields above except `id`. An optional `for_source` selects a specific variant. Keep edited JSON files out of the patch itself. Umami checks the patch and all its selected edits before applying that variant.

```toml
[[transform]]
id = "tools"
type = "diff"
sources = ["tools.diff", "tools-older.diff"]
satisfied_if = { file = "bin/omarchy-tools", contains = "omarchy:summary=Open tools" }

[[transform.edits]]
type = "menu.add"
before = "setup.default"
entries = { "setup.tools" = { label = "Tools", action = "omarchy-tools" } }
```

`satisfied_if` supplies literal evidence for `explain`. It never changes whether a required transform blocks a switch. Recipe keys are checked at load time so a misspelled option gets a field-specific error.

### Transforms

| Type | Keys | Notes |
| --- | --- | --- |
| `lua.set` | `path` (such as `general.gaps_out`), `value` | Written as `hl.config` in `default/hypr/flavor.lua` |
| `lua` | `code`, or `source` (a `.lua` file in the recipe) | Raw Lua for `flavor.lua`, for what no other transform covers, such as a plugin's own binding snippet. Guard anything that can fail |
| `bind.add` / `bind.replace` | `keys`, `description`, and `run` (a command string, or a table such as `{ launch = "foot" }`), `lua` (a raw dispatcher) or `action` | `bind.replace` needs the chord bound literally upstream |
| `bind.remove` | `keys` | |
| `json.add` / `menu.add` | `entries`, optional `before` or `after`, `file` for JSON | Insert literal keys, preserving surrounding text |
| `file.add` | `path`, `source`, `mode`?, `upstream_sha256`? | When replacing an upstream file, record its hash to detect drift |
| `file.remove` | `path` | |
| `patch` | `file`, `anchor`, and one of `insert_before`, `insert_after` or `replace_with` | The anchor must occur exactly once |
| `diff` | `source`, or `sources` (tried in order; the first that applies wins), `strip`? | A `git diff`, applied all or nothing. For carrying an open pull request, with a version for each Omarchy line it lands on |
| `command.wrap` | `command`, `before`?, `after`?, `after_on_failure`? | The original moves to `bin/.flavor/`. Privileged commands can't be wrapped |
| `command.replace` | `command`, `source`, `upstream_sha256`? | |
| `shell.plugins.add` | `source` (a directory with `manifest.json`) | Installed under `shell/plugins/flavor/<id>/` and trusted as first-party |
| `shell.plugins.remove` | `ids` | A lock: the plugin can't be turned back on. To only switch a widget off, use `[defaults.bar] remove` |
| `shell.plugins.replace` | `plugin`, `source` | Reports IPC functions the original answered that the replacement doesn't |
| `shell` | `source` (a directory with `shell.qml`) | Replaces the whole shell, with the same IPC check |
| `plugin.hypr` | `plugin`, `file` | Loads a Hyprland file one of the recipe's plugins ships |
| `window.rule` | `match` (`class`, `title`, `initial_class`, `initial_title`, `tag`, `xwayland`), `rules` | Written as `o.window`, like Omarchy's own app rules. Rules: `float`, `tile`, `center`, `size` and `move` (`[w, h]`), `workspace`, `fullscreen`, `maximize`, `pin`, `opacity`, `rounding`, `border_size`, `no_blur`, `no_shadow`, `no_anim`, `idle_inhibit`, `stay_focused`, `tag` |

Every transform takes an `id`, and optionally `required = true` (the flavor fails without it), `locked = true` or `over_theme = true`. A relative `source` path is resolved from the recipe's directory and can't leave it.

Each transform ends up with one of four statuses:

| Status | Meaning |
| --- | --- |
| `applied` | Applied |
| `drift` | Applied, but Omarchy changed what it replaces, or a replacement leaves an IPC function unanswered. Check it |
| `stale` | Omarchy changed what it edits. Skipped, and the rest of the flavor still applies |
| `failed` | A mistake in the recipe, such as a missing source or a path outside Omarchy. Skipped |

## Output for scripts and agents

Use `-v` for transform types, fallback choices and detailed notes. Color is optional and status words remain available in plain text. For automation, use the JSON interface.

```sh
umami plan zen --json --summary
umami check --all --strict --json
umami explain zen no-animations --json
umami status --json --summary
umami user-sync --dry-run --json
sudo umami repair --dry-run --json
```

- `plan`, `compose`, `check`, `explain` and `status` have both full JSON and a compact `--json --summary` form. `schema` identifies the format. A summary is for triage. Inspect the full report and diff before authorizing a switch.
- `plan` reports declared packages separately from what is installed and missing. A custom `--source` leaves installed-package state unchecked. Removal candidates still need dependency checks and approval. `--against active` includes declaration changes as well as the actual tree comparison.
- A composition report's `status` describes recipe changes. Check `issues` for compatibility edits and `unverified` for later checks. `status --json` separates the active report, last attempt, activation and user receipt. A refresh request can still be pending or running.
- In `status --json --summary`, `active_issues` lists change IDs in the published tree. `blocking` and `fallback` describe the last attempt. `user_issues` lists actions awaiting attention in your account. These fields appear only when relevant.
- A preview or collection check exits 0 when accepted, 1 for operational or recipe errors and 2 for a blocked composition or strict failure. User sync exits 1 on failed actions. Pending choices appear in JSON. Repair exits 2 if review is needed. The pacman hook reports handled failures through status and a notification, and returns 0 to pacman.
- A reader such as `head` can stop reading early. Umami finishes the command and preserves its exit status. Closing the output pipe does not cancel a switch.

## How it works

- Previews stage writable copies of affected files and share read-only indexes during batch checks. Uncertain scope falls back to a full tree. `--full` forces that path. `plan --keep DIR`, `compose`, switching and updates always build complete trees.
- A switch stages and validates the complete recipe before changing packages, then rechecks the inputs before publishing. Umami exchanges the tree under `/var/lib/umami`, verifies the recipe, report and boot settings, and keeps recovery data until publication is confirmed.
- The active `report.json` is separate from `operation.json` and `activation.json`. A matching tree report lives at `tree/.flavor/report.json`. An operation ID connects those records to the user's `~/.local/state/umami/session.json`. Machine changes and user changes have separate undo histories.
- Hyprland loads `flavor.lua` before the theme and user settings, `flavor-over-theme.lua` after the theme, and `flavor-locked.lua` after user settings. A live switch asks Hyprland to reload and restarts the shell. User sync records the outcome after the shell responds.
- A package update can replace Omarchy independently. The hook uses a nonblocking lock and publishes only a checked tree. A failed attempt leaves the earlier active report available for diagnosis.

## Development

Try a recipe from a checkout without installing anything:

```sh
bin/umami plan examples/zen/recipe.toml            # what the flavor does
bin/umami plan examples/zen/recipe.toml --files    # and the files that differ from stock
bin/umami plan examples/zen/recipe.toml --diff     # and the changes themselves
bin/umami compose examples/zen/recipe.toml --out DIR
```

`--source` picks the Omarchy tree to compose onto (default `/usr/share/omarchy`). Nothing outside the destination is written.

Run the tests:

```sh
python3 -I -B -W error -m unittest discover -s tests -t .
```

umami needs Python 3.11 or later and only its standard library, which stock Omarchy already has.

See [release checks](docs/release.md) for package verification, the compatibility matrix and the disposable desktop test. The older `install.sh` and `uninstall.sh` entry points are for unpackaged VM testing.

[The design](docs/design.md) explains why umami works the way it does: the problem, prior art, the architecture, the trust model and the decisions taken. [Flavors as a reproducible environment layer](docs/future-machine-setups.md) is an exploratory sketch of how a machine provisioner could use a pinned flavor to rebuild a setup. It is not implemented or planned.

## License

MIT
