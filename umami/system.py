import contextlib, datetime, functools, io, json, os, pwd, re, shlex, shutil, subprocess, tempfile, time
from pathlib import Path
from . import build, ui
from .host import Machine
from .journal import Operation, Publication, fingerprint, sibling
from .compose import Composer
from .recipe import UmamiError, group_paths, load
STOCK, RECIPE, STATE, PACMAN_LOG, PROC, EXAMPLES = map(
    Path, ("/usr/share/omarchy", "/etc/umami/recipe.toml", "/var/lib/umami", "/var/log/pacman.log", "/proc", "/usr/share/umami/flavors"))
TREE, REPORT, PACKAGES, REMOVED, SYSTEM, DROPPED = (STATE / n for n in ("tree", "report.json", "packages.json", "removed", "system.json", "dropped.json"))
WAKE_ON_LAN, SSHD_KEYS_ONLY, OMARCHY_CONF, SUDOERS = map(
    Path, ("/etc/systemd/network/99-default.link.d/90-umami-wake-on-lan.conf",
           "/etc/ssh/sshd_config.d/05-umami-keys-only.conf", "/etc/omarchy.conf", "/etc/sudoers.d/omarchy-dev-path"))
USERS_PATH_UNIT, CONF_MARKER, SELF, SYSTEM_SECURE_PATH = "umami-users.path", "# Written by umami", "/usr/lib/umami/bin/umami", "/usr/local/sbin:/usr/local/bin:/usr/bin"
NO_SLEEP = {
    Path("/etc/systemd/logind.conf.d/90-umami-no-sleep.conf"): "[Login]\nHandleLidSwitch=ignore\nHandleLidSwitchExternalPower=ignore\n"
    "HandleLidSwitchDocked=ignore\nHandleSuspendKey=ignore\nHandleHibernateKey=ignore\nIdleAction=ignore\n",
    Path("/etc/systemd/sleep.conf.d/omarchy-sleep-disabled.conf"):
    "[Sleep]\nAllowSuspend=no\nAllowHibernation=no\nAllowSuspendThenHibernate=no\nAllowHybridSleep=no\n",
}
ALPM_RE = re.compile(r"^\[([^\]]+)\] \[ALPM\] (installed|upgraded|reinstalled|removed) (\S+) \(")
_ANSI_SIMPLE = {"a": "\a", "b": "\b", "e": "\x1b", "E": "\x1b", "f": "\f", "n": "\n", "r": "\r", "t": "\t", "v": "\v", "\\": "\\", "'": "'", '"': '"', "?": "?"}
_ANSI_ESC = re.compile(r"\\([0-7]{1,3}|x[0-9a-fA-F]{1,2}|u[0-9a-fA-F]{1,4}|U[0-9a-fA-F]{1,8}|.)")
_held, _run = [0], ui.run
def _run_as(name: str, env: dict, cmd: list[str], capture: bool = True, timeout: int | None = None):
  return (_run if capture else subprocess.run)(["runuser", "-u", name, "--", "env", *[f"{k}={v}" for k, v in env.items()], *cmd], timeout=timeout)
def _user_env(uid: int) -> dict: return {"XDG_RUNTIME_DIR": f"/run/user/{uid}", "PATH": SYSTEM_SECURE_PATH, "HOME": pwd.getpwuid(uid).pw_dir}
def _write_report(report: dict, *paths: Path):
  text = json.dumps(report, indent=2) + "\n"
  for path in paths: ui.write_atomic(path, text)
def require_root():
  if os.geteuid() != 0: raise UmamiError("this needs root. Run it with sudo.")
def state_lock(): return ui.file_lock(STATE / ".lock", _held, "Waiting for another umami command to finish")
def locked(command):
  @functools.wraps(command)
  def run(*args, **kwargs):
    require_root()
    with state_lock(): return command(*args, **kwargs)
  return run
def _snapshots():
  import csv
  found = {}
  try:
    configs = _run(["snapper", "--csvout", "list-configs"], timeout=10)
    for row in list(csv.reader(configs.stdout.splitlines()))[1:] if not configs.returncode else ():
      if len(row) < 2: continue
      result = _run(["snapper", "--csvout", "-c", row[0], "list", "--columns", "number"], timeout=10)
      if result.returncode == 0: found[(row[0], row[1])] = {int(n) for n in result.stdout.splitlines() if n.isdigit()}
  except (OSError, csv.Error, subprocess.TimeoutExpired): pass
  return found
def snapshot(why: str):
  before = _snapshots()
  try: result = _run(["omarchy-snapshot", "create"])
  except OSError: return "unavailable"
  if result.returncode == 0:
    observed = [{"config": key[0], "path": key[1], "number": n} for key, ids in _snapshots().items() if key in before for n in sorted(ids - before[key])]
    if observed: ui.say(f"New Snapper snapshots before {why}: " + ", ".join(f"{s['path']} #{s['number']}" for s in observed))
    else: ui.say(f"The snapshot command completed before {why}, but no new snapshot could be verified.")
    return {"status": "observed" if observed else "unverified", "snapshots": observed}
  elif result.returncode != 127:
    lines = re.sub(r"\x1b\[[0-9;]*m", "", result.stderr or result.stdout).strip().splitlines()
    ui.say(f"No snapshot before {why}" + (f": {lines[0][:200]}" if lines else ""))
  return "unavailable" if result.returncode == 127 else "failed"
def exchange(a: Path, b: Path) -> bool:
  import ctypes
  try: return ctypes.CDLL(None, use_errno=True).renameat2(-100, os.fsencode(a), -100, os.fsencode(b), 2) == 0
  except (OSError, AttributeError): return False
def _swap_dir(new: Path, target: Path):
  old = sibling(target, "old")
  if not target.exists(): return new.rename(target)
  if old.exists() or old.is_symlink(): raise UmamiError(f"Unexpected backup at {old}. Check it before switching.")
  if exchange(new, target): return new.rename(old)
  target.rename(old)
  try: new.rename(target)
  except BaseException:
    if not target.exists(): old.rename(target)
    raise
def publish(new: Path): _swap_dir(new, TREE)
def _config(path):
  return f'{CONF_MARKER}\nexport OMARCHY_PATH="{path}"\n' + ("" if path == STOCK else 'export OMARCHY_PATH_TYPE="flavor"\n')
def _sudoers(path): return f'Defaults secure_path="{path}/bin:{SYSTEM_SECURE_PATH}"\n'
def point_at(path: Path):
  if path != STOCK:
    ui.write_atomic(SUDOERS, _sudoers(path), 0o440, lambda p: subprocess.run(["visudo", "-cqf", p], check=True))
  ui.write_atomic(OMARCHY_CONF, _config(path))
  if path == STOCK: SUDOERS.unlink(missing_ok=True)
  if configured_path() != str(path): raise UmamiError(f"Could not verify {OMARCHY_CONF} after selecting {path}.")
def configured_path() -> str:
  found = ""
  for line in OMARCHY_CONF.read_text().splitlines() if OMARCHY_CONF.is_file() else ():
    try: tokens = shlex.split(line, comments=True)
    except ValueError: continue
    if tokens and tokens[0] == "export": tokens = tokens[1:]
    if tokens and tokens[0].startswith("OMARCHY_PATH="): found = tokens[0].split("=", 1)[1].rstrip("/")
  return found or str(STOCK)
def locked_items(report: dict) -> list:
  t = report.get("locked") or {}
  return ([x["id"] for x in report["transforms"] if x.get("locked")] + ([f"theme {t['theme']}"] if t.get("theme") else [])
          + (["bar layout"] if t.get("bar") else []) + ui.setting_parts(t))
def installed_versions():
  try: query = ui.run(["pacman", "-Q"])
  except OSError: return None
  if query.returncode: return None
  return dict(line.split(maxsplit=1) for line in query.stdout.splitlines() if " " in line)
def _base_packages():
  versions = installed_versions() or {}
  def label(name):
    return next((f"{key} {versions[key]}" for key in (name + "-dev", name) if key in versions), "")
  return {"package": label("omarchy"), "settings": label("omarchy-settings")}
def _base_changes(report):
  # A package update can stop after installing files but before our hook starts.
  if not report or not (report.get("package") or report.get("settings")): return {}
  return {key: {"composed": report[key], "installed": current or None}
          for key, current in _base_packages().items() if report.get(key) and current != report[key]}
def update_notice(report: dict) -> tuple:
  name, ver, count = report["flavor"], report.get("package") or "the new Omarchy", len(report["transforms"])
  off = [t for t in report["transforms"] if t["status"] != "applied"]
  tail = "Omarchy runs stock after the next reboot. See: umami status" if report.get("fallback", True) else "Check the boot target with umami status."
  if report.get("error"):
    return (f"Flavor {name} could not be reapplied", f"Composing it onto {ver} stopped: {report['error']}. {tail}", "critical")
  if report["status"] == "failed":
    blocking = [t["id"] for t in off if t.get("required", True) and t["status"] in ("stale", "failed")]
    return (f"Flavor {name} could not be reapplied", f"{', '.join(blocking) or 'A required change'} no longer applies to {ver}. {tail}", "critical")
  if off or ui.stale_builtins(report):
    notes = "; ".join(f"{t['id']} {t['status']}" for t in off)
    if ui.stale_builtins(report): notes = (notes + ". " if notes else "") + "Some Umami compatibility edits no longer apply"
    applied = count - sum(t["status"] in ("stale", "failed") for t in off)
    return (f"Flavor {name} reapplied, with changes", f"On {ver}: {applied} of {count} changes applied; {notes}. See: umami status.", "normal")
  return (f"Flavor {name} reapplied", f"All {count} changes applied to {ver}.", "normal")
def notify_sessions(title: str, body: str, urgency: str = "normal"):
  for entry in sorted(Path("/run/user").iterdir()) if Path("/run/user").is_dir() else ():
    with contextlib.suppress(KeyError, OSError, subprocess.TimeoutExpired):
      if not entry.name.isdigit() or (uid := int(entry.name)) < 1000 or not (entry / "bus").exists(): continue
      env = {**_user_env(uid), "DBUS_SESSION_BUS_ADDRESS": f"unix:path={entry}/bus"}
      _run_as(pwd.getpwuid(uid).pw_name, env, ["omarchy-notification-send", "--app-name", "umami", "-u", urgency, title, body], timeout=10)
def _compose(recipe=None) -> tuple[dict, Path]:
  STATE.mkdir(parents=True, exist_ok=True)
  new, old = STATE / "tree.new", STATE / "tree.old"
  if old.exists() and not TREE.exists(): old.rename(TREE)
  if old.exists(): raise UmamiError(f"Unexpected backup at {old}. Check it before recomposing.")
  if new.exists(): shutil.rmtree(new)
  try: report = Composer(recipe or load(RECIPE, collection=False), STOCK, new).run()
  except Exception as error:
    name = recipe.name if recipe else ""
    if not name:
      with contextlib.suppress(UmamiError, OSError): name = load(RECIPE, collection=False).name
    report = {"flavor": name or "?", "status": "failed", "error": f"{type(error).__name__}: {error}"[:500], "blocking": [],
              "transforms": [], "code": [], "builtin": [], "source": str(STOCK), "composed_at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
  return {**report, **_base_packages()}, new
def _base():
  return {**_base_packages(), "source_sha256": fingerprint(STOCK, follow=True) if STOCK.is_dir() else ""}
def _publication(action):
  folders, files = {"tree": TREE}, {"report": REPORT}
  if action == "flavor":
    folders["recipe"] = RECIPE.parent
    files.update(config=OMARCHY_CONF, sudoers=SUDOERS, removed=REMOVED)
  return Publication(STATE, folders, files)
def _is_safe_directory():
  return str(TREE) in _run(["git", "config", "--system", "--get-all", "safe.directory"]).stdout.splitlines()
def _undo_publication(operation, publication):
  data = publication.rollback(operation)
  if data.get("added_safe_directory") and _is_safe_directory():
    result = _run(["git", "config", "--system", "--fixed-value", "--unset-all", "safe.directory", str(TREE)])
    if result.returncode and _is_safe_directory(): raise UmamiError(f"Could not remove the Git safe.directory entry for {TREE}.")
  publication.discard()
  operation.save(rolled_back=True, published=False)
def _publish(operation, report, new, staged=None):
  report.update(recipe=str(RECIPE), operation_id=operation.id, build=operation.data["build"], recipe_sha256=operation.data["recipe_sha256"])
  _write_report(report, new / ".flavor/report.json")
  subprocess.run(["git", "init", "-q", str(new)], check=True)
  (new / ".git/info/exclude").write_text("*\n")
  publication = _publication(operation.data["action"])
  expected = {"report": [json.dumps(report, indent=2) + "\n", 0o644]}
  if staged: expected.update(config=[_config(TREE), 0o644], sudoers=[_sudoers(TREE), 0o440], removed=None)
  operation.begin("publish")
  tree_hash = publication.prepare(operation, expected, added_safe_directory=bool(staged and not _is_safe_directory()))
  try:
    if staged: _swap_dir(staged, RECIPE.parent)
    publish(new)
    if staged:
      enable(quiet=True)
      if configured_path() != str(TREE) or SUDOERS.read_text() != _sudoers(TREE): raise UmamiError("Could not verify the boot configuration.")
    if fingerprint(RECIPE.parent) != operation.data["recipe_sha256"]: raise UmamiError("The installed recipe changed during publication.")
    if (TREE / ".flavor/recipe.toml").read_bytes() != RECIPE.read_bytes(): raise UmamiError("Published recipe does not match the installed recipe.")
    if ui.read_ledger(TREE / ".flavor/report.json", {}) != report: raise UmamiError("Published report does not match the staged report.")
    _write_report(report, REPORT)
    if ui.read_ledger(REPORT, {}) != report: raise UmamiError("Could not verify the active report.")
    operation.done(published=True, tree_sha256=tree_hash)
  except BaseException as error:
    try: _undo_publication(operation, publication)
    except Exception as recovery:
      raise UmamiError(f"{error}. Could not restore the previous publication: {recovery}. Run sudo umami repair --dry-run.") from error
    raise
  publication.discard()
  (STATE / "pending-update").unlink(missing_ok=True)
def _notify_update(report):
  try: notify_sessions(*update_notice(report))
  except Exception as error: ui.error(f"Could not send a desktop notification: {error}")
def _failure(report, error):
  return {**report, "status": "failed", "error": f"{type(error).__name__}: {error}"[:500]}
def _fallback(operation, report, hook):
  if not (STATE / "recovery.json").exists(): shutil.rmtree(sibling(TREE, "new"), ignore_errors=True)
  try:
    if configured_path() == str(TREE): point_at(STOCK)
    stock = configured_path() == str(STOCK)
  except Exception as error:
    stock = False
    report = _failure(report, UmamiError(f"{report.get('error') or 'Composition failed'}. Stock fallback failed: {error}"))
  report["fallback"] = stock
  message = report.get("error") or "Required changes could not apply: " + ", ".join(report.get("blocking", []))
  operation.fail(message, report=report, fallback=stock)
  print(ui.one_line(report))
  ui.say("umami: The current session keeps its files. " + ("Omarchy will run stock on the next boot." if stock else "Check the boot target with umami status."))
  if hook: _notify_update(report)
  return 0 if hook else 2
def _recompose(hook):
  if not RECIPE.is_file():
    if not hook: raise UmamiError(f"no flavor picked yet ({RECIPE} is missing). Pick one with: sudo umami flavor zen")
    clean_removed_tree()
    return 0
  op = Operation.start(STATE, "recompose", "?", build.identity(), hook=hook)
  report = {"flavor": "?", "transforms": [], "blocking": []}
  try:
    op.done(base=_base(), recipe_sha256=fingerprint(RECIPE.parent))
    op.begin("compose")
    report, new = _compose()
    op.data["flavor"] = report["flavor"]
    if report["status"] != "failed":
      op.done()
      if _base() != op.data["base"]: raise UmamiError("Omarchy changed during composition. Recompose again.")
      _publish(op, report, new)
  except Exception as error: report = _failure(report, error)
  if report["status"] == "failed": return _fallback(op, report, hook)
  op.finish()
  print(ui.one_line(report))
  if hook: _notify_update(report)
  return 0
def recompose(hook: bool = False) -> int:
  require_root()
  if not hook:
    with state_lock(): return _recompose(False)
  try:
    with ui.file_lock(STATE / ".lock", _held, "", wait=False): return _recompose(True)
  except Exception as error:
    with contextlib.suppress(OSError): ui.write_atomic(STATE / "pending-update", str(error) + "\n")
    ui.error(f"Update pending. Run sudo umami recompose after the current operation. {error}")
    return 0
@locked
def enable(quiet: bool = False) -> int:
  if not TREE.is_dir(): raise UmamiError("there is no composed flavor yet. Pick one with: sudo umami flavor <name>")
  if not _is_safe_directory():
    subprocess.run(["git", "config", "--system", "--add", "safe.directory", str(TREE)], check=True)
  point_at(TREE)
  REMOVED.unlink(missing_ok=True)
  if not quiet: print(f"After the next reboot, Omarchy runs the flavor ({TREE}).")
  return 0
@locked
def disable() -> int:
  point_at(STOCK)
  return print("After the next reboot, Omarchy runs stock, without a flavor.") or 0
def own_flavors() -> Path | None:
  name = os.environ.get("SUDO_USER") or os.environ.get("USER")
  try: return Path(pwd.getpwnam(name).pw_dir) / ".config/umami/flavors" if name else None
  except KeyError: return None
def flavor_dirs() -> list[Path]:
  bundled = Path(__file__).resolve().parent.parent / "examples"
  return list(dict.fromkeys(d for d in (own_flavors(), bundled if bundled.is_dir() else EXAMPLES) if d))
def find_flavor(flavor: str, dirs: list[Path] | None = None) -> Path:
  dirs = flavor_dirs() if dirs is None else dirs
  if "/" in flavor or flavor in (".", "..", "recipe.toml"):
    candidate = Path(flavor).resolve()
    if candidate.is_file() and candidate.name == "recipe.toml": return candidate.parent
    if (candidate / "recipe.toml").is_file(): return candidate
    raise UmamiError(f"No recipe.toml at {flavor}")
  if found := next((d / flavor for d in dirs if (d / flavor / "recipe.toml").is_file()), None): return found
  names = sorted({p.name for d in dirs if d.is_dir() for p in d.iterdir() if (p / "recipe.toml").is_file()})
  raise UmamiError(f"no flavor {flavor!r}" + (f". Try: {', '.join(names)}" if names else ""))
def _stage_recipe_dir(source: Path, staged: Path, *, owned=True):
  root = source.resolve()
  if staged.resolve().is_relative_to(root) or root.is_relative_to(staged.resolve()):
    raise UmamiError("Recipe and staging directory must be separate.")
  if staged.is_symlink(): staged.unlink()
  elif staged.exists(): shutil.rmtree(staged)
  def copy_dir(src_dir: Path, dst_dir: Path, seen: set[Path], boundary: Path):
    if (real := src_dir.resolve()) in seen: raise UmamiError(f"recipe symlink loop at {src_dir}")
    seen.add(real)
    dst_dir.mkdir(parents=True, exist_ok=True)
    if owned: os.chown(dst_dir, 0, 0)
    dst_dir.chmod(0o755)
    for item in sorted(src_dir.iterdir()):
      if item.name == ".git": continue
      src, dst = item, dst_dir / item.name
      if src.is_symlink() and not (src := src.resolve()).is_relative_to(boundary):
        raise UmamiError(f"recipe symlink {item.name} escapes {source}")
      if src.is_dir(): copy_dir(src, dst, seen, boundary)
      elif src.is_file():
        try:
          handle, st = ui.open_regular(src, text=False)
          with handle, open(dst, "wb") as out: shutil.copyfileobj(handle, out)
        except OSError as err: raise UmamiError(f"unsupported recipe entry: {item}") from err
        if owned: os.chown(dst, 0, 0)
        dst.chmod((st.st_mode & 0o777 & ~0o022) | 0o444)
      else: raise UmamiError(f"unsupported recipe entry: {item}")
    seen.remove(real)
  try:
    copy_dir(root, staged, set(), root)
    for origin, manifest in group_paths(staged / "recipe.toml", root).items():
      if manifest.is_relative_to(root): continue
      if staged.resolve().is_relative_to(manifest.parent): raise UmamiError("Cannot stage inside a shared group.")
      copy_dir(manifest.parent, (staged / origin).parent, set(), manifest.parent)
  except BaseException:
    shutil.rmtree(staged, ignore_errors=True)
    raise
def export(flavor: str, target: Path):
  source = find_flavor(flavor).resolve()
  if target.is_symlink() or target.exists(): raise UmamiError(f"{target} already exists. Choose a new directory.")
  if target.resolve().is_relative_to(source): raise UmamiError("Export outside the recipe directory.")
  with tempfile.TemporaryDirectory(prefix=".umami-", dir=target.parent) as scratch:
    bundle = Path(scratch) / "flavor"
    _stage_recipe_dir(source, bundle, owned=False)
    recipe = load(bundle / "recipe.toml", collection=False)
    for item in recipe.transforms:
      for name in item.get("sources", [item.get("source")] if item.get("source") else []):
        if not recipe.resolve_source(name, item).exists(): raise UmamiError(f"{item.origin} ({item.id}): missing {name}")
    bundle.rename(target)
  ui.say(f"Exported {recipe.name} to {target}")
  return 0
def _refresh_session(op):
  session = hypr_session()
  if session:
    name, uid, signature = session
    env = _user_env(uid)
    if f"OMARCHY_PATH={TREE}" in _run_as(name, env, ["systemctl", "--user", "show-environment"]).stdout.splitlines():
      result = _run_as(name, {**env, "HYPRLAND_INSTANCE_SIGNATURE": signature},
                       ["hyprctl", "dispatch", f"hl.dsp.exec_cmd([[{SELF} refresh --operation {op.id}]])"])
      if result.returncode != 0 or result.stdout.strip() != "ok": raise UmamiError("The live refresh request failed. Run umami refresh in your session.")
      return "requested"
  return "next_login"
def _activate_host(op, recipe, assume_yes=False):
  if op.data["steps"].get("system") != "ok":
    op.begin("system")
    for line in apply_system(recipe.system): print(ui.tint_action(line))
    if note := channel_note(recipe.system): print(ui.tint_action(note))
    op.done()
  if op.data["steps"].get("drops") != "ok":
    op.begin("drops")
    drop_stock(recipe.drops, recipe.name, assume_yes)
    op.done()
  op.begin("session")
  session = _refresh_session(op)
  op.finish(session=session)
  ui.say(f"Refresh requested for {recipe.name}. Check umami status for the result." if session == "requested" else f"Reboot to run {recipe.name}.")
def _reject_recipe(op, report):
  op.fail(report.get("error") or "Required changes could not apply: " + ", ".join(report["blocking"]), report=report)
  print(ui.one_line(report))
  return 2
@locked
def flavor(flavor: str, assume_yes: bool = False) -> int:
  source, current = find_flavor(flavor), configured_path()
  if current not in (str(STOCK), str(TREE)): raise UmamiError(f"Omarchy is dev-linked to {current}. Run omarchy dev unlink first.")
  staged = sibling(RECIPE.parent, "new")
  op = Operation.start(STATE, "flavor", source.name, build.identity(), source=str(source.resolve()))
  try:
    _stage_recipe_dir(source, staged)
    recipe = load(staged / "recipe.toml", collection=False)
    _check_static_system(recipe.system)
    op.done(flavor=recipe.name, recipe_sha256=fingerprint(staged), base=_base())
    ui.say(f"Flavor {recipe.name}, " + ("runs code, trusted like a package" if recipe.code else "declarative: nothing in it runs as written"))
    op.begin("compose")
    report, new = _compose(recipe)
    if report["status"] == "failed": return _reject_recipe(op, report)
    op.done()
    if fingerprint(staged) != op.data["recipe_sha256"] or _base() != op.data["base"]: raise UmamiError("Inputs changed during preview. Retry the switch.")
    op.begin("packages")
    op.save(snapshot=snapshot(f"flavor {recipe.name}") or "unknown")
    install_packages(recipe.packages, recipe.name)
    check_units(recipe.system)
    op.done()
    if fingerprint(staged) != op.data["recipe_sha256"]: raise UmamiError("Staged recipe changed. Retry the switch.")
    if (base := _base()) != op.data["base"]:
      op.begin("revalidate", base=base)
      report, new = _compose(recipe)
      if report["status"] == "failed": return _reject_recipe(op, report)
      if _base() != base: raise UmamiError("Omarchy changed again during composition. Retry the switch.")
      op.done()
    _publish(op, report, new, staged)
    print(ui.one_line(report))
    _activate_host(op, recipe, assume_yes)
    return 0
  except BaseException as error:
    op.fail(error)
    if isinstance(error, (OSError, subprocess.SubprocessError)): raise UmamiError(f"{op.data['phase']} failed: {error}") from error
    raise
  finally:
    if not (STATE / "recovery.json").exists():
      for path in (staged, sibling(TREE, "new")): shutil.rmtree(path, ignore_errors=True)
def _pacman_q(flag: str, name: str) -> bool: return _run(["pacman", flag, "--", name]).returncode == 0
def _pacman_field(flag: str, name: str, field: str, utc: bool = False) -> str:
  env = {**os.environ, "LC_ALL": "C", **({"TZ": "UTC"} if utc else {})}
  return next((l.split(":", 1)[1].strip() for l in _run(["pacman", flag, "--", name], env=env).stdout.splitlines() if l.startswith(field)), "")
def _pacman_ts(text: str, utc: bool = True) -> int | None:
  import calendar
  try: return (calendar.timegm if utc else lambda t: int(time.mktime(t)))(time.strptime(text, "%a %b %d %H:%M:%S %Y"))
  except ValueError: return None
def installed_packages() -> dict: return {name: entry["flavor"] if isinstance(entry, dict) else entry for name, entry in package_record().items()}
def package_record() -> dict: return ui.read_ledger(PACKAGES, {})
def save_packages(record: dict): ui.write_json(PACKAGES, record, unlink_empty=True)
def dropped_packages() -> dict: return ui.read_ledger(DROPPED, {})
def save_dropped(record: dict): ui.write_json(DROPPED, record, unlink_empty=True)
def load_system() -> dict: return ui.read_ledger(SYSTEM, {})
def save_system(record: dict): ui.write_json(SYSTEM, record, unlink_empty=True)
def install_date(name: str) -> str: return _pacman_field("-Qi", name, "Install Date", utc=True)
def installed_since(name: str, start: float) -> bool: return (ts := _pacman_ts(install_date(name))) is not None and ts >= int(start)
def _upgraded_not_replaced(name: str, installed_str: str, utc: bool = True) -> bool:
  if (since := _pacman_ts(installed_str, utc=utc)) is None or not PACMAN_LOG.is_file(): return False
  actions = []
  try:
    with open(PACMAN_LOG, errors="replace") as handle:
      for line in handle:
        if (m := ALPM_RE.match(line)) and m.group(3) == name:
          with contextlib.suppress(ValueError):
            if datetime.datetime.fromisoformat(m.group(1)).timestamp() > since: actions.append(m.group(2))
  except OSError: return False
  return "removed" not in actions and any(a in ("upgraded", "reinstalled") for a in actions)
def _package_file(): return STATE / "package-action.json"
def _settle_packages(action):
  kind, names, flavor = action["kind"], action["names"], action["flavor"]
  adding = kind in ("install", "restore")
  observed = [name for name in names if _pacman_q("-Q", name) == adding]
  changed = set(observed)
  if kind == "install":
    record = package_record()
    for name in observed:
      date = install_date(name)
      if date and action.get("receipts", {}).get(name) == date:
        record[name] = {"flavor": flavor, "installed": date, "utc": True}
    save_packages(record)
  elif kind == "drop":
    save_dropped({**dropped_packages(), **{name: flavor for name in observed}})
  elif kind == "restore": save_dropped({n: f for n, f in dropped_packages().items() if n not in changed})
  elif kind == "uninstall": save_packages({n: f for n, f in package_record().items() if n not in changed})
  else: raise UmamiError("Unknown package transaction. Review package-action.json.")
  path = STATE / "package-results.json"
  results = ui.read_ledger(path, {})
  if not results or results.get("operation_id") != action.get("operation_id"):
    results = {"operation_id": action.get("operation_id"), "actions": []}
  if not any(item["started"] == action["started"] for item in results["actions"]):
    results["actions"].append({**action, "confirmed": observed, "unconfirmed": sorted(set(names) - changed)})
    ui.write_json(path, results)
  _package_file().unlink(missing_ok=True)
  return sorted(set(names) - changed)
def _package_run(kind, names, flavor="", extra=()):
  if _package_file().exists(): raise UmamiError("An interrupted package transaction needs review. Run sudo umami repair --dry-run.")
  op = Operation.read(STATE).data
  action = {"kind": kind, "names": names, "extra": list(extra), "flavor": flavor, "operation_id": op.get("id"), "started": time.time()}
  ui.write_json(_package_file(), action)
  command = "omarchy-pkg-add" if kind in ("install", "restore") else "omarchy-pkg-drop"
  env = {k: v for k, v in os.environ.items() if k not in ("OMARCHY_PKG_DEFER", "OMARCHY_PKG_QUEUE_FILE")}
  result = subprocess.run([command, *names], env=env)
  action["returncode"] = result.returncode
  if kind == "install": action["receipts"] = {name: install_date(name) for name in names if installed_since(name, action["started"])}
  ui.write_json(_package_file(), action)
  unconfirmed = _settle_packages(action)
  if result.returncode or unconfirmed: raise UmamiError(f"Could not verify package {kind}: {', '.join(unconfirmed or names)}. Check umami status.")
def install_packages(packages: list, flavor: str = ""):
  if not (missing := [p["name"] for p in packages if not _pacman_q("-Q", p["name"])]): return
  for name in missing:
    if not (repo := _pacman_field("-Si", name, "Repository")):
      raise UmamiError(f"package {name} is in none of this machine's pacman repositories, and a flavor installs only from those, never the AUR.")
    ui.say(f"Installing package {name} from the {repo} repository")
  _package_run("install", missing, flavor)
def reinstall(names: list) -> bool:
  if not names: return True
  ui.say(f"Reinstalling {', '.join(names)}, which the flavor had removed")
  _package_run("restore", names)
  return True
def required_by(name: str) -> set: return set() if (v := _pacman_field("-Qi", name, "Required By").split()) in ([], ["None"]) else set(v)
def removal_set(names: list) -> list:
  if (out := _run(["pacman", "-Rsp", "--print-format", "%n", "--", *names])).returncode != 0:
    raise UmamiError(f"pacman can't remove {', '.join(names)}: " + (out.stderr or out.stdout).strip()[:300])
  return out.stdout.split()
def _confirm_drop(names, extra, prompt_lines, cancel_msg, assume_yes, flavor=None) -> bool:
  for line in prompt_lines: ui.say(line)
  if not (assume_yes or confirm("Remove them?")): return bool(ui.say(cancel_msg))
  if set(removal_set(names)) != set(names) | set(extra):
    raise UmamiError("The package removal list changed during confirmation. Review it again.")
  _package_run("drop" if flavor is not None else "uninstall", names, flavor or "", extra)
  return True
def drop_stock(names: list, flavor: str, assume_yes: bool):
  record = dropped_packages()
  if reinstall(back := sorted(n for n in record if n not in names)): save_dropped(record := {n: f for n, f in record.items() if n not in back})
  todo = []
  for name in names:
    if name in record or not _pacman_q("-Qq", name): continue
    if not _pacman_q("-Qqe", name): ui.say(f"Keeping {name}: it was installed for another package, not on its own.")
    elif reqs := required_by(name): ui.say(f"Keeping {name}: {', '.join(sorted(reqs))} needs it.")
    else: todo.append(name)
  if not todo: return
  extra = sorted(set(removal_set(todo)) - set(todo))
  lines = [f"Apps {flavor} leaves out: {', '.join(todo)}" + (f" (with {', '.join(extra)})" if extra else ""), "umami remove reinstalls them."]
  _confirm_drop(todo, extra, lines, f"Kept them. Run sudo umami flavor {flavor} to review again.", assume_yes, flavor)
def systemctl(*args) -> subprocess.CompletedProcess: return _run(["systemctl", *args])
def _ufw(*args) -> subprocess.CompletedProcess: return _run(["ufw", *args])
def channel_note(system: dict) -> str:
  if not (want := system.get("channel")): return ""
  env = {**os.environ, "OMARCHY_PATH": str(STOCK), "PATH": f"{STOCK}/bin:{SYSTEM_SECURE_PATH}"}
  current = _run([str(STOCK / "bin/omarchy-channel-current")], env=env).stdout.strip() or "unknown"
  return "" if current == want else f"  note      this machine is on {current}, and the flavor expects {want}: omarchy channel set {want} (it updates the whole system)"
def regular_users() -> list: return sorted(e.pw_name for e in pwd.getpwall() if 1000 <= e.pw_uid < 60000 and not e.pw_shell.endswith(("nologin", "false")))
def _check_static_system(system: dict):
  if (tz := system.get("timezone")) and not (Path("/usr/share/zoneinfo") / tz).is_file(): raise UmamiError(f"[system] timezone {tz} isn't a zone this machine knows.")
  if system.get("firewall") and not shutil.which("ufw"): raise UmamiError("[system] firewall opens ports with ufw, which this machine doesn't have.")
def check_units(system: dict):
  _check_static_system(system)
  if bad := next((g for g in system.get("groups", []) if _run(["getent", "group", g]).returncode != 0), None):
    raise UmamiError(f"[system] names group {bad}, which this machine doesn't have (add its [[package]]).")
  if bad := next((u for units in (system.get("services") or {}).values() for u in units if systemctl("cat", "--", u).returncode != 0), None):
    raise UmamiError(f"[system] names {bad}, which isn't installed (add its [[package]]).")
  if system.get("wake_on_lan") and not shutil.which("ethtool"): raise UmamiError("[system] wake_on_lan needs ethtool (add its [[package]]).")
def ufw_has(rule: str) -> bool:
  status = _ufw("status").stdout
  if any(t[:2] in ([rule, "ALLOW"], [rule, "LIMIT"]) and t[2:3] != ["OUT"] for l in status.splitlines() if (t := l.split())):
    return True
  if not status.strip() or "status: inactive" in status.lower():
    return any(t[:3] in (["ufw", "allow", rule], ["ufw", "limit", rule])
               or t[:4] in (["ufw", "allow", "in", rule], ["ufw", "limit", "in", rule])
               for l in _ufw("show", "added").stdout.splitlines() if (t := l.split()))
  return False
def wired_interfaces() -> list:
  net = Path("/sys/class/net")
  return sorted(d.name for d in net.iterdir() if (d / "device").exists() and not (d / "wireless").exists()
                and (d / "type").read_text().strip() == "1") if net.is_dir() else []
def add_to_groups(system: dict, record: dict) -> list:
  lines = Machine().apply(system, groups_only=True)
  record.update(load_system())
  return lines
@locked
def system_sync() -> int:
  if RECIPE.is_file():
    for line in Machine().apply(load(RECIPE, collection=False).system, groups_only=True): print(line.strip())
  return 0
def apply_system(system: dict) -> list: return Machine().apply(system)
def hypr_session():
  if not (name := os.environ.get("SUDO_USER")) or name == "root": return None
  try: uid = pwd.getpwnam(name).pw_uid
  except KeyError: return None
  sigs = sorted(hypr.iterdir(), key=lambda d: d.stat().st_mtime) if (hypr := Path(f"/run/user/{uid}/hypr")).is_dir() else []
  return (name, uid, sigs[-1].name) if sigs else None
def tree_in_use() -> bool:
  needle, skip = f"OMARCHY_PATH={TREE}".encode(), (os.getpid(), os.getppid())
  for proc in PROC.iterdir() if PROC.is_dir() else ():
    if proc.name.isdigit() and int(proc.name) not in skip:
      with contextlib.suppress(OSError):
        if needle in (proc / "environ").read_bytes().split(b"\0"): return True
  return False
def _decode_env(val: str) -> str:
  if val.startswith("$'") and val.endswith("'") and len(val) >= 3:
    def sub(match):
      esc = match.group(1)
      if esc[0] in "01234567": return chr(int(esc, 8) & 0xFF)
      return chr(int(esc[1:], 16)) if esc[0] in "xuU" else _ANSI_SIMPLE.get(esc, "\\" + esc)
    return _ANSI_ESC.sub(sub, val[2:-1])
  if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
    return val[1:-1] if val[0] == "'" else re.sub(r'\\(["\\$`\n])', lambda m: "" if m.group(1) == "\n" else m.group(1), val[1:-1])
  return val
def session_env(name: str, uid: int) -> dict:
  lines = _run_as(name, _user_env(uid), ["systemctl", "--user", "show-environment"]).stdout.splitlines()
  env = {k: _decode_env(v) for line in lines if "=" in line for k, v in (line.split("=", 1),)}
  return {**_user_env(uid), **env, "HOME": pwd.getpwuid(uid).pw_dir}
def boot_id() -> str:
  try: return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
  except OSError: return ""
def _untrack_tree():
  if TREE.exists():
    shutil.rmtree(TREE)
    _run(["git", "config", "--system", "--fixed-value", "--unset-all", "safe.directory", str(TREE)])
  REMOVED.unlink(missing_ok=True)
def clean_removed_tree():
  if not (REMOVED.is_file() and TREE.exists()) or REMOVED.read_text().strip() == boot_id(): return False
  if configured_path() == str(TREE): return bool(REMOVED.unlink())
  if tree_in_use(): return False
  _untrack_tree()
  return True
def confirm(prompt: str) -> bool: return ui.confirm(prompt)
def suite_users() -> dict:
  holders = {}
  for entry in (e for e in pwd.getpwall() if e.pw_uid >= 1000 and e.pw_uid != 65534):
    try:
      handle, st = ui.open_regular(Path(entry.pw_dir) / ".local/state/umami/plugins.json")
      with handle:
        state = json.load(handle) if st.st_size <= 1_000_000 else {}
    except (OSError, ValueError): continue
    for k, known in state.items() if isinstance(state, dict) else ():
      if k.startswith("suite:") and isinstance(known, dict) and known.get("package"):
        holders.setdefault(known["package"], []).append(entry.pw_name)
  return holders
def _same_install(name: str, entry) -> bool:
  if not (isinstance(entry, dict) and (stored := entry.get("installed"))): return True
  if entry.get("utc"): return install_date(name) == stored or _upgraded_not_replaced(name, stored, utc=True)
  return stored in (install_date(name), _pacman_field("-Qi", name, "Install Date", utc=False)) or _upgraded_not_replaced(name, stored, utc=False)
def drop_packages(assume_yes: bool):
  record = package_record()
  installed = {name for name, entry in record.items() if _pacman_q("-Q", name) and (
      _same_install(name, entry) or ui.say(f"Keeping package {name}: it was removed and installed again since the flavor installed it."))}
  present, suites = set(installed), suite_users()
  for name in sorted(present & set(suites)):
    ui.say(f"Keeping package {name}: {', '.join(suites[name])} still has its suite (umami user-sync --remove asks them; then run sudo umami remove again).")
  present -= set(suites)
  needs, drop = {name: required_by(name) for name in present}, set(present)
  while kept := {name for name in drop if needs[name] - drop}: drop -= kept
  for name in sorted(present - drop): ui.say(f"Keeping package {name}: {', '.join(sorted(needs[name] - drop))} needs it.")
  if drop:
    names, extra = sorted(drop), sorted(set(removal_set(sorted(drop))) - drop)
    lines = [f"Packages the flavor installed: {', '.join(names)}", *([f"With them, packages only they needed: {', '.join(extra)}"] if extra else [])]
    if not _confirm_drop(names, extra, lines, "Kept them. Remove them later with: sudo umami remove", assume_yes): return
  save_packages({name: entry for name, entry in record.items() if name in installed - drop})
def _remove_host(op, assume_yes):
  op.begin("system")
  for line in apply_system({}): print(ui.tint_action(line))
  op.done()
  op.begin("stock")
  linked = (current := configured_path()) not in (str(STOCK), str(TREE))
  if linked: ui.say(f"Omarchy is dev-linked to {current}. That stays as it is.")
  else: point_at(STOCK)
  if RECIPE.parent.exists(): shutil.rmtree(RECIPE.parent)
  REPORT.unlink(missing_ok=True)
  if TREE.exists() and tree_in_use():
    ui.write_atomic(REMOVED, boot_id() + "\n")
    ui.say("A session still runs the flavor. Reboot to return to stock Omarchy. Its files go at the next update or sudo umami remove.")
  else: _untrack_tree()
  op.done()
  op.begin("user")
  session = hypr_session()
  if session:
    result = _run_as(session[0], session_env(session[0], session[1]), [SELF, "user-sync", "--remove", "--all", "--operation", op.id], capture=False)
    if result.returncode: raise UmamiError("User cleanup failed. Run umami user-sync --remove, then sudo umami remove.")
  ui.say(("Everyone else" if session else "Each user") + " gets their theme, bar and settings back at their next login.")
  op.done(session="requested" if session else "next_login")
  op.begin("packages")
  if not reinstall(sorted(dropped_packages())): raise UmamiError("Restoring packages failed. Run sudo umami remove again.")
  save_dropped({})
  drop_packages(assume_yes)
  op.finish()
  ui.say("Omarchy runs stock from the next boot." if not linked else "Flavor removed.")
@locked
def remove(assume_yes: bool = False) -> int:
  cleaned = clean_removed_tree()
  try: name = load(RECIPE, collection=False).name if RECIPE.is_file() else ""
  except UmamiError: name = ui.read_json(REPORT, {}).get("flavor") or "the flavor"
  last = ui.read_ledger(STATE / "activation.json", {})
  pending = last.get("action") == "remove" and last.get("status") in ("failed", "running")
  if not (name or pending or installed_packages() or SYSTEM.is_file() or DROPPED.is_file() or (TREE.exists() and not REMOVED.is_file())):
    if cleaned: return ui.say("Deleted the removed flavor's files.") or 0
    raise UmamiError("no flavor is installed.")
  op = Operation.start(STATE, "remove", name or last.get("flavor", ""), build.identity())
  try:
    if name: ui.say(f"Removing flavor {name}.")
    op.done(snapshot=snapshot("removing the flavor") or "unknown")
    _remove_host(op, assume_yes)
  except BaseException as error:
    op.fail(error)
    raise
  return 0
def _review_recipe(operation):
  command = "explain" if operation.get("report") else "plan"
  return f"umami {command} {shlex.quote(operation.get('source') or str(RECIPE))}"

def status_data():
  from . import user
  configured, session = configured_path(), os.environ.get("OMARCHY_PATH", "").rstrip("/")
  report = ui.read_ledger(REPORT, {}) or None
  if report: report.setdefault("transforms", [])
  op = Operation.read(STATE).data
  activation = ui.read_ledger(STATE / "activation.json", {})
  machine_only = os.geteuid() == 0
  receipt = {} if machine_only else ui.read_ledger(user.session_path(), {})
  generation = (report or {}).get("operation_id") or (activation.get("id") if activation.get("action") == "remove" else None)
  if not generation or receipt.get("operation_id") != generation: receipt = {}
  if not receipt and generation and not machine_only: receipt = {"operation_id": generation, "status": "pending", "issues": []}
  recovery = [key for key, name in (("publication", "recovery.json"), ("system", "system-plan.json"), ("packages", "package-action.json"),
                                  ("update", "pending-update")) if (STATE / name).is_file()]
  base_changes = _base_changes(report)
  next_cmd = None
  if recovery or activation.get("status") in ("failed", "running"): next_cmd = "umami repair --dry-run"
  elif op.get("status") == "failed" and (op.get("report") or op.get("rolled_back")): next_cmd = _review_recipe(op)
  elif op.get("status") in ("running", "failed"): next_cmd = "umami repair --dry-run"
  elif base_changes: next_cmd = "umami repair --dry-run"
  elif receipt.get("refresh") == "failed": next_cmd = "umami refresh"
  elif receipt.get("status") == "failed":
    next_cmd = {"remove": "umami user-sync --remove", "refresh": "umami refresh"}.get(receipt.get("scope"), "umami user-sync")
  elif receipt.get("status") == "pending" and receipt.get("issues"):
    next_cmd = "umami user-sync --remove --review" if receipt.get("scope") == "remove" else "umami user-sync --review"
  elif report and configured == str(TREE) and session and session != configured: next_cmd = "Reboot to start the flavor."
  elif not report and session == str(TREE) and configured == str(STOCK): next_cmd = "Reboot to finish returning to stock Omarchy."
  elif receipt.get("status") == "pending" and report and op.get("action") == "recompose" and session == str(TREE): next_cmd = "umami refresh"
  elif report and (ui.problems(report) or ui.stale_builtins(report)): next_cmd = f"umami explain {shlex.quote(str(RECIPE))}"
  if base_changes: recovery.append("base")
  packages = ui.read_ledger(STATE / "package-results.json", {})
  return {"schema": 1, "package_actions": packages.get("actions", []) if packages.get("operation_id") == op.get("id") else [], "next_boot": configured, "this_session": session or None, "report": report, "last_attempt": op or None,
          "scope": "machine" if machine_only else "machine_and_user",
          "activation": activation or None, "user": receipt or None, "locks": locked_items(report) if report else [],
          "recovery": recovery, "base_changes": base_changes, "build": build.identity(), "next": next_cmd}

def status(as_json: bool = False, summary: bool = False) -> int:
  data = status_data()
  report, op, active, receipt = data["report"], data["last_attempt"] or {}, data["activation"] or {}, data["user"] or {}
  if as_json:
    if summary:
      data = {k: data[k] for k in ("schema", "scope", "this_session", "next_boot", "locks", "recovery", "base_changes", "next")} | {
          "active_build": (report or {}).get("build"), "active_id": (report or {}).get("operation_id"),
          "compatibility": (report or {}).get("compatibility"), "refresh": receipt.get("refresh"),
          "flavor": (report or {}).get("flavor"), "composition": (report or {}).get("status"), "operation_id": op.get("id"),
          "last_attempt": op.get("status"), "phase": op.get("phase"), "activation": active.get("status"), "user": receipt.get("status")}
      if report and (issues := ui.problems(report) + ui.stale_builtins(report)):
        data["active_issues"] = [item["id"] for item in issues]
      if blocking := (op.get("report") or {}).get("blocking"): data["blocking"] = blocking
      if "fallback" in op: data["fallback"] = op["fallback"]
      if receipt.get("issues"): data["user_issues"] = [item["action"] for item in receipt["issues"]]
    print(json.dumps(data, indent=None if summary else 2, separators=(",", ":") if summary else None))
    return 0
  configured, session = data["next_boot"], data["this_session"] or ""
  labels = {str(TREE): "flavor", str(STOCK): "stock Omarchy", "": "unknown"}
  now, boot = labels.get(session, f"{session} (dev checkout)"), labels.get(configured, f"{configured} (dev checkout)")
  where = (f"next boot: {boot} (session unknown)" if not session
           else f"{now} (this session & next boot)" if session == configured else f"{now} (this session) -> {boot} (next boot)")
  rows = [("Active", where)]
  if report:
    rows.append(("Composed", f"{ui.when(report.get('composed_at'))} onto {ui.base(report)} ({ui.applied_count(report)} applied)"))
    if stamp := report.get("build"): rows.append(("Built by", f"Umami {stamp['version']} ({stamp['revision'][:12]})"))
    for change in data["base_changes"].values():
      installed = change["installed"] or "version unknown"
      rows.append(("Base mismatch", f"tree uses {change['composed']} · installed {installed}"))
  if op: rows.append(("Last attempt", f"{op['action']} {op['flavor']} · {op['phase']} · {op['status']}"))
  if active:
    rows.append(("Machine", f"{active['action']} · {active['status']}"))
    if snapshot := active.get("snapshot"):
      if isinstance(snapshot, dict):
        snapshot = ", ".join(f"{item['path']} #{item['number']}" for item in snapshot["snapshots"]) or snapshot["status"]
      rows.append(("Snapshot", snapshot))
  if receipt:
    state = receipt["status"]
    if state == "pending" and not receipt.get("issues"): state = "awaiting confirmation from this session"
    rows.append(("User settings", state))
  elif data["scope"] == "machine": rows.append(("User settings", "run umami status as your desktop user to check"))
  elif report: rows.append(("User settings", "no confirmation recorded by this older build"))
  if data["locks"]: rows.append(("Locked", ", ".join(data["locks"])))
  if data["recovery"]: rows.append(("Unfinished", ", ".join(data["recovery"])))
  lines = ui.header_lines(report, rows) if report else ["No flavor installed.", *[f"{k}: {v}" for k, v in rows]]
  if op.get("error"): lines += ["", ui.style("Last error: ", "red") + op["error"]]
  for issue in receipt.get("issues", []): lines.append(f"  {issue['action']}: {issue['reason']}")
  if report:
    if off := ui.problems(report): lines += ["", ui.style("Needs attention:", "bold"), *ui.transform_lines(off)]
    if builtin := ui.builtin_lines(report): lines += ["", *builtin]
    if not (op.get("error") or data["recovery"] or receipt.get("refresh") == "failed" or receipt.get("status") in ("failed", "pending", "running")):
      lines += ["", ui.verdict_line(report, done=True)]
  if data["next"]: lines += ["", *ui.next_step_lines([data["next"]])]
  elif not report and not op: lines += ["Pick one with sudo umami flavor <name>."]
  for line in lines: ui.say(line)
  return 0

def _recovery_plan():
  data, op = status_data(), Operation.read(STATE)
  last, active, report = op.data, data["activation"] or {}, data["report"] or {}
  def plan(action, steps, reason="", next_cmd=None):
    return {"schema": 1, "operation_id": last.get("id"), "action": action, "steps": steps, "reason": reason, "next": next_cmd}
  def manual(reason, command="umami status"): return plan("review", [], reason, command)
  if "publication" in data["recovery"]:
    if not last: return manual("The publication record has no matching operation.")
    pub = _publication(last["action"])
    if not os.access(pub.path, os.R_OK): return manual("Checking saved boot files needs root access.", "sudo umami repair --dry-run")
    pub.inspect(op, finishing=bool(last.get("published")))
    if last.get("published"): return plan("finish", ["Discard verified staging backups"], next_cmd="sudo umami repair")
    return plan("rollback", ["Restore the previous recipe, tree, report and boot selection"], next_cmd="sudo umami repair")
  if "packages" in data["recovery"]:
    action = ui.read_ledger(_package_file(), {})
    names = ", ".join(action["names"])
    return plan("packages", [f"Check pacman records for {names}. No packages will be installed or removed."], next_cmd="sudo umami repair")
  if "update" in data["recovery"]: return manual("An update could not recompose the tree.", "sudo umami recompose")
  if active.get("action") == "remove" and active["status"] != "ok":
    return manual(active.get("error") or "Removal did not finish.", "sudo umami remove")
  if active.get("action") == "flavor" and active["status"] != "ok":
    if active["id"] != last.get("id") or report.get("operation_id") != active["id"]:
      return manual("A newer operation changed the active tree. Review the current recipe.", f"umami plan {RECIPE}")
    if active["build"] != build.identity() or active["base"] != _base() or not RECIPE.is_file() or fingerprint(RECIPE.parent) != active["recipe_sha256"]:
      return manual("The recipe, Umami or Omarchy changed since the switch.", f"umami plan {RECIPE}")
    if configured_path() != str(TREE) or ui.read_ledger(TREE / ".flavor/report.json", {}) != report or fingerprint(TREE) != active.get("tree_sha256"):
      return manual("The boot target or tree report changed independently. Left it alone.")
    steps, recipe = [], load(RECIPE, collection=False)
    if active["steps"].get("system") != "ok":
      path = STATE / "system-plan.json"
      if path.is_file() and not os.access(path, os.R_OK): return manual("Inspecting system changes needs root access.", "sudo umami repair --dry-run")
      pending = ui.read_ledger(path, {})
      if pending:
        if pending.get("desired") != recipe.system: return manual("The saved system plan belongs to a different recipe.")
        steps.extend(Machine().pending(pending))
      if not steps: steps.append("Verify machine settings")
    if active["steps"].get("drops") != "ok" and (recipe.drops or dropped_packages()):
      return manual("Package changes require a new review. No saved confirmation will be reused.", f"sudo umami flavor {RECIPE.parent}")
    return plan("resume", [*steps, "Request a session refresh if a flavor is running"], next_cmd="sudo umami repair")
  if last.get("status") in ("failed", "running"):
    reason = last.get("error") or "The operation stopped before publication."
    if last.get("rolled_back"): reason = "The previous tree was restored. Check the proposed recipe before retrying."
    return manual(reason, _review_recipe(last))
  if "system" in data["recovery"]: return manual("A machine action is pending. Review the active recipe.", "sudo umami system-sync")
  if data["base_changes"]:
    if not all(item["installed"] for item in data["base_changes"].values()):
      return manual("Could not verify the installed Omarchy packages. Check pacman before recomposing.", "pacman -Q omarchy omarchy-settings")
    return manual("The installed Omarchy packages changed since this tree was composed. Finish the system update before recomposing.", "sudo umami recompose")
  if (receipt := data["user"]) and receipt.get("status") == "running": return manual("User sync is running. Check its result in umami status.")
  if receipt and (receipt["status"] != "ok" or receipt.get("refresh") == "failed"):
    return manual("This user's session has not confirmed the switch.", data["next"] or "umami user-sync")
  return plan("none", [], "No unfinished machine changes. Check umami status as your desktop user." if data["scope"] == "machine" else "No unfinished changes.")

def _run_repair(plan):
  op = Operation.read(STATE)
  if plan["action"] == "packages":
    _settle_packages(ui.read_ledger(_package_file(), {}))
    return
  if op.id != plan["operation_id"]: raise UmamiError("A newer operation started. Run repair --dry-run again.")
  if plan["action"] == "rollback":
    _undo_publication(op, _publication(op.data["action"]))
    op.fail("The interrupted publication was rolled back. Review the recipe before switching again.")
  elif plan["action"] == "finish":
    publication = _publication(op.data["action"])
    publication.inspect(op, finishing=True)
    op.save()
    publication.discard()
    if op.data["action"] == "recompose": op.finish()
  elif plan["action"] == "resume":
    try: _activate_host(op, load(RECIPE, collection=False))
    except BaseException as error:
      op.fail(error)
      raise

def repair(dry_run=False, as_json=False):
  if not dry_run: require_root()
  with contextlib.nullcontext() if dry_run else state_lock():
    try: plan = _recovery_plan()
    except (UmamiError, OSError) as error:
      plan = {"schema": 1, "action": "review", "steps": [], "reason": str(error), "next": "umami status"}
    plan["dry_run"] = dry_run
    if not dry_run and plan["steps"]:
      with contextlib.redirect_stdout(io.StringIO()) if as_json else contextlib.nullcontext(): _run_repair(plan)
      plan["next"] = "umami status"
  if as_json: print(json.dumps(plan, indent=2))
  else:
    if plan["reason"]: ui.say(plan["reason"])
    for step in plan["steps"]: ui.say(f"  {'Would run' if dry_run else 'Completed'}  {step}")
    if plan["next"]: ui.say(f"Next: {plan['next']}")
  return 2 if plan["action"] == "review" else 0
