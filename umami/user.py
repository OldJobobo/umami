import contextlib, functools, hashlib, inspect, json, os, shutil, subprocess, sys, tempfile, threading, time, uuid
from pathlib import Path
from . import tiers, ui
from .actions import Actions
from .journal import now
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
class WidgetAbsent(Exception): pass
def _xdg(env: str, fallback: str) -> Path: return Path(os.environ.get(env) or Path.home() / fallback)
def plugins_dir() -> Path: return Path.home() / ".config/omarchy/plugins"
def state_file() -> Path: return _xdg("XDG_STATE_HOME", ".local/state") / "umami/plugins.json"
def cache_dir() -> Path: return _xdg("XDG_CACHE_HOME", ".cache") / "umami"
def defaults_file() -> Path: return state_file().with_name("defaults.json")
def undo_file() -> Path: return state_file().with_name("undo.json")
def _applications_dir() -> Path: return _xdg("XDG_DATA_HOME", ".local/share") / "applications"
def load_state() -> dict:
  data = ui.read_ledger(state_file(), {})
  if any(not isinstance(v, dict) or not tiers.SHELL_ID.fullmatch(k.removeprefix("suite:")) for k, v in data.items()):
    raise UmamiError(f"Invalid ownership record in {state_file()}")
  return data
def save_state(state: dict): ui.write_json(state_file(), state, private=True)
def load_undo() -> list:
  changes = ui.read_ledger(undo_file(), [])
  if any(not isinstance(c, dict) or not c.get("flavor") or c.get("kind") not in ("theme", "setting", "bar", "added", "hide", "mime") for c in changes):
    raise UmamiError(f"Invalid undo record in {undo_file()}")
  return changes
def save_undo(changes: list): ui.write_json(undo_file(), changes, unlink_empty=True, private=True)
def save_defaults(applied: dict): ui.write_json(defaults_file(), applied, private=True)
def command_key(command: list) -> str: return json.dumps(command)
def bar_layout() -> dict: return _shell_section("bar", "layout")
def one_at_a_time(command):
  signature = inspect.signature(command)
  @functools.wraps(command)
  def run_it(*args, **kwargs):
    if signature.bind(*args, **kwargs).arguments.get("dry_run"): return command(*args, **kwargs)
    state_file().parent.mkdir(mode=0o700, parents=True, exist_ok=True)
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
  with contextlib.suppress(OSError):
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
def _owned_checkout(path: Path, known: dict) -> bool:
  git = path / ".git"
  if path.is_symlink() or git.is_symlink() or not git.is_dir(): return False
  if known.get("checkout"):
    try:
      if (git / "umami-id").read_text().strip() != known["checkout"]: return False
    except OSError: return False
  def query(*args): return run(["git", "--no-optional-locks", "-C", str(path), *args])
  if query("rev-parse", "HEAD").stdout.strip() != known.get("commit"): return False
  if query("config", "--get", "remote.origin.url").stdout.strip() != known.get("repo"): return False
  status = query("status", "--porcelain", "--ignored=matching", "--untracked-files=all")
  return status.returncode == 0 and not status.stdout and query("symbolic-ref", "-q", "HEAD").returncode == 1
def _install_staged(stage: Path, target: Path, known: dict, record: dict, state: dict):
  pid = target.name
  old = target.with_name(f".{pid}.flavor-old")
  incoming = target.with_name(f".{pid}.{record['checkout']}")
  try:
    target.parent.mkdir(parents=True, exist_ok=True)
    (stage / ".git/umami-id").write_text(record["checkout"])
    shutil.move(str(stage), str(incoming))
    if old.exists() or old.is_symlink(): raise PluginError(f"an earlier backup remains at {old}. Review it before retrying")
    if known:
      if not _owned_checkout(target, known): raise PluginError("the installed checkout changed during the update. Left it in place")
    elif target.exists() or target.is_symlink(): raise PluginError("another install appeared during download. Left it in place")
    state[pid] = {**(known or {}), "installing": record}
    save_state(state)
    if known: target.rename(old)
    try: incoming.rename(target)
    except BaseException:
      if known and not (target.exists() or target.is_symlink()): old.rename(target)
      raise
    state[pid] = record
    save_state(state)
    if known: shutil.rmtree(old)
  except OSError as error: raise PluginError(str(error)) from error
  finally:
    for path in (stage, incoming): shutil.rmtree(path, ignore_errors=True)
def _recover_install(target: Path, state: dict, dry_run: bool):
  known = state.get(target.name, {})
  if not (next_record := known.get("installing")): return known or None
  before = {k: v for k, v in known.items() if k != "installing"}
  old = target.with_name(f".{target.name}.flavor-old")
  if _owned_checkout(target, next_record):
    current = next_record
    if not dry_run and before and _owned_checkout(old, before): shutil.rmtree(old)
  elif not target.exists() and not target.is_symlink() and before and _owned_checkout(old, before):
    if dry_run: raise PluginError(f"interrupted update. Run umami user-sync to restore {old}")
    old.rename(target)
    current = before
  elif (before and _owned_checkout(target, before)) or (not before and not target.exists() and not target.is_symlink()):
    current = before
  else: raise PluginError(f"interrupted install. Review {target} and {old} before retrying")
  if current: state[target.name] = current
  else: state.pop(target.name, None)
  if not dry_run: save_state(state)
  return current or None
def enable(plugin: dict):
  _checked(["omarchy-shell", "shell", "rescanPlugins"], "could not rescan plugins", shell=True)
  for _ in range(40):
    with contextlib.suppress(ValueError):
      entries = json.loads(run_shell_call(["omarchy-plugin-list", "--json"]).stdout or "[]")
      if isinstance(entries, list) and (item := next((e for e in entries if isinstance(e, dict) and e.get("id") == plugin["id"]), None)):
        if item.get("enabled"): return
        break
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
  previous = load_undo()
  save_undo(previous + [entry])
  try: yield entry
  except (PluginError, WidgetAbsent, OSError):
    save_undo(previous)
    raise
  if kind == "added":
    path = _applications_dir() / f"{entry['name']}.desktop"
    if not path.is_file() or path.is_symlink(): raise PluginError(f"could not verify {path}")
    entry["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    save_undo(previous + [entry])
  if on_commit: on_commit()
def _try_undo(lines: list, flavor: str, kind: str, fn, done_msg: str, **fields) -> bool:
  try:
    with _undo_tx(flavor, kind, **fields): fn()
    lines.append(done_msg)
    return True
  except PluginError as error:
    lines.fail(kind, str(error))
    return False
def apply_apps(recipe, apps: dict, mine: dict, applied: dict, dry_run: bool) -> list:
  lines, done = Actions(), mine.setdefault("apps", {})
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
def load_applied() -> dict: return _defaults_state(False)[0]
def _defaults_state(dry_run: bool):
  applied, changes, migrated = ui.read_ledger(defaults_file(), {}), load_undo(), False
  as_dict = lambda v: v if isinstance(v, dict) else {}
  as_num = lambda v: v if isinstance(v, (int, float)) and not isinstance(v, bool) else 0
  for name, mine in sorted(applied.items(), key=lambda item: as_num(as_dict(item[1]).get("applied_at"))):
    if not isinstance(mine, dict): continue
    apps = as_dict(mine.get("apps"))
    if not (set(mine) & set(OLD_KEYS) or any(isinstance(v, dict) for v in as_dict(apps.get("hidden")).values())): continue
    migrated = True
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
  if migrated and not dry_run:
    save_undo(changes)
    save_defaults(applied)
  return applied, changes
def apply_defaults(recipe, dry_run=False, shell_timeout=60.0, waiting=False) -> list:
  mine = (applied := _defaults_state(dry_run)[0]).setdefault(recipe.name, {})
  if isinstance(mine.get("bar"), dict): mine["bar_done"] = sorted({command_key(c) for c in bar_commands(mine.pop("bar"))})
  lines, settings, locks = Actions(), mine.setdefault("settings", {}), set(mine.get("locked") or [])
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
      if todo and waiting: lines.wait("bar layout", "finish the plugin changes first")
      elif todo:
        todo = todo if dry_run else [c for c in todo if not set(c) & {p["id"] for p in recipe.plugins if not (plugins_dir() / p["id"]).exists()}]
        if dry_run: lines += [f"  would run {' '.join(c)}{suffix}" for c in todo]
        elif todo:
          _need_shell(None, shell_timeout, "bar layout: the shell is not running (run umami user-sync again)")
          done.intersection_update(map(command_key, commands))
          count = 0
          for cmd in todo:
            try:
              with tx("bar=" + command_key(cmd), "bar", commands=[cmd], before=bar_layout()): run_widget(cmd)
              count += 1
            except WidgetAbsent as error: lines.append(f"  skipped   {error}")
            except (PluginError, OSError) as error:
              lines.fail("bar layout", str(error))
              break
            done.add(command_key(cmd))
            remember(mine, "bar_done", sorted(done))
          if count: lines.append(f"  {verb} bar layout{'' if count == len(commands) else f' ({count} changed)'}")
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
        except PluginError as error: lines.fail(key, str(error))
    if not locked and table.get("apps"): lines += apply_apps(recipe, table["apps"], mine, applied, dry_run)
  return lines
def run_widget(cmd: list):
  res = run_shell_call(cmd)
  if res.returncode == 0: return
  if cmd[0] == "omarchy-plugin-disable" and "is not known" in res.stderr: raise WidgetAbsent(f"{cmd[1]}: not installed")
  if cmd[0] == "omarchy-bar" and "could not find widget" in res.stderr: raise WidgetAbsent(f"{' '.join(cmd[1:3])}: not on your bar")
  raise PluginError(f"{' '.join(cmd)}: {_err(res)}")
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
  applied, changes = _defaults_state(dry_run)
  lines, left, expected_bg, pending_bg, shell_ready = Actions(), {}, None, None, None
  blocked, backgrounds, preview = set(), [], {}
  for index, change in reversed(list(enumerate(changes))):
    if (flavor := change.get("flavor")) == keep: continue
    kind, kept = change.get("kind"), lambda what, what_it="it": lines.append(f"  kept      {what}: you changed {what_it} after {flavor} set it")
    target = (kind, change.get("key") or change.get("name") or change.get("type"))
    if target in blocked:
      left[index] = change
      continue
    try:
      if kind == "theme":
        cur = preview.get(target) or _current_theme()
        if not cur: raise PluginError("cannot read the current theme")
        if _norm(cur) != _norm(change["value"]): kept(f"theme {cur}")
        elif change.get("before"):
          lines.append(_apply_or_dry(dry_run, f"restore theme {change['before']}", lambda: _set_theme(change["before"]), f"restored  theme {change['before']}"))
          if dry_run: preview[target] = change["before"]
      elif kind == "setting":
        key, before = change["key"], change.get("before")
        if before in (None, "", {}): continue
        if key == "background":
          if same_setting(key, expected_bg := get_setting("background") if expected_bg is None else expected_bg, change["value"]):
            expected_bg = before
            if dry_run: lines.append(f"  would restore {describe(key, before)}")
            else:
              pending_bg = before
              backgrounds.append(index)
          else: kept("background")
        elif not same_setting(key, preview.get(target) or get_setting(key), change["value"]): kept(key.replace("_", " "))
        else:
          lines.append(_apply_or_dry(dry_run, f"restore {describe(key, before)}", lambda: set_setting(key, before), f"restored  {describe(key, before)}"))
          if dry_run: preview[target] = before
      elif kind == "bar":
        pairs, changed = restore_pairs(change["commands"], change["before"], bar_layout())
        if pairs and dry_run: lines += [f"  would run {' '.join(cmd)}" for cmd, _ in pairs]
        elif pairs:
          shell_ready, failed = _need_shell(shell_ready, shell_timeout, "bar layout: the shell is not running"), []
          for cmd, source in pairs:
            if (res := run_shell_call(cmd)).returncode != 0:
              failed.append(source)
              lines.fail(" ".join(cmd), _err(res, 200))
          if failed:
            left[index] = {**change, "commands": failed}
            blocked.add(target)
          if len(failed) < len(pairs): lines.append("  restored  bar layout")
        lines += [f"  kept      {wid}: you changed it after {flavor} did" for wid in sorted(set(changed))]
      elif kind == "hide":
        mine_path = _applications_dir() / f"{change['name']}.desktop"
        if not (mine_path.is_file() and not mine_path.is_symlink() and mine_path.read_text() == change["wrote"]):
          lines.append(f"  kept      {change['name']}: you changed its launcher since")
        else:
          restore_fn = (lambda: mine_path.unlink()) if change.get("before") is None else (lambda: mine_path.write_text(change["before"]))
          lines.append(_apply_or_dry(dry_run, f"restore {change['name']} in the launcher", restore_fn, f"restored  {change['name']} in the launcher"))
      elif kind == "added" and (_applications_dir() / f"{change['name']}.desktop").exists():
        launcher = _applications_dir() / f"{change['name']}.desktop"
        if launcher.is_symlink() or not launcher.is_file() or hashlib.sha256(launcher.read_bytes()).hexdigest() != change.get("sha256"):
          lines.append(f"  kept      {change['name']}: unable to verify the original launcher")
          continue
        rm_cmd = ["omarchy-webapp-remove" if change["type"] == "webapps" else "omarchy-tui-remove", change["name"]]
        lines.append(_apply_or_dry(dry_run, f"remove {change['name']}", lambda: _checked(rm_cmd, f"removing {change['name']}", limit=200), f"removed   {change['name']}"))
      elif kind == "mime":
        mime = change["type"]
        if _stdout(["xdg-mime", "query", "default", mime]).strip() != change["value"]: kept(mime, "what opens it")
        else:
          before = change["before"] if dry_run else change.get("before")
          lines.append(_apply_or_dry(dry_run, f"open {mime} with {before or 'what it did before'}",
                                     (lambda: _checked(["xdg-mime", "default", before, mime], f"restoring {mime}")) if before else (lambda: _unset_mime(mime)),
                                     f"restored  {mime} with {before}" if before else f"restored  {mime} as it was"))
    except (PluginError, KeyError, OSError) as error:
      left[index] = change
      blocked.add(target)
      lines.fail(f"restoring {kind}", str(error))
  if pending_bg and not dry_run:
    try: lines.append(_apply_or_dry(False, "", lambda: set_setting("background", pending_bg), f"restored  {describe('background', pending_bg)}"))
    except (PluginError, OSError) as error:
      left.update({index: changes[index] for index in backgrounds})
      lines.fail("restoring background", str(error))
  if dry_run: return lines
  save_undo([left.get(i, c) for i, c in enumerate(changes) if c.get("flavor") == keep or i in left])
  ui.write_json(defaults_file(), {name: mine for name, mine in applied.items() if name == keep}, unlink_empty=True, private=True)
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
def sync_plugin(recipe, plugin, state, dry_run, shell_ready, shell_timeout, lines, installed):
  pid = plugin["id"]
  target, known = plugins_dir() / pid, state.get(pid)
  present = target.exists() or target.is_symlink()
  want = plugin["commit"]
  if known and known.get("declined"): lines.append(f"  skipped   {pid}: you said no")
  elif known and known.get("kept"): lines.append(f"  yours     {pid}: you chose to keep this plugin")
  elif known and not present: lines.append(f"  skipped   {pid}: you removed it")
  elif not known and present: lines.append(f"  yours     {pid}: already installed, left alone")
  elif known and known.get("repo") != plugin["repo"]:
    lines.fail(pid, "the recipe now names a different repository. Review the source before changing this plugin")
  else:
    update = bool(known)
    fetching = not known or known.get("commit") != want
    setup = plugin.get("setup") and not (known or {}).get("setup_done")
    if known and (fetching or setup or known.get("pending_shell")) and not _owned_checkout(target, known):
      lines.append(f"  yours     {pid}: local edits or a different checkout, left alone")
      return shell_ready
    if fetching:
      if dry_run:
        lines.append(f"  would {'update' if known else 'install':<7} {pid} @ {want[:12]}")
        if setup: lines.append(f"  would set up {pid} ({plugin['setup']})")
        return shell_ready
      step = "rescan" if update and known.get("pending_shell") != "enable" else "enable"
      saved = {k: v for k, v in (known or {}).items() if k in ("setup_done", "teardown")}
      record = {**saved, "commit": want, "repo": plugin["repo"], "flavor": recipe.name, "checkout": uuid.uuid4().hex, "pending_shell": step}
      if setup: record["pending_setup"] = plugin["setup"]
      _install_staged(fetch(plugin), target, known, record, state)
      known = record
      lines.append(f"  {'updated' if update else 'installed':<9} {pid} @ {want[:12]}")
    if step := known.get("pending_shell"):
      if dry_run: lines.append(f"  would {step} {pid}")
      else:
        shell_ready = _need_shell(shell_ready, shell_timeout, f"installed, but the shell is not running to {step} it. Run umami user-sync again")
        if step == "enable": enable(plugin)
        else: _checked(["omarchy-shell", "shell", "rescanPlugins"], "could not rescan plugins", shell=True)
        del known["pending_shell"]
        save_state(state)
        if not fetching: lines.append(f"  {'enabled' if step == 'enable' else 'rescanned':<9} {pid}")
    elif not fetching: lines.append(f"  ok        {pid} @ {want[:12]}")
    if setup:
      if dry_run: lines.append(f"  would set up {pid} ({plugin['setup']})")
      else:
        known["pending_setup"] = plugin["setup"]
        save_state(state)
        script = _plugin_script(pid, plugin["setup"])
        if not script: raise PluginError(f"setup script {plugin['setup']} is missing or not executable")
        _checked([str(script)], "setup failed", shell=True, limit=200)
        known["setup_done"] = True
        del known["pending_setup"]
        if plugin.get("teardown"): known["teardown"] = plugin["teardown"]
        save_state(state)
        lines.append(f"  set up    {pid}")
    elif not dry_run and known.get("pending_setup"):
      del known["pending_setup"]
      save_state(state)
    if fetching: installed.append(pid)
  return shell_ready
def tidy(recipe, state: dict, ids: list, dry_run: bool, interactive: bool, assume_yes: bool, ask=None) -> Actions:
  lines, eligible = Actions(), []
  for pid in ids:
    if not (known := state.get(pid)) or known.get("kept") or known.get("declined"): continue
    if known.get("installing"): lines.fail(pid, "interrupted install. Run umami user-sync before removing it")
    elif not pid.startswith("suite:") and not _owned_checkout(plugins_dir() / pid, known):
      lines.append(f"  yours     {pid}: local edits or a different checkout, left alone")
    else: eligible.append(pid)
  if not eligible: return lines
  if dry_run or assume_yes or not interactive:
    for pid in eligible: lines.wait(_label(pid, state), "from an earlier flavor. Run umami user-sync --review to decide")
    return lines
  if not (ask or ask_leftovers)(recipe, state, eligible):
    for pid in eligible:
      state[pid]["kept"] = True
      lines.append(f"  kept      {_label(pid, state)}: yours now")
    save_state(state)
    return lines
  for pid in eligible:
    known = state[pid]
    try:
      if pid.startswith("suite:"):
        command = known["command"]
        if not Path(command).exists(): raise PluginError(f"{command} is gone. Reinstall {known['package']} to uninstall the suite")
        if run(["pacman", "-Qqo", "--", command]).stdout.strip() != known["package"]: raise PluginError(f"{command} has changed ownership")
        _checked([command, *known["uninstall"]], "uninstall failed", shell=True)
      else:
        target = plugins_dir() / pid
        if not _owned_checkout(target, known): raise PluginError("the checkout changed since review. Left it in place")
        if known.get("teardown"):
          script = _plugin_script(pid, known["teardown"])
          if not script: raise PluginError(f"teardown script {known['teardown']} is missing or not executable")
          _checked([str(script)], "teardown failed", shell=True, limit=200)
          known.pop("teardown")
          known.pop("setup_done", None)
          save_state(state)
          if not _owned_checkout(target, known): raise PluginError("teardown changed the checkout. Left it in place")
        _checked(["omarchy-plugin-remove", pid, "--yes"], "removal failed", shell=True)
        if target.exists() or target.is_symlink(): raise PluginError(f"{target} still exists")
      lines.append(f"  removed   {_label(pid, state)}")
      del state[pid]
      save_state(state)
    except (PluginError, OSError) as error: lines.fail(f"removing {pid}", str(error))
  return lines
def sync_suite(recipe, suite, state, dry_run, interactive, shell_ready, shell_timeout):
  sid, key = suite["id"], f"suite:{suite['id']}"
  if (known := state.get(key)) and known.get("declined"): return f"  skipped   {sid}: you said no", None, shell_ready
  if known and known.get("kept"): return f"  yours     {sid}: you chose to keep this suite", None, shell_ready
  if known and (known.get("package") != suite["package"] or Path(known["command"]).name != suite["command"]):
    return "the package or installer changed. Review it before updating", False, shell_ready
  out = run(["pacman", "-Q", "--", suite["package"]])
  if not (version := parts[1] if out.returncode == 0 and len(parts := out.stdout.split()) == 2 else ""):
    return f"the {suite['package']} package is not installed (sudo umami flavor {recipe.name} installs it)", False, shell_ready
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
  except PluginError as error: return str(error), False, shell_ready
  state[key] = {"suite": True, "package": suite["package"], "version": version, "command": command[0], "uninstall": suite["uninstall"], "flavor": recipe.name}
  save_state(state)
  return f"  {'installed' if action == 'install' else 'updated':<9} {sid} ({suite['package']} {version})", True, shell_ready
def open_review(flags: str = "--review") -> bool:
  if not shutil.which(launcher := "omarchy-launch-floating-terminal-with-presentation"): return False
  try:
    proc = subprocess.Popen([launcher, f"{SELF} user-sync {flags}"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    return proc.wait(timeout=0.05) == 0
  except OSError: return False
  except subprocess.TimeoutExpired:
    threading.Thread(target=proc.wait, daemon=True).start()
    return True
def _review(msg: str, flags: str = "--review") -> str: return msg + ("" if open_review(flags) else f" (run {SELF} user-sync {flags})")
def session_path(): return state_file().with_name("session.json")
def _generation(): return ui.read_ledger(TREE_RECIPE.with_name("report.json"), {}).get("operation_id")
def _removal():
  if INSTALLED_RECIPE.exists(): return None
  active = ui.read_ledger(TREE.parent / "activation.json", {})
  return active.get("id") if active.get("action") == "remove" and active.get("steps", {}).get("stock") == "ok" else None
def _guard(operation):
  if operation and (operation != _generation() or (TREE.parent / "removed").exists() or _removal()):
    raise UmamiError("The active flavor changed. Run umami status before refreshing.")
def _record(operation, scope, status, issues=(), refresh=None):
  if operation:
    if scope != "remove": _guard(operation)
    elif operation != _removal(): raise UmamiError("A newer flavor operation took over. Run umami status.")
    session = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")
    prior = ui.read_ledger(session_path(), {})
    if scope == "refresh": refresh = status
    elif scope == "sync" and prior.get("operation_id") == operation and (not session or session == prior.get("session")):
      refresh = refresh or prior.get("refresh")
    ui.write_json(session_path(), {"operation_id": operation, "scope": scope, "status": status, "session": session, "refresh": refresh,
                                   "updated": now(), "issues": list(issues)}, private=True)
def _outcome(lines, heading, scope, dry_run, operation, as_json):
  result = lines.report()
  if not dry_run: _record(operation, scope, **result)
  if as_json:
    print(json.dumps({"schema": 1, "command": "user-sync", "scope": scope, "dry_run": dry_run,
                      "operation_id": operation, **result, "actions": [s.strip() for s in lines]}))
  elif heading:
    print(ui.style(heading, "bold"))
    for line in lines: print(ui.tint_action(line))
  return int(bool(lines.failures))
@one_at_a_time
def remove(interactive=False, assume_yes=False, dry_run=False, shell_timeout=60.0, everything=False, operation=None, as_json=False) -> int:
  removal = _removal()
  if operation and operation != removal: raise UmamiError("This removal is out of date. Run umami status.")
  operation = operation or removal
  if everything and INSTALLED_RECIPE.exists(): raise UmamiError("A flavor is still installed. Run umami status.")
  current = load(INSTALLED_RECIPE, collection=False) if INSTALLED_RECIPE.is_file() else None
  lines, state = (Actions() if interactive else restore_defaults(shell_timeout, dry_run=dry_run, keep=current.name if current else None)), load_state()
  ids = _leftovers(current or NO_FLAVOR, state)
  if dry_run: lines += tidy(NO_FLAVOR, state, ids, dry_run=True, interactive=False, assume_yes=False)
  elif ids and not interactive and not assume_yes and (as_json or not sys.stdin.isatty()):
    lines.wait("plugins", "run umami user-sync --remove --review" if as_json else _review("please review removal", "--remove --review"))
  elif ids: lines += tidy(NO_FLAVOR, state, ids, dry_run=False, interactive=True, assume_yes=False, ask=(lambda *_: True) if assume_yes else ask_removal)
  heading = ("removing the flavor would" + (":" if lines else " change nothing")) if dry_run else "flavor removal"
  return _outcome(lines, heading, "remove", dry_run, operation, as_json)
def login() -> int:
  if INSTALLED_RECIPE.exists() or os.environ.get("OMARCHY_PATH", "").rstrip("/") == str(TREE): return 0
  if undo_file().exists() or defaults_file().exists() or _leftovers(NO_FLAVOR, load_state()): return remove()
  if operation := _removal(): _record(operation, "remove", "ok")
  return 0
@one_at_a_time
def refresh(operation=None) -> int:
  operation = operation or _generation()
  _record(operation, "refresh", "running")
  def failed(reason):
    _record(operation, "refresh", "failed", [{"action": "refresh", "reason": reason, "status": "failed"}])
    _notify("Shell unavailable", f"{reason}. Run umami refresh when the shell is ready.")
    return 1
  try:
    for cmd in (["hyprctl", "reload"], ["omarchy-restart-shell"]):
      _guard(operation)
      if (result := run(cmd)).returncode: return failed(_err(result, 200) or f"{cmd[0]} failed")
    if not wait_for_shell(30): return failed("The shell did not answer")
  except OSError as error: return failed(str(error))
  _guard(operation)
  _record(operation, "sync", "running", refresh="ok")
  code = sync(operation=operation)
  if code: _notify("User settings incomplete", "Run umami user-sync to retry.")
  elif ui.read_json(session_path(), {}).get("status") == "ok": _notify(f"Flavor {load(TREE_RECIPE).name}", "The shell reloaded.")
  return code
@one_at_a_time
def sync(recipe_path=None, dry_run=False, shell_timeout=60.0, interactive=False, assume_yes=False, operation=None, as_json=False) -> int:
  path = Path(recipe_path or TREE_RECIPE)
  if path == TREE_RECIPE: operation = operation or _generation()
  elif operation: raise UmamiError("Only the active recipe can confirm a switch.")
  _guard(operation)
  recipe, state = load(path, collection=path != TREE_RECIPE), load_state()
  _guard(operation)
  if not dry_run: _record(operation, "sync", "running")
  try: lines = _sync(recipe, state, dry_run, shell_timeout, interactive, assume_yes, operation, as_json)
  except BaseException as error:
    if not dry_run and operation and operation == _generation():
      _record(operation, "sync", "failed", [{"action": "user-sync", "reason": str(error) or type(error).__name__, "status": "failed"}])
    raise
  return _outcome(lines, f"flavor {recipe.name}: user layer" if lines else "", "sync", dry_run, operation, as_json)
def _sync(recipe, state, dry_run, shell_timeout, interactive, assume_yes, operation, as_json):
  lines, installed, shell_ready, deferred = Actions(), [], None, set()
  for pid, record in list(state.items()):
    if record.get("installing"):
      try: _recover_install(plugins_dir() / pid, state, dry_run)
      except (OSError, PluginError) as error:
        lines.fail(pid, str(error))
        deferred.add(pid)
  left = [pid for pid in _leftovers(recipe, state) if pid not in deferred]
  if not (recipe.plugins or recipe.suites or recipe.defaults or recipe.locked or left or lines): return lines
  pending = [p for p in recipe.plugins if not state.get(p["id"]) and not ((t := plugins_dir() / p["id"]).exists() or t.is_symlink())]
  pending_suites = [s for s in recipe.suites if not state.get(f"suite:{s['id']}")]
  if not dry_run and not assume_yes:
    if new_ids := [p["id"] for p in pending] + [f"suite:{s['id']}" for s in pending_suites]:
      if interactive:
        if not ask(recipe, pending, pending_suites):
          for key in new_ids: state[key] = {"declined": True, "flavor": recipe.name}
          save_state(state)
      else:
        deferred.update(new_ids)
        left = []
        lines.wait("plugin approval", "run umami user-sync --review" if as_json else _review(", ".join(sorted(d.removeprefix("suite:") for d in new_ids))))
    elif left and not interactive:
      lines.wait("plugins", "run umami user-sync --review" if as_json else _review("review plugins from an earlier flavor"))
      left = []
  for suite in recipe.suites:
    _guard(operation)
    if f"suite:{suite['id']}" in deferred: continue
    try: line, ok, shell_ready = sync_suite(recipe, suite, state, dry_run, interactive, shell_ready, shell_timeout)
    except OSError as error: lines.fail(suite["id"], str(error))
    else:
      if ok is False: lines.fail(suite["id"], line)
      else: lines.append(line)
      if ok: installed.append(suite["id"])
  for plugin in recipe.plugins:
    _guard(operation)
    if plugin["id"] in deferred: continue
    try: shell_ready = sync_plugin(recipe, plugin, state, dry_run, shell_ready, shell_timeout, lines, installed)
    except (PluginError, OSError) as error: lines.fail(plugin["id"], str(error))
  _guard(operation)
  lines += tidy(recipe, state, left, dry_run, interactive, assume_yes)
  _guard(operation)
  try: lines += apply_defaults(recipe, dry_run, shell_timeout, waiting=bool(deferred or lines.failures))
  except (PluginError, OSError) as error: lines.fail("applying defaults", str(error))
  failed = lines.failures
  _guard(operation)
  if (installed or failed) and not dry_run:
    msg = (f"Installed or updated: {', '.join(installed)}. " if installed else "") + (f"{failed} failed; run umami user-sync to see why." if failed else "")
    _notify(f"Flavor {recipe.name}", msg.strip())
  return lines
