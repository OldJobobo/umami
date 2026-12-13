import contextlib, copy, pwd, shlex, shutil
from pathlib import Path
from . import ui
from .recipe import UmamiError

SLEEP = "# Written by umami: the flavor never sleeps. umami remove deletes it.\n"
WAKE = "# Written by umami: the flavor wakes on LAN. umami remove deletes it.\n[Link]\nWakeOnLan=magic\n"
KEYS = "# Written by umami for the flavor's sshd; umami remove deletes it.\nPasswordAuthentication no\nKbdInteractiveAuthentication no\nPermitRootLogin no\n"

def checked(result, label):
  if result.returncode: raise UmamiError(f"{label} failed: {(result.stderr or result.stdout).strip()[:300] or 'no details'}")
  return result.stdout.strip()

def cleaned(record):
  return {k: v for k, v in record.items() if k not in ("groups", "services", "firewall") or v}

class Machine:
  def __init__(self):
    from . import system
    self.host = system
    self.path = system.SYSTEM.with_name("system-plan.json")
    self.record = system.load_system()
    self.initial = copy.deepcopy(self.record)
    self.steps, self.observed, self.lines = [], {}, []

  def file(self, key):
    path = Path(key[1])
    if path not in (*self.host.NO_SLEEP, self.host.WAKE_ON_LAN, self.host.SSHD_KEYS_ONLY) or path.is_symlink():
      raise UmamiError(f"Refusing to manage {path}.")
    return path

  def observe(self, key):
    h, kind, arg = self.host, key[0], key[1]
    if kind == "file":
      path = self.file(key)
      return path.read_text() if path.exists() else None
    if kind == "service":
      result = h.systemctl("is-enabled", "--", arg)
      if not result.stdout.strip(): raise UmamiError(f"Cannot determine whether {arg} is enabled.")
      return result.stdout.strip()
    if kind == "boot": return checked(h.systemctl("get-default"), "reading the boot target")
    if kind == "timezone": return checked(h._run(["timedatectl", "show", "-p", "Timezone", "--value"]), "reading the timezone")
    if kind == "group":
      members = checked(h._run(["getent", "group", arg]), f"reading group {arg}").split(":")[-1].split(",")
      return key[2] in members
    if kind == "firewall":
      text = checked(h._ufw("show", "added"), "checking firewall rules")
      for line in text.splitlines():
        parts = shlex.split(line)
        if parts[:3] == ["ufw", key[2], arg] and parts[3:] == ["comment", key[3]]: return "owned"
      return "other" if h.ufw_has(arg) else None
    if kind == "wake":
      out = checked(h._run(["ethtool", arg]), f"reading Wake-on-LAN on {arg}")
      fields = dict(line.strip().split(": ", 1) for line in out.splitlines() if ": " in line)
      if "g" not in fields.get("Supports Wake-on", ""): return None
      return fields.get("Wake-on")
    raise UmamiError(f"Unknown machine action {kind}")

  def read(self, key):
    if key not in self.observed: self.observed[key] = self.observe(key)
    return self.observed[key]

  def change(self, key, value, label, undo=False):
    before = self.read(key)
    if before == value: return
    self.steps.append({"key": list(key), "before": before, "value": value, "label": label, "undo": undo, "record": copy.deepcopy(cleaned(self.record))})
    self.observed[key] = value
    self.lines.append(f"  {'restored' if undo else 'set':<9} {label}")

  def check_ssh(self):
    h = self.host
    if self.observe(("file", str(h.SSHD_KEYS_ONLY))) != KEYS:
      raise UmamiError(f"{h.SSHD_KEYS_ONLY} changed independently. Review it before enabling SSH.")
    effective = h._run(["sshd", "-T"])
    if effective.returncode or not {"passwordauthentication no", "kbdinteractiveauthentication no"} <= set(effective.stdout.lower().splitlines()):
      raise UmamiError("sshd would still accept passwords. Review its configuration before enabling it.")

  def verify_started(self, step):
    key, h = step["key"], self.host
    if key == ["file", str(h.SSHD_KEYS_ONLY)] and step["value"]: self.check_ssh()
    if key[0] != "service": return
    unit, enabled = key[1], step["value"] == "enabled"
    if step["undo"] and not enabled and unit != h.USERS_PATH_UNIT: return
    if enabled and unit == "sshd.service" and not step["undo"]: self.check_ssh()
    result = h.systemctl("is-active", "--quiet", "--", unit)
    if (result.returncode == 0) != enabled or result.returncode not in (0, 3):
      raise UmamiError(f"Could not confirm {unit} {'started' if enabled else 'stopped'}. Check systemctl status {unit} before retrying.")

  def perform(self, step):
    h, key, value, label = self.host, step["key"], step["value"], step["label"]
    kind, arg = key[:2]
    if kind == "file":
      path = self.file(key)
      if value is None:
        path.unlink(missing_ok=True)
        if path == h.WAKE_ON_LAN:
          with contextlib.suppress(OSError): path.parent.rmdir()
        if path == h.SSHD_KEYS_ONLY and h.systemctl("is-active", "--quiet", "sshd.service").returncode == 0:
          checked(h.systemctl("reload", "sshd.service"), "reloading sshd")
      else:
        if path == h.SSHD_KEYS_ONLY: checked(h._run(["ssh-keygen", "-A"]), "preparing host keys")
        ui.write_atomic(path, value)
        if path == h.SSHD_KEYS_ONLY:
          try: self.check_ssh()
          except UmamiError:
            if path.read_text() == value: path.unlink()
            raise
          if h.systemctl("is-active", "--quiet", "sshd.service").returncode == 0:
            checked(h.systemctl("reload", "sshd.service"), "reloading sshd")
      return
    if kind == "service":
      action = "enable" if value == "enabled" else "disable"
      if arg == "sshd.service" and action == "enable" and not step["undo"]: self.check_ssh()
      now = not (step["undo"] and action == "disable" and arg != h.USERS_PATH_UNIT)
      result = h.systemctl(action, *(["--now"] if now else []), "--", arg)
    elif kind == "boot": result = h.systemctl("set-default", value)
    elif kind == "timezone": result = h._run(["timedatectl", "set-timezone", value])
    elif kind == "group": result = h._run(["gpasswd", "-a" if value else "-d", key[2], arg])
    elif kind == "wake": result = h._run(["ethtool", "-s", arg, "wol", value])
    elif kind == "firewall":
      result = h._ufw(key[2], arg, "comment", key[3]) if value else h._ufw("delete", key[2], arg)
    else: raise UmamiError(f"Unknown action {label}")
    checked(result, f"setting {label}")

  def plan(self, system, groups_only=False):
    h, r = self.host, self.record
    if groups_only:
      self.groups(system.get("groups", []), add_only=True)
      return
    wanted = {unit: act for act, units in system.get("services", {}).items() for unit in units}
    services = r.setdefault("services", {})
    for unit, entry in list(services.items()):
      if wanted.get(unit) == entry["action"]: continue
      key = ("service", unit)
      current, changed = self.read(key), entry["action"] + "d"
      del services[unit]
      if current == changed and entry["was"] in ("enabled", "disabled"):
        self.change(key, entry["was"], f"{unit} {entry['was']}", undo=True)
      elif current != entry["was"]: self.lines.append(f"  kept      {unit} changed independently")
    if r.get("ssh") and wanted.get("sshd.service") != "enable":
      if r["ssh"].pop("ufw", False): self.close(("firewall", "22/tcp", "limit", "umami-sshd"))
      r.pop("ssh")
      self.unlink(h.SSHD_KEYS_ONLY, KEYS)
    if wanted.get("sshd.service") == "enable" and not r.get("ssh"):
      if self.read(("file", str(h.SSHD_KEYS_ONLY))) is not None: raise UmamiError(f"{h.SSHD_KEYS_ONLY} already exists. Check it before enabling SSH.")
      r["ssh"] = {"keys_only": True}
      self.change(("file", str(h.SSHD_KEYS_ONLY)), KEYS, "sshd keys only")
      key = ("firewall", "22/tcp", "limit", "umami-sshd")
      if shutil.which("ufw") and self.read(key) is None:
        r["ssh"]["ufw"] = True
        self.change(key, "owned", "rate-limited SSH access")
      if not any((Path(e.pw_dir) / ".ssh/authorized_keys").is_file() for e in pwd.getpwall() if e.pw_uid >= 1000):
        self.lines.append("  note      no SSH key is authorized yet. Use omarchy-setup-security-sshd to add one.")
    for unit, action in wanted.items():
      if unit in services: continue
      key = ("service", unit)
      was = self.read(key)
      if was == action + "d": continue
      if was not in ("enabled", "disabled"): raise UmamiError(f"Cannot safely change {unit} from {was}. Check systemctl is-enabled {unit}.")
      services[unit] = {"was": was, "action": action}
      self.change(key, action + "d", f"{unit} {action}d")
    target = "multi-user.target" if system.get("boot") == "console" else None
    self.setting("boot", target, "multi-user.target")
    self.setting("timezone", system.get("timezone"), r.get("timezone_set"))
    if system.get("sleep") is False:
      if "no_sleep" not in r:
        r["no_sleep"] = []
        for path, content in h.NO_SLEEP.items():
          key = ("file", str(path))
          if self.read(key) is None:
            r["no_sleep"].append(str(path))
            self.change(key, SLEEP + content, f"prevent sleep in {path.name}")
    elif "no_sleep" in r:
      if r["no_sleep"] is True: r["no_sleep"] = list(map(str, h.NO_SLEEP))
      for name in list(r["no_sleep"]):
        r["no_sleep"].remove(name)
        path = Path(name)
        if path in h.NO_SLEEP: self.unlink(path, SLEEP + h.NO_SLEEP[path])
      del r["no_sleep"]
    self.groups(system.get("groups", []))
    self.firewall(system.get("firewall", {}).get("allow", []))
    self.wake(system.get("wake_on_lan"))

  def setting(self, name, want, expected):
    r, key = self.record, (name, name)
    if not want and name not in r: return
    current = self.read(key)
    if not current: raise UmamiError(f"Cannot read the current {name}.")
    if name in r and expected and current != expected:
      self.lines.append(f"  kept      {name} {current} changed independently")
      r.pop(name)
      r.pop(name + "_set", None)
      return
    if want and want != current:
      r.setdefault(name, current)
      if name == "timezone": r["timezone_set"] = want
    if not want or want == r.get(name):
      want = r.pop(name, current)
      r.pop(name + "_set", None)
    self.change(key, want, f"{name} {want}", undo=name not in r)

  def unlink(self, path, content):
    key = ("file", str(path))
    if self.read(key) == content: self.change(key, None, f"remove {path}", undo=True)
    elif self.read(key) is not None: self.lines.append(f"  kept      {path} changed independently")

  def groups(self, wanted, add_only=False):
    h, r = self.host, self.record
    pairs = r.setdefault("groups", [])
    if not add_only:
      for user, group in list(pairs):
        if group not in wanted:
          pairs.remove([user, group])
          self.change(("group", group, user), False, f"remove {user} from {group}", undo=True)
    for group in wanted:
      for user in h.regular_users():
        key = ("group", group, user)
        if [user, group] in pairs or self.read(key): continue
        pairs.append([user, group])
        self.change(key, True, f"add {user} to {group} at next login")
    if add_only: return
    key = ("service", h.USERS_PATH_UNIT)
    if not wanted and r.pop("users_path", None):
      if self.read(key) == "enabled": self.change(key, "disabled", "stop tracking new users", undo=True)
    elif wanted and not r.get("users_path") and h.systemctl("cat", "--", h.USERS_PATH_UNIT).returncode == 0 and self.read(key) == "disabled":
      r["users_path"] = True
      self.change(key, "enabled", "track new users")

  def close(self, key):
    if self.read(key) == "owned": self.change(key, None, f"close {key[1]}", undo=True)
    elif self.read(key): self.lines.append(f"  kept      firewall rule {key[1]} changed independently")

  def firewall(self, wanted):
    owned = self.record.setdefault("firewall", [])
    for rule in list(owned):
      if rule not in wanted:
        owned.remove(rule)
        self.close(("firewall", rule, "allow", "umami"))
    for rule in wanted:
      key = ("firewall", rule, "allow", "umami")
      if rule not in owned and self.read(key) is None:
        owned.append(rule)
        self.change(key, "owned", f"allow {rule}")

  def wake(self, wanted):
    h, r = self.host, self.record
    if wanted and "wake_on_lan" not in r:
      key = ("file", str(h.WAKE_ON_LAN))
      if self.read(key) is not None: raise UmamiError(f"{h.WAKE_ON_LAN} already exists. Check it before changing Wake-on-LAN.")
      r["wake_on_lan"] = {}
      self.change(key, WAKE, "Wake-on-LAN")
      for interface in h.wired_interfaces():
        if (was := self.read(("wake", interface))) and was != "g":
          r["wake_on_lan"][interface] = was
          self.change(("wake", interface), "g", f"Wake-on-LAN on {interface}")
    elif not wanted and "wake_on_lan" in r:
      for iface, was in list(r["wake_on_lan"].items()):
        del r["wake_on_lan"][iface]
        if iface in h.wired_interfaces() and self.read(("wake", iface)) == "g":
          self.change(("wake", iface), was, f"Wake-on-LAN on {iface}", undo=True)
      del r["wake_on_lan"]
      self.unlink(h.WAKE_ON_LAN, WAKE)

  def resume(self, plan, discard=False):
    h = self.host
    if plan.get("schema") != 1: raise UmamiError(f"Unknown machine plan at {self.path}.")
    for i in range(plan["index"], len(plan["steps"])):
      step = plan["steps"][i]
      before = plan["initial"] if not i else plan["steps"][i - 1]["record"]
      if h.load_system() not in (before, step["record"]): raise UmamiError("The machine undo record changed independently. Check umami status.")
      observed = self.observe(step["key"])
      if observed == step["value"] and plan.get("started") == i:
        if not discard: self.verify_started(step)
        if step["key"] == ["file", str(h.SSHD_KEYS_ONLY)] and not discard:
          if h.systemctl("is-active", "--quiet", "sshd.service").returncode == 0:
            checked(h.systemctl("reload", "sshd.service"), "reloading sshd")
        h.save_system(step["record"])
      elif discard: break
      elif observed == step["before"]:
        plan["started"] = i
        ui.write_json(self.path, plan, private=True)
        self.perform(step)
        if self.observe(step["key"]) != step["value"]: raise UmamiError(f"Could not verify {step['label']}. Run sudo umami repair --dry-run.")
        h.save_system(step["record"])
      else: raise UmamiError(f"{step['label']} changed independently. Left it alone.")
      plan["index"] = i + 1
      ui.write_json(self.path, plan, private=True)
    if not discard:
      if any(s["key"][0] == "firewall" for s in plan["steps"]): checked(h._ufw("reload"), "reloading the firewall")
      h.save_system(plan["final"])
    self.path.unlink(missing_ok=True)
    return plan["lines"]

  def pending(self, plan):
    if plan.get("schema") != 1: raise UmamiError(f"Unknown machine plan at {self.path}.")
    index, steps = plan["index"], plan["steps"]
    if index < len(steps):
      previous = steps[index - 1]["record"] if index else plan["initial"]
      if self.initial not in (previous, steps[index]["record"]): raise UmamiError("Machine undo history changed. Left it alone.")
    for i in range(index, len(steps)):
      step = steps[i]
      key = tuple(step["key"])
      observed = self.read(key)
      if i == plan.get("started") and observed == step["value"]: self.verify_started(step)
      if not (observed == step["before"] or (i == plan.get("started") and observed == step["value"])):
        raise UmamiError(f"{step['label']} changed independently. Left it alone.")
      self.observed[key] = step["value"]
    return [s["label"] for s in steps[index:]]

  def apply(self, system, groups_only=False):
    previous = ui.read_ledger(self.path, {})
    if previous:
      if previous["desired"] == system and previous["groups_only"] == groups_only:
        self.pending(previous)
        return self.resume(previous)
      if groups_only: raise UmamiError("Complete pending machine changes with sudo umami repair first.")
      self.resume(previous, discard=True)
      self.__init__()
    self.plan(system, groups_only)
    if not self.steps and self.initial == cleaned(self.record): return self.lines
    plan = {"schema": 1, "desired": system, "groups_only": groups_only, "initial": self.initial, "final": cleaned(self.record),
            "steps": self.steps, "lines": self.lines, "index": 0}
    ui.write_json(self.path, plan, private=True)
    return self.resume(plan)
