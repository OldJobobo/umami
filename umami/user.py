import contextlib, functools, json, os, shutil, subprocess, sys, tempfile, threading, time
from pathlib import Path
from . import ui
from .recipe import UmamiError, load
TREE, INSTALLED_RECIPE = Path("/var/lib/umami/tree"), Path("/etc/umami/recipe.toml")
TREE_RECIPE, SELF, SUITE_PATH, SHELL_CALL_TIMEOUT = TREE / ".flavor/recipe.toml", "/usr/lib/umami/bin/umami", "/usr/bin:/usr/local/bin", "30s"
WARNING = "Plugins run as arbitrary, unsandboxed code inside your long-lived\nomarchy-shell process. Only add repos you trust, and review the code\nbefore you enable it."
OLD_KEYS = ("before_theme", "before_bar", "before", "applied_at")
SETTINGS = {
    "font": (["omarchy-font-current"], ["omarchy-font-set"]), "background": (["omarchy-theme-bg-current"], ["omarchy-theme-bg-set"]),
    "terminal": (["omarchy-default-terminal"], ["omarchy-default-terminal"]), "browser": (["omarchy-default-browser"], ["omarchy-default-browser"]),
    "editor": (["omarchy-default-editor"], ["omarchy-default-editor"]), "text_size": (["omarchy-display-text-size"], ["omarchy-display-text-size"]),
    "power_profile": (["omarchy-powerprofiles-list", "--active-state"], ["omarchy-powerprofiles-set", "ac"]), "idle": (None, None),
}
NO_FLAVOR, _held, run = type("NoFlavor", (), {"name": "", "plugins": [], "suites": []})(), [0], ui.run
class PluginError(Exception): pass
def _xdg(env: str, fallback: str) -> Path: return Path(os.environ.get(env) or Path.home() / fallback)
def plugins_dir() -> Path: return Path.home() / ".config/omarchy/plugins"
def state_file() -> Path: return _xdg("XDG_STATE_HOME", ".local/state") / "umami/plugins.json"
def cache_dir() -> Path: return _xdg("XDG_CACHE_HOME", ".cache") / "umami"
def defaults_file() -> Path: return state_file().with_name("defaults.json")
def undo_file() -> Path: return state_file().with_name("undo.json")
def _applications_dir() -> Path: return _xdg("XDG_DATA_HOME", ".local/share") / "applications"
def load_state() -> dict: return ui.read_json(state_file(), {})
def save_state(state: dict): ui.write_json(state_file(), state)
def load_undo() -> list: return ui.read_json(undo_file(), [])
def save_undo(changes: list): ui.write_json(undo_file(), changes, unlink_empty=True)
def save_defaults(applied: dict): ui.write_json(defaults_file(), applied)
def command_key(command: list) -> str: return json.dumps(command)
def bar_layout() -> dict: return _shell_section("bar", "layout")
def one_at_a_time(command):
  @functools.wraps(command)
  def run_it(*args, **kwargs):
    with ui.file_lock(state_file().with_name(".lock"), _held,
                      "Waiting for another umami user-sync to finish (a question open in another terminal?)"):
      return command(*args, **kwargs)
  return run_it
def run_shell_call(command): return run(command, env={**os.environ, "OMARCHY_SHELL_IPC_TIMEOUT": SHELL_CALL_TIMEOUT})
def _stdout(command) -> str:
  try: return run(command).stdout
  except OSError: return ""
def _err(result, limit: int = 300) -> str: return (result.stderr or result.stdout).strip()[:limit]
def _checked(command, message: str, shell: bool = False, limit: int = 300, **kwargs):
  result = run_shell_call(command) if shell else run(command, **kwargs)
  if result.returncode != 0: raise PluginError(f"{message}: {_err(result, limit)}")
  return result
def _notify(title: str, body: str):
  if shutil.which("omarchy-notification-send"): run(["omarchy-notification-send", "--app-name", "umami", "-u", "normal", title, body])
def wait_for_shell(timeout: float) -> bool:
  deadline = time.monotonic() + timeout
  while time.monotonic() < deadline:
    if run(["omarchy-shell", "shell", "ping"]).returncode == 0: return True
    time.sleep(0.5)
  return False
def _need_shell(ready, timeout: float, message: str) -> bool:
  if ready is None: ready = wait_for_shell(timeout)
  if not ready: raise PluginError(message)
  return ready
def _shell_section(*keys) -> dict:
  for path in (Path.home() / ".config/omarchy/shell.json", Path(os.environ.get("OMARCHY_PATH", "/usr/share/omarchy")) / "config/omarchy/shell.json"):
    data = functools.reduce(lambda d, k: d.get(k) if isinstance(d, dict) else None, keys, ui.read_json(path, {}))
    if isinstance(data, dict): return data
  return {}
def fetch(plugin: dict) -> Path:
  cache_dir().mkdir(parents=True, exist_ok=True)
  stage, env = Path(tempfile.mkdtemp(prefix=f"{plugin['id']}.", dir=cache_dir())), {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
  try:
    try: _checked(["omarchy-git-url-check", plugin["repo"]], "omarchy-git-url-check refused the URL")
    except FileNotFoundError as error: raise PluginError("omarchy-git-url-check is missing, so the URL can't be checked") from error
    _checked(["git", "clone", "-q", "--no-checkout", "--", plugin["repo"], str(stage)], f"cannot clone {plugin['repo']}", env=env)
    if run(["git", "-C", str(stage), "checkout", "-q", "--detach", plugin["commit"]], env=env).returncode != 0:
      raise PluginError(f"commit {plugin['commit'][:12]} is not in {plugin['repo']}")
    if (head := run(["git", "-C", str(stage), "rev-parse", "HEAD"]).stdout.strip()) != plugin["commit"]:
      raise PluginError(f"checked out {head[:12]}, not {plugin['commit'][:12]}")
    try: manifest = json.loads((stage / "manifest.json").read_text())
    except (OSError, ValueError) as error: raise PluginError(f"no readable manifest.json: {error}") from error
    if manifest.get("id") != plugin["id"]: raise PluginError(f"manifest id is {manifest.get('id')!r}, the recipe says {plugin['id']!r}")
    _checked(["omarchy-plugin-validate", str(stage)], "omarchy-plugin-validate refused it")
    return stage
  except BaseException:
    shutil.rmtree(stage, ignore_errors=True)
    raise
def _install_staged(stage: Path, target: Path, update: bool):
  old, moving = None, False
  try:
    target.parent.mkdir(parents=True, exist_ok=True)
    if update:
      old = target.with_name(f".{target.name}.flavor-old")
      shutil.rmtree(old, ignore_errors=True)
      target.rename(old)
    moving = True
    shutil.move(str(stage), str(target))
  except OSError as error:
    if moving: shutil.rmtree(target, ignore_errors=True) if target.is_dir() and not target.is_symlink() else target.unlink(missing_ok=True)
    if moving and old and old.exists(): old.rename(target)
    shutil.rmtree(stage, ignore_errors=True)
    raise PluginError(str(error)) from error
  if old: shutil.rmtree(old, ignore_errors=True)
def enable(plugin: dict):
  run_shell_call(["omarchy-shell", "shell", "rescanPlugins"])
  for _ in range(40):
    with contextlib.suppress(ValueError):
      if any(e.get("id") == plugin["id"] for e in json.loads(run_shell_call(["omarchy-plugin-list", "--json"]).stdout or "[]")): break
    time.sleep(0.05)
  _checked(["omarchy-plugin-enable", plugin["id"], *(["--section", plugin["section"]] if plugin.get("section") else []),
            *(["--index", str(plugin["index"])] if plugin.get("index") is not None else [])], "omarchy-plugin-enable failed", shell=True)
def _norm(name) -> str: return str(name).strip().lower().replace("-", " ")
def _current_theme() -> str: return _stdout(["omarchy-theme-current"]).strip()
def _set_theme(theme: str): _checked(["omarchy-theme-set", theme], f"theme {theme}", shell=True)
def get_setting(key: str):
  if key == "idle": return _shell_section("idle")
  out = _stdout(SETTINGS[key][0])
  if key == "text_size": return "reset" if "default" in (first := out.splitlines()[0] if out else "") else "".join(c for c in first if c.isdigit())
  if key == "power_profile": return next((line.split()[0] for line in out.splitlines() if line.split()[1:] == ["1"]), "")
  return out.strip()
def same_setting(key: str, current, value) -> bool:
  return (isinstance(current, dict) and all(current.get(k) == v for k, v in value.items())) if key == "idle" else str(current).strip().lower() == str(value).strip().lower()
def set_setting(key: str, value):
  if key == "idle":
    _checked(["bash", "-c", 'source omarchy-shell-config && commit "$1" --argjson v "$2"', "umami", ".idle = ((.idle // {}) + $v)", json.dumps(value)], f"{key} {value}")
  else: _checked([*SETTINGS[key][1], str(value)], f"{key} {value}", shell=True)
def describe(key: str, value) -> str:
  if key == "idle": return "idle " + ", ".join(f"{k} {'off' if v == 0 else f'{v}s'}" for k, v in sorted(value.items()))
  return f"background {Path(str(value)).name}" if key == "background" else f"{key.replace('_', ' ')} {value}"
def _system_launcher(name: str):
  dirs = (os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share").split(":")
  return next((p for d in dirs if (p := Path(d) / "applications" / f"{name}.desktop").is_file()), None)
def _hidden_desktop(text: str) -> str:
  out, main = [], False
  for line in text.splitlines():
    if line.strip().startswith("["):
      main = line.strip() == "[Desktop Entry]"
      out.extend([line, "NoDisplay=true"] if main else [line])
    elif not (main and line.split("=", 1)[0].strip() == "NoDisplay"): out.append(line)
  return "\n".join(out) + "\n"
def _unset_mime(mime: str):
  if not (path := _xdg("XDG_CONFIG_HOME", ".config") / "mimeapps.list").is_file(): return
  out, section = [], ""
  for line in path.read_text().splitlines():
    if line.strip().startswith("["): section = line.strip()
    if section != "[Default Applications]" or line.split("=", 1)[0].strip() != mime: out.append(line)
  path.write_text("\n".join(out) + "\n")
@contextlib.contextmanager
def _undo_tx(flavor: str, kind: str, on_commit=None, **fields):
  entry = {"flavor": flavor, "kind": kind, **fields, "at": time.time()}
  save_undo(load_undo() + [entry])
  try: yield
  except BaseException:
    changes = load_undo()
    if (idx := next((i for i in range(len(changes) - 1, -1, -1) if changes[i] == entry), None)) is not None:
      save_undo(changes[:idx] + changes[idx + 1:])
    raise
  if on_commit: on_commit()
def _try_undo(lines: list, flavor: str, kind: str, fn, done_msg: str, **fields) -> bool:
  try:
    with _undo_tx(flavor, kind, **fields): fn()
    lines.append(done_msg)
    return True
  except PluginError as error:
    lines.append(f"  FAILED    {error}")
    return False
def apply_apps(recipe, apps: dict, mine: dict, applied: dict, dry_run: bool) -> list:
  lines, done = [], mine.setdefault("apps", {})
  hidden, added, opened = (done.setdefault(k, {}) for k in ("hidden", "added", "open"))
  for name in apps.get("hide", []):
    if name in hidden: continue
    if dry_run: lines.append(f"  would hide {name}")
    elif source := (mine_path if (mine_path := _applications_dir() / f"{name}.desktop").is_file() else _system_launcher(name)):
      before = source.read_text() if source == mine_path else None
      text = _hidden_desktop(before if before is not None else source.read_text())
      with _undo_tx(recipe.name, "hide", name=name, before=before, wrote=text):
        mine_path.parent.mkdir(parents=True, exist_ok=True)
        mine_path.write_text(text)
      hidden[name] = True
      lines.append(f"  hid       {name}")
  for kind, installer in (("webapps", "omarchy-webapp-install"), ("tuis", "omarchy-tui-install")):
    for entry in apps.get(kind, []):
      if (name := entry["name"]) in added: continue
      if (_applications_dir() / f"{name}.desktop").exists():
        added[name] = None
        lines.append(f"  skipped   {name}: you already have a launcher by that name")
      elif dry_run: lines.append(f"  would add {name}")
      else:
        cmd = [installer, name, *(entry[k] for k in (("url", "icon") if kind == "webapps" else ("command", "style", "icon")))]
        if _try_undo(lines, recipe.name, "added", lambda: _checked(cmd, f"adding {name}", limit=200), f"  added     {name}", name=name, type=kind):
          added[name] = kind
  for mime, app in (apps.get("open") or {}).items():
    if opened.get(mime) == app: continue
    if not ((_applications_dir() / app).is_file() or _system_launcher(app.removesuffix(".desktop"))):
      lines.append(f"  skipped   {app} for {mime}: it isn't installed")
      continue
    cur = _stdout(["xdg-mime", "query", "default", mime]).strip()
    if cur == app:
      if not dry_run: opened[mime] = app
    elif dry_run: lines.append(f"  would open {mime} with {app}")
    elif _try_undo(lines, recipe.name, "mime", lambda: _checked(["xdg-mime", "default", app, mime], f"{mime} with {app}", limit=200),
                   f"  opens     {mime} with {app}", type=mime, before=cur, value=app):
      opened[mime] = app
  if not dry_run: save_defaults(applied)
  return lines
def load_applied() -> dict:
  applied, changes, migrated = ui.read_json(defaults_file(), {}), None, False
  as_dict = lambda v: v if isinstance(v, dict) else {}
  as_num = lambda v: v if isinstance(v, (int, float)) and not isinstance(v, bool) else 0
  for name, mine in sorted(applied.items(), key=lambda item: as_num(as_dict(item[1]).get("applied_at"))):
    if not isinstance(mine, dict): continue
    apps = as_dict(mine.get("apps"))
    if not (set(mine) & set(OLD_KEYS) or any(isinstance(v, dict) for v in as_dict(apps.get("hidden")).values())): continue
    migrated = True
    if changes is None: changes = load_undo()
    at = as_num(mine.get("applied_at"))
    add = lambda kind, **fields: changes.append({"flavor": name, "kind": kind, **fields, "at": at})
    if mine.get("theme") and mine.get("before_theme"): add("theme", before=mine["before_theme"], value=mine["theme"])
    if isinstance(mine.get("bar_done"), list) and "before_bar" in mine:
      add("bar", commands=[json.loads(k) for k in mine["bar_done"]], before=mine["before_bar"])
    before_map = as_dict(mine.get("before"))
    for key, value in as_dict(mine.get("settings")).items():
      if (before := before_map.get(key)) not in (None, "", {}): add("setting", key=key, before=before, value=value)
    for app, record in as_dict(apps.get("hidden")).items():
      if isinstance(record, dict):
        add("hide", name=app, before=record.get("before"), wrote=record.get("wrote"))
        apps["hidden"][app] = True
    for app, kind in as_dict(apps.get("added")).items():
      if kind: add("added", name=app, type=kind)
    for key in OLD_KEYS: mine.pop(key, None)
  if migrated:
    save_undo(changes)
    save_defaults(applied)
  return applied
def apply_defaults(recipe, dry_run=False, shell_timeout=60.0, waiting=False) -> list:
  mine = (applied := load_applied()).setdefault(recipe.name, {})
  if isinstance(mine.get("bar"), dict): mine["bar_done"] = sorted({command_key(c) for c in bar_commands(mine.pop("bar"))})
  lines, settings, locks = [], mine.setdefault("settings", {}), set(mine.get("locked") or [])
  background_before = get_setting("background") if not dry_run and "background" in recipe.defaults and "background" not in settings else None
  for locked, table in ((False, recipe.defaults), (True, recipe.locked)):
    if not table: continue
    suffix, verb = (" (locked)", "locked   ") if locked else ("", "set      ")
    def remember(bucket: dict, key: str, val):
      if not locked:
        bucket[key] = val
        save_defaults(applied)
    def tx(lock_key: str, kind: str, **fields):
      if not locked: return _undo_tx(recipe.name, kind, **fields)
      if lock_key in locks: return contextlib.nullcontext()
      def commit():
        locks.add(lock_key)
        mine["locked"] = sorted(locks)
        save_defaults(applied)
      return _undo_tx(recipe.name, kind, on_commit=commit, **fields)
    if (theme := table.get("theme")) and (locked or mine.get("theme") != theme):
      current = _current_theme() if (locked or not dry_run) else ""
      if not locked or _norm(current) != _norm(theme):
        if dry_run: lines.append(f"  would set theme {theme}{suffix}")
        else:
          with tx(f"theme={theme}", "theme", before=current, value=theme): _set_theme(theme)
          remember(mine, "theme", theme)
          lines.append(f"  {verb} theme {theme}")
    if bar := table.get("bar"):
      commands, done = bar_commands(bar), set(mine.get("bar_done", []))
      todo = commands if locked else [c for c in commands if command_key(c) not in done]
      if todo and waiting: lines.append(f"  waiting   {'locked ' if locked else ''}bar layout, until the plugins are decided")
      elif todo:
        todo = todo if dry_run else [c for c in todo if not set(c) & {p["id"] for p in recipe.plugins if not (plugins_dir() / p["id"]).exists()}]
        if dry_run: lines += [f"  would run {' '.join(c)}{suffix}" for c in todo]
        elif todo:
          with tx("bar=" + json.dumps(todo), "bar", commands=todo, before=bar_layout()): skipped = run_bar(todo, shell_timeout)
          remember(mine, "bar_done", sorted((done | {command_key(c) for c in todo}) & {command_key(c) for c in commands}))
          lines += [f"  {verb} bar layout{'' if locked or len(todo) == len(commands) else f' ({len(todo)} changed)'}", *skipped]
    for key in SETTINGS:
      if key not in table: continue
      value = str(recipe.root / table[key]) if key == "background" else table[key]
      if (not locked and settings.get(key) == value) or (locked and same_setting(key, before := get_setting(key), value)): continue
      if dry_run: lines.append(f"  would set {describe(key, value)}{suffix}")
      elif key == "power_profile" and value not in _stdout(["omarchy-powerprofiles-list"]).split():
        remember(settings, key, value)
        lines.append(f"  skipped   power profile {value}: this machine doesn't have it")
      else:
        if not locked: before = background_before if key == "background" and background_before is not None else get_setting(key)
        try:
          if locked or not same_setting(key, before, value):
            before_val = {k: before[k] for k in value if isinstance(before, dict) and k in before} if key == "idle" else before
            with tx(f"{key}={json.dumps(value, sort_keys=True)}", "setting", key=key, before=before_val, value=value): set_setting(key, value)
            lines.append(f"  {verb} {describe(key, value)}")
          remember(settings, key, value)
        except PluginError as error: lines.append(f"  FAILED    {error}")
    if not locked and table.get("apps"): lines += apply_apps(recipe, table["apps"], mine, applied, dry_run)
  return lines
def run_bar(commands: list, shell_timeout: float) -> list:
  _need_shell(None, shell_timeout, "bar layout: the shell is not running (run umami user-sync again)")
  skipped = []
  for cmd in commands:
    res = run_shell_call(cmd)
    if res.returncode == 0 or (cmd[0] == "omarchy-plugin-disable" and "is not known" in res.stderr): continue
    if cmd[0] == "omarchy-bar" and "could not find widget" in res.stderr: skipped.append(f"  skipped   {' '.join(cmd[1:3])}: not on your bar")
    else: raise PluginError(f"bar layout: {' '.join(cmd)}: {_err(res)}")
  return skipped
def bar_commands(bar: dict) -> list:
  add_move = [["omarchy-bar", verb, e["id"], "--section", e["section"], *(["--index", str(e["index"])] if "index" in e else [])]
              for verb, kind in (("put", "add"), ("move", "move")) for e in bar.get(kind, [])]
  return ([["omarchy-plugin-disable", wid] for wid in bar.get("remove", [])]
          + add_move + [["omarchy-bar", "set", e["id"], e["key"], e["value"]] for e in bar.get("set", [])])
def _placement(layout: dict, wid: str):
  return next(((sec, idx, e) for sec, entries in layout.items()
               for idx, e in enumerate(entries if isinstance(entries, list) else []) if isinstance(e, dict) and e.get("id") == wid), None)
def restore_commands(done: list, before: dict, now: dict) -> tuple:
  pairs, changed = restore_pairs(done, before, now)
  return [undo for undo, _ in pairs], changed
def restore_pairs(done: list, before: dict, now: dict) -> tuple:
  undo, changed = [], []
  for cmd in done:
    wid = cmd[2] if cmd[0] == "omarchy-bar" else cmd[1]
    was, is_ = _placement(before, wid), _placement(now, wid)
    if cmd[0] == "omarchy-plugin-disable":
      if was and not is_: undo.append((["omarchy-plugin-enable", wid, "--section", was[0], "--index", str(was[1])], cmd))
      elif was: changed.append(wid)
    elif cmd[1] == "put":
      if is_ and not was: undo.append((["omarchy-plugin-disable", wid], cmd))
    elif cmd[1] == "move":
      if was and is_ and is_[0] == cmd[4]: undo.append((["omarchy-bar", "move", wid, "--section", was[0], "--index", str(was[1])], cmd))
      elif was: changed.append(wid)
    elif cmd[1] == "set" and was and cmd[3] in was[2]:
      if is_ and str(is_[2].get(cmd[3])) == cmd[4]: undo.append((["omarchy-bar", "set", wid, cmd[3], str(was[2][cmd[3]])], cmd))
      else: changed.append(wid)
  return sorted(undo, key=lambda p: (0, 0) if p[0][0] == "omarchy-plugin-disable" else ((2, 0) if p[0][1] == "set" else (1, int(p[0][-1])))), changed
def _apply_or_dry(dry_run: bool, dry_msg: str, fn, done_msg: str) -> str:
  if dry_run: return f"  would {dry_msg}"
  fn()
  return f"  {done_msg}"
def restore_defaults(shell_timeout: float = 60.0, dry_run: bool = False, keep: str | None = None) -> list:
  applied, changes = load_applied(), load_undo()
  lines, left, expected_bg, pending_bg, shell_ready = [], {}, None, None, None
  for index, change in reversed(list(enumerate(changes))):
    if (flavor := change.get("flavor")) == keep: continue
    kind, kept = change.get("kind"), lambda what, what_it="it": lines.append(f"  kept      {what}: you changed {what_it} after {flavor} set it")
    try:
      if kind == "theme":
        if _norm(cur := _current_theme()) != _norm(change["value"]): kept(f"theme {cur}")
        elif dry_run or change.get("before"):
          lines.append(_apply_or_dry(dry_run, f"restore theme {change['before']}", lambda: _set_theme(change["before"]), f"restored  theme {change['before']}"))
      elif kind == "setting":
        key, before = change["key"], change.get("before")
        if before in (None, "", {}): continue
        if key == "background":
          if same_setting(key, expected_bg := get_setting("background") if expected_bg is None else expected_bg, change["value"]):
            expected_bg = before
            if dry_run: lines.append(f"  would restore {describe(key, before)}")
            else: pending_bg = (index, before)
          else: kept("background")
        elif not same_setting(key, get_setting(key), change["value"]): kept(key.replace("_", " "))
        else: lines.append(_apply_or_dry(dry_run, f"restore {describe(key, before)}", lambda: set_setting(key, before), f"restored  {describe(key, before)}"))
      elif kind == "bar":
        pairs, changed = restore_pairs(change["commands"], change["before"], bar_layout())
        if pairs and dry_run: lines += [f"  would run {' '.join(cmd)}" for cmd, _ in pairs]
        elif pairs:
          shell_ready, failed = _need_shell(shell_ready, shell_timeout, "bar layout: the shell is not running"), []
          for cmd, source in pairs:
            if (res := run_shell_call(cmd)).returncode != 0:
              failed.append(source)
              lines.append(f"  FAILED    {' '.join(cmd)}: {_err(res, 200)}")
          if failed: left[index] = {**change, "commands": failed}
          if len(failed) < len(pairs): lines.append("  restored  bar layout")
        lines += [f"  kept      {wid}: you changed it after {flavor} did" for wid in sorted(set(changed))]
      elif kind == "hide":
        mine_path = _applications_dir() / f"{change['name']}.desktop"
        if not dry_run and not (mine_path.is_file() and mine_path.read_text() == change["wrote"]):
          lines.append(f"  kept      {change['name']}: you changed its launcher since")
        else:
          restore_fn = (lambda: mine_path.unlink()) if change.get("before") is None else (lambda: mine_path.write_text(change["before"]))
          lines.append(_apply_or_dry(dry_run, f"restore {change['name']} in the launcher", restore_fn, f"restored  {change['name']} in the launcher"))
      elif kind == "added" and (_applications_dir() / f"{change['name']}.desktop").exists():
        rm_cmd = ["omarchy-webapp-remove" if change["type"] == "webapps" else "omarchy-tui-remove", change["name"]]
        lines.append(_apply_or_dry(dry_run, f"remove {change['name']}", lambda: _checked(rm_cmd, f"removing {change['name']}", limit=200), f"removed   {change['name']}"))
      elif kind == "mime":
        mime = change["type"]
        if _stdout(["xdg-mime", "query", "default", mime]).strip() != change["value"]: kept(mime, "what opens it")
        else:
          before = change["before"] if dry_run else change.get("before")
          lines.append(_apply_or_dry(dry_run, f"open {mime} with {before or 'what it did before'}",
                                     (lambda: run(["xdg-mime", "default", before, mime])) if before else (lambda: _unset_mime(mime)),
                                     f"restored  {mime} with {before}" if before else f"restored  {mime} as it was"))
    except (PluginError, KeyError, OSError) as error:
      left[index] = change
      lines.append(f"  FAILED    {error}")
  if pending_bg and not dry_run:
    try: lines.append(_apply_or_dry(False, "", lambda: set_setting("background", pending_bg[1]), f"restored  {describe('background', pending_bg[1])}"))
    except PluginError as error:
      left[pending_bg[0]] = changes[pending_bg[0]]
      lines.append(f"  FAILED    {error}")
  if dry_run: return lines
  save_undo([left.get(i, c) for i, c in enumerate(changes) if c.get("flavor") == keep or i in left])
  ui.write_json(defaults_file(), {name: mine for name, mine in applied.items() if name == keep}, unlink_empty=True)
  if left: lines.append(f"  run {SELF} user-sync --remove again to retry what failed")
  return lines
def _label(key: str, state: dict) -> str: return f"{key[6:]} (the {(state.get(key) or {}).get('package')} suite)" if key.startswith("suite:") else key
def _leftovers(recipe, state: dict) -> list:
  wanted, wanted_suites = {p["id"] for p in recipe.plugins}, {f"suite:{s['id']}" for s in recipe.suites}
  plugins = [pid for pid, k in state.items() if isinstance(k, dict) and k.get("commit") and not k.get("kept") and pid not in wanted and (plugins_dir() / pid).exists()]
  suites = [key for key, k in state.items() if key.startswith("suite:") and isinstance(k, dict) and k.get("version") and not k.get("kept") and key not in wanted_suites]
  return sorted(plugins) + sorted(suites)
def _print_items(header: str, items: list, detail):
  if items: print(header + "\n")
  for item in items: print(f"  {item['id']}\n" + (f"      {item['note']}\n" if item.get("note") else "") + f"      {detail(item)}\n")
def ask(recipe, pending: list, suites: list = ()) -> bool:
  _print_items(f"The {recipe.name} flavor adds these plugins from the Omarchy marketplace:", pending, lambda p: f"{p['repo']} @ {p['commit'][:12]}")
  _print_items(f"The {recipe.name} flavor installs {'this plugin suite' if len(suites) == 1 else 'these plugin suites'} into your shell, with the package's own installer:",
               suites, lambda s: f"{s['command']} {' '.join(s['install'])}  (from the {s['package']} package)")
  print(ui.style("WARNING:", "yellow") + " " + WARNING.replace("\n", "\n         ") + "\n")
  return ui.confirm(f"Add {'it' if len(pending) + len(suites) == 1 else 'them'}?")
def _ask_remove_list(header: str, note: str, state: dict, ids: list) -> bool:
  print(header + "\n\n" + "\n".join(f"  {_label(pid, state)}" for pid in ids) + f"\n\n{note}\n")
  return ui.confirm(f"Remove {'it' if len(ids) == 1 else 'them'}?")
def ask_leftovers(recipe, state: dict, ids: list) -> bool:
  flavors = sorted({state[pid].get("flavor") or "an earlier" for pid in ids} - {recipe.name})
  origin = f"the {', '.join(flavors)} flavor" if flavors else "an earlier release of this flavor"
  what = ("this plugin suite" if any(p.startswith("suite:") for p in ids) else "this plugin") if len(ids) == 1 else "these"
  return _ask_remove_list(f"{origin[0].upper() + origin[1:]} added {what}, which {recipe.name} doesn't use:",
                          "Plugins you installed yourself are not touched. Keep them, and they become yours.", state, ids)
def ask_removal(recipe, state: dict, ids: list) -> bool:
  flavors = sorted({state[pid].get("flavor") or "an earlier" for pid in ids})
  return _ask_remove_list(f"The flavor is removed. The {', '.join(flavors)} flavor added {'this' if len(ids) == 1 else 'these'}:",
                          "Plugins you installed yourself, or chose to keep, are not touched.", state, ids)
def _plugin_script(pid: str, rel: str):
  root = (plugins_dir() / pid).resolve()
  return path if (path := (root / rel).resolve()).is_relative_to(root) and path.is_file() and os.access(path, os.X_OK) else None
def setup_plugins(recipe, state: dict, dry_run: bool) -> list:
  lines = []
  for plugin in recipe.plugins:
    pid, known = plugin["id"], state.get(plugin["id"])
    if not plugin.get("setup") or not known or known.get("declined") or known.get("kept"): continue
    if known.get("setup_done"):
      if not dry_run and plugin.get("teardown") != known.get("teardown"):
        if plugin.get("teardown"): known["teardown"] = plugin["teardown"]
        else: known.pop("teardown", None)
        save_state(state)
    elif not (plugins_dir() / pid).exists(): continue
    elif dry_run: lines.append(f"  would set up {pid} ({plugin['setup']})")
    else:
      script = _plugin_script(pid, plugin["setup"])
      res = run_shell_call([str(script)]) if script else None
      if res is None or res.returncode != 0:
        why = _err(res, 200) if res else f"{plugin['setup']} isn't in the plugin"
        lines.append(f"  FAILED    setting up {pid}: {why}")
        continue
      known["setup_done"] = True
      if plugin.get("teardown"): known["teardown"] = plugin["teardown"]
      save_state(state)
      lines.append(f"  set up    {pid}")
  return lines
def tidy(recipe, state: dict, ids: list, dry_run: bool, interactive: bool, assume_yes: bool, ask=None) -> list:
  ids = [pid for pid in ids if pid in state and not state[pid].get("kept")]
  if not ids: return []
  if dry_run or assume_yes or not interactive: return [f"  leftover  {_label(pid, state)}: from an earlier flavor (user-sync --review asks)" for pid in ids]
  lines = []
  if not (ask or ask_leftovers)(recipe, state, ids):
    for pid in ids:
      state[pid]["kept"] = True
      lines.append(f"  kept      {_label(pid, state)}: yours now")
  else:
    for pid in ids:
      if pid.startswith("suite:"):
        if not Path((known := state[pid])["command"]).exists():
          lines.append(f"  FAILED    removing {_label(pid, state)}: {known['command']} is gone; reinstall the {known.get('package')} package to uninstall it")
          continue
        res = run_shell_call([known["command"], *known["uninstall"]])
      else:
        if state[pid].get("teardown") and (script := _plugin_script(pid, state[pid]["teardown"])) and (undone := run_shell_call([str(script)])).returncode != 0:
          lines.append(f"  FAILED    removing {pid}: its teardown failed, so it stays: {_err(undone, 200)}")
          continue
        res = run_shell_call(["omarchy-plugin-remove", pid, "--yes"])
      if res.returncode == 0:
        lines.append(f"  removed   {_label(pid, state)}")
        state.pop(pid, None)
      else: lines.append(f"  FAILED    removing {pid}: {_err(res, 200)}")
  save_state(state)
  return lines
def sync_suite(recipe, suite, state, dry_run, interactive, shell_ready, shell_timeout):
  sid, key = suite["id"], f"suite:{suite['id']}"
  if (known := state.get(key)) and known.get("declined"): return f"  skipped   {sid}: you said no", None, shell_ready
  if known and known.get("kept"): return f"  yours     {sid}: you chose to keep this suite", None, shell_ready
  out = run(["pacman", "-Q", "--", suite["package"]])
  if not (version := parts[1] if out.returncode == 0 and len(parts := out.stdout.split()) == 2 else ""):
    return f"  FAILED    {sid}: the {suite['package']} package is not installed (sudo umami flavor {recipe.name} installs it)", False, shell_ready
  if known and known.get("version") == version: return f"  ok        {sid} ({suite['package']} {version})", None, shell_ready
  action = "update" if known else "install"
  if dry_run: return f"  would {action:<7} {sid} ({suite['package']} {version})", None, shell_ready
  try:
    if not (cmd_path := shutil.which(suite["command"], path=SUITE_PATH)): raise PluginError(f"{suite['command']} is not installed")
    if (owner := run(["pacman", "-Qqo", "--", cmd_path]).stdout.strip()) != suite["package"]:
      raise PluginError(f"{cmd_path} belongs to {owner or 'no package'}, not {suite['package']}")
    command, env = [cmd_path, *suite[action]], {**os.environ, "OMARCHY_SHELL_IPC_TIMEOUT": SHELL_CALL_TIMEOUT}
    shell_ready = _need_shell(shell_ready, shell_timeout, "the shell is not running (run umami user-sync again)")
    if interactive: code, why = subprocess.run(command, env=env).returncode, "see its output above"
    else: code, why = (res := run(command, env=env)).returncode, (res.stderr or res.stdout).strip()[-300:]
    if code != 0: raise PluginError(f"{' '.join(command)} failed: {why}")
  except PluginError as error: return f"  FAILED    {sid}: {error}", False, shell_ready
  state[key] = {"suite": True, "package": suite["package"], "version": version, "command": command[0], "uninstall": suite["uninstall"], "flavor": recipe.name}
  save_state(state)
  return f"  {'installed' if action == 'install' else 'updated':<9} {sid} ({suite['package']} {version})", True, shell_ready
def open_review(flags: str = "--review") -> bool:
  if not shutil.which(launcher := "omarchy-launch-floating-terminal-with-presentation"): return False
  proc = subprocess.Popen([launcher, f"{SELF} user-sync {flags}"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
  try: proc.wait(timeout=0.05)
  except subprocess.TimeoutExpired: threading.Thread(target=proc.wait, daemon=True).start()
  return True
def _wait_review(msg: str, flags: str = "--review") -> str: return f"  waiting   {msg}" + ("" if open_review(flags) else f" (run {SELF} user-sync {flags})")
@one_at_a_time
def remove(interactive: bool = False, assume_yes: bool = False, dry_run: bool = False, shell_timeout: float = 60.0, everything: bool = False) -> int:
  current = None
  if not everything and INSTALLED_RECIPE.is_file():
    with contextlib.suppress(UmamiError): current = load(INSTALLED_RECIPE)
  lines, state = ([] if interactive else restore_defaults(shell_timeout, dry_run=dry_run, keep=current.name if current else None)), load_state()
  ids = _leftovers(current or NO_FLAVOR, state)
  if dry_run: lines += tidy(NO_FLAVOR, state, ids, dry_run=True, interactive=False, assume_yes=False)
  elif ids and not interactive and not assume_yes and not sys.stdin.isatty():
    lines.append(_wait_review("for your answer about the flavor's plugins", "--remove --review"))
  elif ids: lines += tidy(NO_FLAVOR, state, ids, dry_run=False, interactive=True, assume_yes=False, ask=(lambda *_: True) if assume_yes else ask_removal)
  print(ui.style(("removing the flavor would" + (":" if lines else " change nothing")) if dry_run else ("flavor removed" + (":" if lines else "")), "bold"))
  for line in lines: print(ui.tint_action(line))
  return 0
def login() -> int:
  if INSTALLED_RECIPE.exists() or os.environ.get("OMARCHY_PATH", "").rstrip("/") == str(TREE): return 0
  return remove() if undo_file().exists() or defaults_file().exists() or _leftovers(NO_FLAVOR, load_state()) else 0
def refresh() -> int:
  reload_res, shell_res = run(["hyprctl", "reload"]), run(["omarchy-restart-shell"])
  if reload_res.returncode != 0 or shell_res.returncode != 0:
    _notify("Flavor switched", f"Log out and back in to finish. {(shell_res.stderr or reload_res.stderr or '').strip()[:200]}".strip())
    return 1
  wait_for_shell(30)
  code = sync()
  _notify(f"Flavor {load(TREE_RECIPE).name}", "Switched without a reboot.")
  return code
@one_at_a_time
def sync(recipe_path=TREE_RECIPE, dry_run=False, shell_timeout=60.0, interactive=False, assume_yes=False) -> int:
  recipe, state = load(recipe_path), load_state()
  left = _leftovers(recipe, state)
  if not (recipe.plugins or recipe.suites or recipe.defaults or recipe.locked or left): return 0
  lines, failed, installed, shell_ready, deferred = [], 0, [], None, set()
  pending = [p for p in recipe.plugins if not state.get(p["id"]) and not ((t := plugins_dir() / p["id"]).exists() or t.is_symlink())]
  pending_suites = [s for s in recipe.suites if not state.get(f"suite:{s['id']}")]
  if not dry_run and not assume_yes:
    if new_ids := [p["id"] for p in pending] + [f"suite:{s['id']}" for s in pending_suites]:
      if interactive:
        if not ask(recipe, pending, pending_suites):
          for key in new_ids: state[key] = {"declined": True, "flavor": recipe.name}
          save_state(state)
      else:
        deferred, left = set(new_ids), []
        lines.append(_wait_review("for your OK: " + ", ".join(sorted(d.removeprefix("suite:") for d in deferred))))
    elif left and not interactive:
      lines.append(_wait_review("for your answer about plugins from an earlier flavor"))
      left = []
  for suite in recipe.suites:
    if f"suite:{suite['id']}" in deferred: continue
    line, ok, shell_ready = sync_suite(recipe, suite, state, dry_run, interactive, shell_ready, shell_timeout)
    lines.append(line)
    if ok is False: failed += 1
    elif ok: installed.append(suite["id"])
  for plugin in recipe.plugins:
    pid, target, known = plugin["id"], plugins_dir() / plugin["id"], state.get(plugin["id"])
    present = target.exists() or target.is_symlink()
    if pid in deferred: continue
    if known and known.get("declined"): lines.append(f"  skipped   {pid}: you said no (omarchy plugin add it yourself if you change your mind)")
    elif known and known.get("kept"): lines.append(f"  yours     {pid}: you chose to keep this plugin")
    elif known and not present: lines.append(f"  skipped   {pid}: you removed it")
    elif not known and present: lines.append(f"  yours     {pid}: already installed, left alone")
    elif known and known.get("commit") == plugin["commit"]: lines.append(f"  ok        {pid} @ {plugin['commit'][:12]}")
    elif dry_run: lines.append(f"  would {'update' if known else 'install':<7} {pid} @ {plugin['commit'][:12]}")
    else:
      update = bool(known)
      try:
        _install_staged(fetch(plugin), target, update=update)
        kept = {k: known[k] for k in ("setup_done", "teardown") if k in known} if update else {}
        state[pid] = {**kept, "commit": plugin["commit"], "repo": plugin["repo"], "flavor": recipe.name}
        save_state(state)
        if update: run_shell_call(["omarchy-shell", "shell", "rescanPlugins"])
        else:
          shell_ready = _need_shell(shell_ready, shell_timeout, "installed, but the shell is not running to enable it (run user-sync again, or omarchy plugin enable)")
          enable(plugin)
        installed.append(pid)
        lines.append(f"  {'updated' if update else 'installed':<9} {pid} @ {plugin['commit'][:12]}")
      except PluginError as error:
        failed += 1
        lines.append(f"  FAILED    {pid}: {error}")
  lines += setup_plugins(recipe, state, dry_run) + tidy(recipe, state, left, dry_run, interactive, assume_yes)
  try: lines += apply_defaults(recipe, dry_run, shell_timeout, waiting=bool(deferred))
  except PluginError as error:
    failed += 1
    lines.append(f"  FAILED    {error}")
  body = "\n".join(ui.tint_action(line) for line in lines) if lines else ui.style("  nothing to do", "dim")
  print(ui.style(f"flavor {recipe.name}: user layer", "bold") + "\n" + body)
  if (installed or failed) and not dry_run:
    msg = (f"Installed or updated: {', '.join(installed)}. " if installed else "") + (f"{failed} failed; run umami user-sync to see why." if failed else "")
    _notify(f"Flavor {recipe.name}", msg.strip())
  return 1 if failed else 0
