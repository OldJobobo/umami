import calendar, contextlib, ctypes, datetime, functools, json, os, pwd, re, shlex, shutil, subprocess, time
from pathlib import Path
from . import ui
from .compose import Composer
from .recipe import UmamiError, load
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
def snapshot(why: str):
  try: result = _run(["omarchy-snapshot", "create"])
  except OSError: return
  if result.returncode == 0: ui.say(f"Took a snapshot before {why}: the boot menu can go back to it")
  elif result.returncode != 127:
    lines = re.sub(r"\x1b\[[0-9;]*m", "", result.stderr or result.stdout).strip().splitlines()
    ui.say(f"No snapshot before {why}" + (f": {lines[0][:200]}" if lines else ""))
def exchange(a: Path, b: Path) -> bool:
  try: return ctypes.CDLL(None, use_errno=True).renameat2(-100, os.fsencode(a), -100, os.fsencode(b), 2) == 0
  except (OSError, AttributeError): return False
def _swap_dir(new: Path, target: Path):
  if target.exists() and exchange(new, target): return shutil.rmtree(new)
  old = target.with_name(target.name + ".old")
  shutil.rmtree(old, ignore_errors=True)
  if target.exists(): target.rename(old)
  new.rename(target)
  shutil.rmtree(old, ignore_errors=True)
def publish(new: Path): _swap_dir(new, TREE)
def point_at(path: Path):
  ui.write_atomic(OMARCHY_CONF, f'{CONF_MARKER}\nexport OMARCHY_PATH="{path}"\n' + ("" if path == STOCK else 'export OMARCHY_PATH_TYPE="flavor"\n'))
  if path == STOCK: SUDOERS.unlink(missing_ok=True)
  else: ui.write_atomic(SUDOERS, f'Defaults secure_path="{path}/bin:{SYSTEM_SECURE_PATH}"\n', 0o440, lambda p: subprocess.run(["visudo", "-cqf", p], check=True))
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
def package_version() -> str: return next((out.stdout.strip() for name in ("omarchy-dev", "omarchy") if (out := _run(["pacman", "-Q", name])).returncode == 0), "")
def update_notice(report: dict) -> tuple:
  name, ver, count = report["flavor"], report.get("package") or "the new Omarchy", len(report["transforms"])
  off = [t for t in report["transforms"] if t["status"] != "applied"]
  tail = "Omarchy runs stock after the next reboot. See: umami status"
  if report.get("error"):
    return (f"Flavor {name} could not be reapplied", f"Composing it onto {ver} stopped: {report['error']}. {tail}", "critical")
  if report["status"] == "failed":
    blocking = [t["id"] for t in off if t.get("required", True) and t["status"] in ("stale", "failed")]
    return (f"Flavor {name} could not be reapplied", f"{', '.join(blocking) or 'A required change'} no longer applies to {ver}. {tail}", "critical")
  if off:
    notes = "; ".join(f"{t['id']} {t['status']}" for t in off)
    return (f"Flavor {name} reapplied, with changes", f"On {ver}: {count - len(off)} of {count} changes applied; {notes}. See: umami status", "normal")
  return (f"Flavor {name} reapplied", f"All {count} changes applied to {ver}.", "normal")
def notify_sessions(title: str, body: str, urgency: str = "normal"):
  for entry in sorted(Path("/run/user").iterdir()) if Path("/run/user").is_dir() else ():
    if not entry.name.isdigit() or (uid := int(entry.name)) < 1000 or not (entry / "bus").exists(): continue
    with contextlib.suppress(KeyError, OSError, subprocess.TimeoutExpired):
      env = {**_user_env(uid), "DBUS_SESSION_BUS_ADDRESS": f"unix:path={entry}/bus"}
      _run_as(pwd.getpwuid(uid).pw_name, env, ["omarchy-notification-send", "--app-name", "umami", "-u", urgency, title, body], timeout=10)
def _compose(recipe=None) -> tuple[dict, Path]:
  STATE.mkdir(parents=True, exist_ok=True)
  new, old = STATE / "tree.new", STATE / "tree.old"
  if old.exists() and not TREE.exists(): old.rename(TREE)
  for leftover in (new, old): shutil.rmtree(leftover, ignore_errors=True)
  try: report = Composer(recipe or load(RECIPE), STOCK, new).run()
  except Exception as error:
    name = recipe.name if recipe else ""
    if not name:
      with contextlib.suppress(UmamiError, OSError): name = load(RECIPE).name
    report = {"flavor": name or "?", "status": "failed", "error": f"{type(error).__name__}: {error}"[:500], "blocking": [],
              "transforms": [], "code": [], "builtin": [], "source": str(STOCK), "composed_at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
  return {**report, "package": package_version()}, new
def _finish_tree(new: Path):
  subprocess.run(["git", "init", "-q", str(new)], check=True)
  (new / ".git/info/exclude").write_text("*\n")
  publish(new)
@locked
def recompose(hook: bool = False) -> int:
  if not RECIPE.is_file():
    if not hook: raise UmamiError(f"no flavor picked yet ({RECIPE} is missing). Pick one with: sudo umami flavor zen")
    clean_removed_tree()
    return 0
  report, new = _compose()
  _write_report(report, REPORT)
  print(ui.one_line(report))
  if hook: notify_sessions(*update_notice(report))
  if report["status"] == "failed":
    shutil.rmtree(new, ignore_errors=True)
    if configured_path() == str(TREE): point_at(STOCK)
    print("umami: this session keeps running as it is; after the next reboot Omarchy runs stock.\n"
          "umami: fix the recipe (umami status shows why), then: sudo umami flavor <name>")
    return 0 if hook else 2
  _finish_tree(new)
  return 0
@locked
def enable(quiet: bool = False) -> int:
  if not TREE.is_dir(): raise UmamiError("there is no composed flavor yet. Pick one with: sudo umami flavor <name>")
  if str(TREE) not in _run(["git", "config", "--system", "--get-all", "safe.directory"]).stdout.split():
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
def find_flavor(flavor: str, dirs: list[Path]) -> Path:
  if found := next((c for c in (Path(flavor), *(d / flavor for d in dirs)) if (c / "recipe.toml").is_file()), None): return found
  names = sorted({p.name for d in dirs if d.is_dir() for p in d.iterdir() if (p / "recipe.toml").is_file()})
  raise UmamiError(f"no flavor {flavor!r}" + (f". Try: {', '.join(names)}" if names else ""))
def _stage_recipe_dir(source: Path, staged: Path):
  root = source.resolve()
  if staged.is_symlink(): staged.unlink()
  elif staged.exists(): shutil.rmtree(staged)
  def copy_dir(src_dir: Path, dst_dir: Path, seen: set[Path]):
    if (real := src_dir.resolve()) in seen: raise UmamiError(f"recipe symlink loop at {src_dir}")
    seen.add(real)
    dst_dir.mkdir(parents=True, exist_ok=True)
    os.chown(dst_dir, 0, 0)
    dst_dir.chmod(0o755)
    for item in sorted(src_dir.iterdir()):
      src, dst = item, dst_dir / item.name
      if src.is_symlink() and not (src := src.resolve()).is_relative_to(root):
        raise UmamiError(f"recipe symlink {item.name} escapes {source}")
      if src.is_dir(): copy_dir(src, dst, seen)
      elif src.is_file():
        try:
          handle, st = ui.open_regular(src, text=False)
          with handle, open(dst, "wb") as out: shutil.copyfileobj(handle, out)
        except OSError as err: raise UmamiError(f"unsupported recipe entry: {item}") from err
        os.chown(dst, 0, 0)
        dst.chmod((st.st_mode & 0o777 & ~0o022) | 0o444)
      else: raise UmamiError(f"unsupported recipe entry: {item}")
    seen.remove(real)
  try: copy_dir(root, staged, set())
  except BaseException:
    shutil.rmtree(staged, ignore_errors=True)
    raise
@locked
def flavor(flavor: str, assume_yes: bool = False) -> int:
  source, current = find_flavor(flavor, [d for d in (own_flavors(), EXAMPLES) if d]), configured_path()
  if current not in (str(STOCK), str(TREE)): raise UmamiError(f"Omarchy is dev-linked to {current}. Run omarchy dev unlink first.")
  staged, swapped = RECIPE.parent.with_name(RECIPE.parent.name + ".new"), False
  _stage_recipe_dir(source, staged)
  try:
    recipe = load(staged / "recipe.toml")
    _check_static_system(recipe.system)
    ui.say(f"Flavor {recipe.name}, " + ("runs code, trusted like a package" if recipe.code else "declarative: nothing in it runs as written"))
    snapshot(f"flavor {recipe.name}")
    install_packages(recipe.packages, recipe.name)
    check_units(recipe.system)
    live = s if (s := hypr_session()) and f"OMARCHY_PATH={TREE}" in _run_as(s[0], _user_env(s[1]), ["systemctl", "--user", "show-environment"]).stdout.splitlines() else None
    report, new = _compose(recipe)
    if report["status"] == "failed":
      shutil.rmtree(new, ignore_errors=True)
      if not RECIPE.is_file(): _write_report(report, REPORT)
      return print(ui.one_line(report)) or 2
    _swap_dir(staged, RECIPE.parent)
    swapped, report["recipe"] = True, str(RECIPE)
    _write_report(report, new / ".flavor/report.json", REPORT)
    print(ui.one_line(report))
    _finish_tree(new)
    enable(quiet=True)
    for line in [*apply_system(recipe.system), *([note] if (note := channel_note(recipe.system)) else [])]: print(ui.tint_action(line))
    drop_stock(recipe.drops, recipe.name, assume_yes)
    reloaded = bool(live and "ok" in _run_as(live[0], {**_user_env(live[1]), "HYPRLAND_INSTANCE_SIGNATURE": live[2]},
                                              ["hyprctl", "dispatch", f"hl.dsp.exec_cmd([[{SELF} refresh]])"]).stdout)
    return ui.say(f"{recipe.name} is running. Hyprland and the shell are reloading." if reloaded else f"Reboot to run {recipe.name}.") or 0
  finally:
    if not swapped: shutil.rmtree(staged, ignore_errors=True)
def _pacman_q(flag: str, name: str) -> bool: return _run(["pacman", flag, "--", name]).returncode == 0
def _pacman_field(flag: str, name: str, field: str, utc: bool = False) -> str:
  env = {**os.environ, "LC_ALL": "C", **({"TZ": "UTC"} if utc else {})}
  return next((l.split(":", 1)[1].strip() for l in _run(["pacman", flag, "--", name], env=env).stdout.splitlines() if l.startswith(field)), "")
def _pacman_ts(text: str, utc: bool = True) -> int | None:
  try: return (calendar.timegm if utc else lambda t: int(time.mktime(t)))(time.strptime(text, "%a %b %d %H:%M:%S %Y"))
  except ValueError: return None
def installed_packages() -> dict: return {name: entry["flavor"] if isinstance(entry, dict) else entry for name, entry in package_record().items()}
def package_record() -> dict: return ui.read_json(PACKAGES, {})
def save_packages(record: dict): ui.write_json(PACKAGES, record, unlink_empty=True)
def dropped_packages() -> dict: return ui.read_json(DROPPED, {})
def save_dropped(record: dict): ui.write_json(DROPPED, record, unlink_empty=True)
def load_system() -> dict: return ui.read_json(SYSTEM, {})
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
def install_packages(packages: list, flavor: str = ""):
  if not (missing := [p["name"] for p in packages if not _pacman_q("-Q", p["name"])]): return
  for name in missing:
    if not (repo := _pacman_field("-Si", name, "Repository")):
      raise UmamiError(f"package {name} is in none of this machine's pacman repositories, and a flavor installs only from those, never the AUR.")
    ui.say(f"Installing package {name} from the {repo} repository")
  start = time.time()
  if subprocess.run(["omarchy-pkg-add", *missing]).returncode != 0:
    raise UmamiError(f"installing {', '.join(missing)} failed. The current flavor is unchanged.")
  save_packages({**package_record(), **{name: {"flavor": flavor, "installed": install_date(name), "utc": True} for name in missing if installed_since(name, start)}})
def reinstall(names: list) -> bool:
  if not names: return True
  ui.say(f"Reinstalling {', '.join(names)}, which the flavor had removed")
  if subprocess.run(["omarchy-pkg-add", *names]).returncode == 0: return True
  return bool(ui.say(f"Reinstalling them failed; try again with: sudo umami remove, or omarchy-pkg-add {' '.join(names)}"))
def required_by(name: str) -> set: return set() if (v := _pacman_field("-Qi", name, "Required By").split()) in ([], ["None"]) else set(v)
def removal_set(names: list) -> list:
  if (out := _run(["pacman", "-Rsp", "--print-format", "%n", "--", *names])).returncode != 0:
    raise UmamiError(f"pacman can't remove {', '.join(names)}: " + (out.stderr or out.stdout).strip()[:300])
  return out.stdout.split()
def _confirm_drop(names: list[str], prompt_lines: list[str], cancel_msg: str, assume_yes: bool) -> bool:
  for line in prompt_lines: ui.say(line)
  if not (assume_yes or confirm("Remove them?")): return bool(ui.say(cancel_msg))
  if subprocess.run(["omarchy-pkg-drop", *names]).returncode != 0: raise UmamiError(f"removing {', '.join(names)} failed.")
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
  if _confirm_drop(todo, lines, f"Kept them. Remove them later with: sudo umami flavor {flavor} --yes", assume_yes):
    save_dropped({**record, **{n: flavor for n in todo}})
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
def wake_on_lan(record: dict) -> list:
  ui.write_atomic(WAKE_ON_LAN, "# Written by umami: the flavor wakes on LAN. umami remove deletes it.\n[Link]\nWakeOnLan=magic\n")
  was, lines = {}, []
  for iface in wired_interfaces():
    out = _run(["ethtool", iface]).stdout.splitlines()
    val = lambda key: next((l.split(":", 1)[1].strip() for l in out if l.strip().startswith(key)), "")
    if "g" not in val("Supports Wake-on"): continue
    if (cur := val("Wake-on")) != "g" and _run(["ethtool", "-s", iface, "wol", "g"]).returncode == 0: was[iface] = cur or "d"
    lines.append(f"  wake      on LAN through {iface}")
  record["wake_on_lan"] = was
  return lines or ["  note      no wired interface here can wake on LAN; it applies to one plugged in later"]
def add_to_groups(system: dict, record: dict) -> list:
  lines, have = [], {tuple(pair) for pair in record.setdefault("groups", [])}
  for group in system.get("groups", []):
    members = _run(["getent", "group", group]).stdout.strip().split(":")[-1].split(",")
    for user in regular_users():
      if (user, group) not in have and user not in members and _run(["gpasswd", "-a", user, group]).returncode == 0:
        record["groups"].append([user, group])
        save_system(record)
        lines.append(f"  added     {user} to {group} (from their next login)")
  return lines
@locked
def system_sync() -> int:
  if not RECIPE.is_file(): return 0
  for line in add_to_groups(load(RECIPE).system, record := load_system()): print(line.strip())
  save_system({k: v for k, v in record.items() if k != "groups" or v})
  return 0
def keys_only(record: dict) -> list:
  lines = []
  _run(["ssh-keygen", "-A"])
  ui.write_atomic(SSHD_KEYS_ONLY, "# Written by umami for the flavor's sshd; umami remove deletes it.\n"
                                   "PasswordAuthentication no\nKbdInteractiveAuthentication no\nPermitRootLogin no\n")
  if (eff := _run(["sshd", "-T"])).returncode != 0 or not {"passwordauthentication no", "kbdinteractiveauthentication no"} <= {l.lower() for l in eff.stdout.splitlines()}:
    SSHD_KEYS_ONLY.unlink()
    raise UmamiError("sshd would still accept passwords (another sshd config overrides umami's), so it stays off.")
  record["ssh"] = {"keys_only": True}
  if shutil.which("ufw") and not ufw_has("22/tcp") and _ufw("limit", "22/tcp", "comment", "umami-sshd").returncode == 0:
    _ufw("reload")
    record["ssh"]["ufw"] = True
    lines.append("  opened    port 22 in the firewall, rate limited")
  if not any((Path(e.pw_dir) / ".ssh/authorized_keys").is_file() for e in pwd.getpwall() if e.pw_uid >= 1000):
    lines.append("  note      no SSH key is authorized yet, and passwords are off: omarchy-setup-security-sshd adds one")
  return lines
def apply_system(system: dict) -> list:
  record, lines, closed, opened = load_system(), [], False, False
  services, wanted = record.setdefault("services", {}), {u: act for act, units in (system.get("services") or {}).items() for u in units}
  undo_svc = {("enable", False): (("disable", "--"), "  disabled  {} (stops at the next boot)"), ("disable", True): (("enable", "--now", "--"), "  enabled   {} again")}
  try:
    for unit, entry in list(services.items()):
      if wanted.get(unit) == entry["action"]: continue
      if spec := undo_svc.get((entry["action"], entry["was"] == "enabled")):
        systemctl(*spec[0], unit)
        lines.append(spec[1].format(unit.removesuffix(".service")))
      del services[unit]
    if record.get("ssh") and wanted.get("sshd.service") != "enable":
      entry = record.pop("ssh")
      SSHD_KEYS_ONLY.unlink(missing_ok=True)
      if systemctl("is-active", "--quiet", "sshd.service").returncode == 0: systemctl("reload", "sshd.service")
      if entry.get("ufw"):
        _ufw("delete", "limit", "22/tcp")
        closed = True
      lines.append("  removed   sshd's keys-only setting")
    if system.get("boot") != "console" and (val := record.pop("boot", None)):
      systemctl("set-default", val)
      lines.append("  restored  booting to the desktop")
    if system.get("sleep") is not False and "no_sleep" in record:
      for path in (NO_SLEEP if (created := record.pop("no_sleep")) is True else map(Path, created)): path.unlink(missing_ok=True)
      lines.append("  restored  sleep")
    if not system.get("groups") and record.pop("users_path", None): systemctl("disable", "--now", USERS_PATH_UNIT)
    if not system.get("timezone") and (was := record.pop("timezone", None)):
      _run(["timedatectl", "set-timezone", was])
      lines.append(f"  restored  timezone {was}")
    keep_g = set(system.get("groups", []))
    for pair in [p for p in record.get("groups", []) if p[1] not in keep_g]:
      _run(["gpasswd", "-d", *pair])
      lines.append(f"  removed   {pair[0]} from {pair[1]}")
    record["groups"] = [p for p in record.get("groups", []) if p[1] in keep_g]
    keep_p = set((system.get("firewall") or {}).get("allow", []))
    for rule in [r for r in record.get("firewall", []) if r not in keep_p]:
      _ufw("delete", "allow", rule)
      record["firewall"].remove(rule)
      closed = True
      lines.append(f"  closed    port {rule}")
    if "wake_on_lan" in record and not system.get("wake_on_lan"):
      for iface, was in record.pop("wake_on_lan").items(): _run(["ethtool", "-s", iface, "wol", was])
      WAKE_ON_LAN.unlink(missing_ok=True)
      with contextlib.suppress(OSError): WAKE_ON_LAN.parent.rmdir()
      lines.append("  restored  wake-on-LAN as it was")
    for unit, action in wanted.items():
      if unit in services: continue
      was = systemctl("is-enabled", "--", unit).stdout.strip() or "unknown"
      if unit == "sshd.service" and action == "enable" and not record.get("ssh"): lines += keys_only(record)
      if (res := systemctl(action, "--now", "--", unit)).returncode != 0: raise UmamiError(f"systemctl {action} {unit} failed: " + (res.stderr or res.stdout).strip()[:300])
      services[unit] = {"action": action, "was": was}
      lines.append(f"  {action + 'd':<9} {unit.removesuffix('.service')}")
    if system.get("boot") == "console" and not record.get("boot"):
      record["boot"] = systemctl("get-default").stdout.strip() or "graphical.target"
      systemctl("set-default", "multi-user.target")
      lines.append("  boot      to a console from the next boot (sudo systemctl start sddm for the desktop)")
    if system.get("sleep") is False and "no_sleep" not in record:
      record["no_sleep"] = [str(p) for p in NO_SLEEP if not p.exists()]
      for p in record["no_sleep"]:
        ui.write_atomic(Path(p), "# Written by umami: the flavor never sleeps. umami remove deletes it.\n" + NO_SLEEP[Path(p)])
      lines.append("  sleep     off: no suspend on idle, lid or key, and none in the menu (the lid from the next boot)")
    lines += add_to_groups(system, record)
    if system.get("groups") and not record.get("users_path") and systemctl("cat", "--", USERS_PATH_UNIT).returncode == 0:
      systemctl("enable", "--now", USERS_PATH_UNIT)
      record["users_path"] = True
    if (tz := system.get("timezone")) and (cur := _run(["timedatectl", "show", "-p", "Timezone", "--value"]).stdout.strip()) != tz:
      if _run(["timedatectl", "set-timezone", tz]).returncode != 0: raise UmamiError(f"setting timezone {tz} failed.")
      record.setdefault("timezone", cur or "UTC")
      lines.append(f"  timezone  {tz}")
    if system.get("timezone") == record.get("timezone"): record.pop("timezone", None)
    for rule in (r for r in (system.get("firewall") or {}).get("allow", []) if r not in record.setdefault("firewall", []) and not ufw_has(r)):
      if _ufw("allow", rule, "comment", "umami").returncode != 0: raise UmamiError(f"ufw allow {rule} failed.")
      record["firewall"].append(rule)
      opened = True
      lines.append(f"  opened    port {rule} in the firewall")
    if system.get("wake_on_lan") and "wake_on_lan" not in record: lines += wake_on_lan(record)
  finally:
    if opened or closed: _ufw("reload")
    save_system({k: v for k, v in record.items() if k not in ("firewall", "groups", "services") or v})
  return lines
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
    _run(["git", "config", "--system", "--unset-all", "safe.directory", str(TREE)])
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
    if not _confirm_drop(names, lines, "Kept them. Remove them later with: sudo umami remove", assume_yes): return
  save_packages({name: entry for name, entry in record.items() if name in installed - drop})
@locked
def remove(assume_yes: bool = False) -> int:
  cleaned = clean_removed_tree()
  try: name = load(RECIPE).name if RECIPE.is_file() else ""
  except UmamiError: name = ui.read_json(REPORT, {}).get("flavor") or "the flavor"
  if not (name or installed_packages() or SYSTEM.is_file() or DROPPED.is_file() or (TREE.exists() and not REMOVED.is_file())):
    if cleaned: return ui.say("Deleted the removed flavor's files.") or 0
    raise UmamiError("no flavor is installed.")
  if name: ui.say(f"Removing flavor {name}.")
  snapshot("removing the flavor")
  if session := hypr_session():
    _run_as(session[0], session_env(session[0], session[1]), [SELF, "user-sync", "--remove", "--all", *(["--yes"] if assume_yes else [])], capture=False)
  ui.say(("Everyone else" if session else "Each user") + " gets their theme, bar and settings back at their next login.")
  for line in apply_system({}): print(ui.tint_action(line))
  if reinstall(sorted(dropped_packages())): save_dropped({})
  pkg_error = None
  try: drop_packages(assume_yes)
  except UmamiError as err: pkg_error = err
  linked = (current := configured_path()) not in (str(STOCK), str(TREE))
  ui.say(f"Omarchy is dev-linked to {current}; that stays as it is.") if linked else point_at(STOCK)
  if RECIPE.parent.exists(): shutil.rmtree(RECIPE.parent)
  REPORT.unlink(missing_ok=True)
  if TREE.exists() and tree_in_use():
    ui.write_atomic(REMOVED, boot_id() + "\n")
    ui.say("A session still runs the flavor. Reboot to return to stock Omarchy.\nAfter the reboot, its files go at the next Omarchy update, or now with: sudo umami remove")
  else:
    _untrack_tree()
    if not pkg_error: ui.say("Omarchy runs stock from the next boot." if name and not linked else "Done.")
  if pkg_error: raise pkg_error
  return 0
def status(as_json: bool = False) -> int:
  configured, session = configured_path(), os.environ.get("OMARCHY_PATH", "")
  report = json.loads(REPORT.read_text()) if REPORT.is_file() else None
  if as_json: return print(json.dumps({"next_boot": configured, "this_session": session or None, "report": report}, indent=2)) or 0
  if not report: return ui.say(f"No flavor installed. Pick one with: {ui.style('sudo umami flavor <name>', 'cyan')}") or 0
  labels = {str(TREE): "flavor", str(STOCK): "stock Omarchy", "": "unknown"}
  now, boot = labels.get(session.rstrip("/"), f"{session} (dev checkout)"), labels.get(configured.rstrip("/"), f"{configured} (dev checkout)")
  where = (f"next boot: {boot} (session unknown)" if not session
           else f"{now} (this session & next boot)" if session.rstrip("/") == configured.rstrip("/")
           else f"{now} (this session) -> {boot} (next boot)")
  lines = ui.header_lines(report, [("Active", where), ("Composed", f"{ui.when(report['composed_at'])} onto {ui.base(report)} ({ui.applied_count(report)} applied)")])
  if off := ui.problems(report): lines += ["", ui.style("Needs attention:", "bold"), *ui.transform_lines(off)]
  if builtin := ui.builtin_lines(report): lines += ["", *builtin]
  lines += ["", ui.verdict_line(report, done=True), *ui.next_step_lines(ui.next_steps(report, report["flavor"]))]
  for line in lines: ui.say(line)
  return 0
