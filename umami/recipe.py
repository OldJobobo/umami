import difflib, json, os, re, tomllib
from dataclasses import dataclass, field
from pathlib import Path
from . import jsonedit, lua, tiers
REQUIRED_KEYS = {
    "json.add": ["file", "entries"], "menu.add": ["entries"],
    "file.add": ["path", "source"], "file.remove": ["path"], "patch": ["file", "anchor"], "diff": [], "lua.set": ["path", "value"], "lua": [],
    "plugin.hypr": ["plugin", "file"], "bind.add": ["keys", "description"], "bind.replace": ["keys", "description"], "bind.remove": ["keys"],
    "window.rule": ["match", "rules"], "command.wrap": ["command"], "command.replace": ["command", "source"],
    "shell.plugins.add": ["source"], "shell.plugins.remove": ["ids"], "shell.plugins.replace": ["plugin", "source"], "shell": ["source"],
}
OPTIONS = {
    "json.add": {"before", "after"}, "menu.add": {"before", "after"},
    "file.add": {"mode", "upstream_sha256"}, "patch": {"insert_before", "insert_after", "replace_with"},
    "diff": {"source", "sources", "strip", "edits"}, "lua": {"source", "code"},
    "command.wrap": {"before", "after", "after_on_failure"}, "command.replace": {"upstream_sha256"},
    "bind.add": {"action", "run", "lua"}, "bind.replace": {"action", "run", "lua"}, "bind.remove": {"optional"},
}
COMMON = {"id", "type", "required", "locked", "over_theme", "satisfied_if"}
LOCKABLE = {"lua.set", "lua", "bind.add", "bind.replace", "bind.remove", "plugin.hypr", "shell.plugins.remove", "window.rule"}
OVER_THEME, BAR_SECTIONS = {"lua.set", "lua"}, {"left", "centerBegin", "center", "centerEnd", "tray", "right"}
UNIT_KINDS, POWER_PROFILES, RESERVED_BG = (".service", ".socket", ".timer", ".path"), ("power-saver", "balanced", "performance"), {"recipe.toml", "report.json", "removed"}
class UmamiError(Exception): pass
class RecipeError(UmamiError): pass
@dataclass
class Transform:
  id: str
  type: str
  required: bool
  options: dict
  locked: bool = False
  over_theme: bool = False
  origin: str = "recipe.toml"
  def get(self, key, default=None): return self.options.get(key, default)
@dataclass
class Recipe:
  name: str
  path: Path
  omarchy: str = ""
  transforms: list = field(default_factory=list)
  plugins: list = field(default_factory=list)
  packages: list = field(default_factory=list)
  drops: list = field(default_factory=list)
  suites: list = field(default_factory=list)
  defaults: dict = field(default_factory=dict)
  locked: dict = field(default_factory=dict)
  system: dict = field(default_factory=dict)
  code: bool = False
  code_transforms: list = field(default_factory=list)
  groups: dict = field(default_factory=dict)
  plugin_origins: dict = field(default_factory=dict)
  @property
  def root(self) -> Path: return self.path.parent
  def resolve_source(self, source: str, transform=None) -> Path:
    root = self.groups.get(transform.origin, self.path).parent if transform else self.root
    resolved = (root / source).resolve()
    require(not Path(source).is_absolute() and resolved.is_relative_to(root.resolve()), f"source escapes the recipe directory: {source}")
    if resolved.is_dir():
      for folder, dirs, files in os.walk(resolved):
        for entry in dirs + files:
          item = Path(folder) / entry
          require(not item.is_symlink() or item.resolve().is_relative_to(resolved), f"link escapes {source}: {item}")
    return resolved
_all_list = lambda val, pred: isinstance(val, list) and all(pred(x) for x in val)
def require(ok, message: str):
  if not ok: raise RecipeError(message)
def _check_keys(table: dict, allowed: set, where: str):
  if unknown := set(table) - allowed:
    key = sorted(unknown)[0]
    similar = difflib.get_close_matches(key, sorted(allowed), n=1, cutoff=0.65)
    hint = f" Did you mean {similar[0]!r}?" if similar else ""
    raise RecipeError(f"{where}: unknown field {key!r}.{hint}")
def _match(pattern: str, value) -> bool: return isinstance(value, str) and bool(re.fullmatch(pattern, value))
def plain_text(value) -> bool: return isinstance(value, str) and bool(value) and not any(ord(ch) < 32 or ord(ch) == 127 for ch in value)
def _valid_mode(mode) -> bool: return isinstance(mode, str) and bool(re.fullmatch(r"0?[0-7]{3}", mode))
def _port_ok(rule) -> bool:
  if not _match(r"[1-9][0-9]{0,4}(:[1-9][0-9]{0,4})?/(tcp|udp)", rule): return False
  nums = [int(part) for part in rule.split("/")[0].split(":")]
  return all(num <= 65535 for num in nums) and (len(nums) == 1 or nums[0] <= nums[1])
def _iter_tables(raw_list, kind: str, req_keys=(), allowed=None, truthy: bool = False):
  require(isinstance(raw_list, list), f"[[{kind}]] must be a list of tables")
  for index, raw in enumerate(raw_list):
    where = f"{kind} #{index + 1}"
    require(isinstance(raw, dict), f"{where}: must be a table")
    if missing := [key for key in req_keys if not (raw.get(key) if truthy else key in raw)]:
      raise RecipeError(f"{where}: needs {', '.join(missing)}")
    if allowed is not None: _check_keys(raw, allowed, f"{where} ({raw.get('id') or raw.get('name')})")
    yield where, raw
_TYPE_RULES = {
    "bind.remove": (lambda raw: plain_text(raw["keys"]) and ("optional" not in raw or isinstance(raw["optional"], bool)),
                    "keys must be one line of text and optional true or false"),
    "shell.plugins.remove": (lambda raw: _all_list(raw["ids"], lambda pid: plain_text(pid) and tiers.SHELL_ID.match(pid)) and bool(raw["ids"]),
                             "ids must be a non-empty list of plugin ids"),
    "file.add": (lambda raw: "mode" not in raw or _valid_mode(raw["mode"]), 'mode must be an octal string such as "0755"'),
    "plugin.hypr": (lambda raw: tiers.plugin_file_ok(raw.get("file")), "plugin.hypr file must be a relative .lua path inside the plugin"),
    "lua": (lambda raw: ("code" in raw) != ("source" in raw), "lua needs exactly one of code, source"),
    "patch": (lambda raw: sum(key in raw for key in ("insert_before", "insert_after", "replace_with")) == 1,
              "patch needs exactly one of insert_before, insert_after, replace_with"),
    "diff": (lambda raw: ("source" in raw) != ("sources" in raw) and (
        "sources" not in raw or (bool(raw["sources"]) and _all_list(raw["sources"], lambda path: isinstance(path, str)))),
             "diff needs exactly one of source or a non-empty sources list of paths"),
}
def _check_edit(edit, where):
  entries, kind = edit.get("entries"), edit.get("type")
  require(isinstance(kind, str) and kind in ("json.add", "menu.add"), f"{where}: expected json.add or menu.add")
  require(isinstance(entries, dict) and entries and all(plain_text(k) for k in entries), f"{where}: entries must be a nonempty table")
  require(not ("before" in edit and "after" in edit) and all(plain_text(edit[k]) for k in ("before", "after") if k in edit),
          f"{where}: choose one before or after key")
  try: json.dumps(entries, allow_nan=False)
  except (TypeError, ValueError) as error: raise RecipeError(f"{where}: entries must be valid JSON") from error
  if kind == "menu.add":
    require("file" not in edit, f"{where}: menu.add uses the Omarchy menu file")
    for key, entry in entries.items():
      require(_match(r"[\w-]+(?:\.[\w-]+)*", key) and isinstance(entry, dict) and plain_text(entry.get("label")), f"{where}: {key} needs a menu label")
      _check_keys(entry, {"icon", "label", "description", "title", "aliases", "iconFont", "important", "when", "checked", "disabled",
                          "action", "target", "provider"}, f"{where} ({key})")
      for option, value in entry.items():
        valid = _all_list(value, plain_text) if option == "aliases" else isinstance(value, bool) if option == "important" else plain_text(value)
        require(valid, f"{where} ({key}): invalid menu option {option}")
  else:
    file = edit.get("file")
    require(plain_text(file) and file.endswith((".json", ".jsonc")) and not Path(file).is_absolute()
            and ".." not in Path(file).parts and str(Path(file)) == file, f"{where}: file must be a relative JSON or JSONC path")
def _check_transform(where: str, raw: dict, seen: set) -> Transform:
  tid, ttype = raw.get("id"), raw.get("type")
  require(tid and ttype, f"{where}: needs id and type")
  require(plain_text(tid) and tid not in seen, f"{where}: id must be one line of text" if not plain_text(tid) else f"{where}: duplicate id {tid!r}")
  seen.add(tid)
  tag = f"{where} ({tid})"
  require(isinstance(ttype, str) and ttype in REQUIRED_KEYS, f"{tag}: unknown type {ttype!r}")
  _check_keys(raw, COMMON | set(REQUIRED_KEYS[ttype]) | OPTIONS.get(ttype, set()), tag)
  if missing := [key for key in REQUIRED_KEYS[ttype] if key not in raw]: raise RecipeError(f"{tag}: {ttype} needs {', '.join(missing)}")
  for key in ("required", "after_on_failure"):
    require(isinstance(raw.get(key, False), bool), f"{tag}: {key} must be true or false")
  for key in ("path", "file", "source", "command", "plugin", "upstream_sha256"):
    require(key not in raw or plain_text(raw[key]), f"{tag}: {key} must be one line of text")
  for key in ("anchor", "insert_before", "insert_after", "replace_with", "before", "after", "code", "lua"):
    require(key not in raw or isinstance(raw[key], str), f"{tag}: {key} must be text")
  if "anchor" in raw: require(raw["anchor"], f"{tag}: anchor must not be empty")
  if "strip" in raw: require(type(raw["strip"]) is int and 0 <= raw["strip"] <= 2147483647, f"{tag}: strip must be a non-negative integer")
  if "sources" in raw: require(_all_list(raw["sources"], plain_text), f"{tag}: sources must be paths")
  if "satisfied_if" in raw:
    check = raw["satisfied_if"]
    require(isinstance(check, dict) and set(check) == {"file", "contains"} and plain_text(check["file"])
            and not Path(check["file"]).is_absolute() and ".." not in Path(check["file"]).parts and isinstance(check["contains"], str) and check["contains"],
            f"{tag}: satisfied_if needs file (inside the tree) and contains (literal text)")
  try:
    if ttype == "lua.set": lua.literal(raw["value"])
    if ttype in ("bind.add", "bind.replace"):
      require(plain_text(raw["keys"]) and plain_text(raw["description"]), f"{tag}: keys and description must be one line of text")
      require(sum(key in raw for key in ("action", "run", "lua")) == 1, f"{tag}: {ttype} needs exactly one of action, run, lua")
      if "action" in raw: tiers.check_action(raw["action"])
      if "run" in raw:
        require(isinstance(raw["run"], (str, dict)), f"{tag}: run must be text or a table")
        lua.literal(raw["run"])
    elif ttype == "window.rule": tiers.check_window_rule(raw["match"], raw["rules"])
    elif ttype in _TYPE_RULES: require(_TYPE_RULES[ttype][0](raw), f"{tag}: {_TYPE_RULES[ttype][1]}")
  except ValueError as error: raise RecipeError(f"{tag}: {error}") from error
  if ttype in ("json.add", "menu.add"): _check_edit(raw, tag)
  if "edits" in raw:
    for label, edit in _iter_tables(raw["edits"], "edits", ("type", "entries"), {"type", "entries", "file", "before", "after", "for_source"}):
      _check_edit(edit, f"{tag} {label}")
      if "for_source" in edit:
        require(edit["for_source"] in (raw.get("sources") or [raw["source"]]), f"{tag} {label}: for_source must name a diff from this change")
  locked, over_theme = raw.get("locked", False), raw.get("over_theme", False)
  for name, val, allowed in (("locked", locked, LOCKABLE), ("over_theme", over_theme, OVER_THEME)):
    require(isinstance(val, bool), f"{tag}: {name} must be true or false")
    require(not val or ttype in allowed, f"{tag}: {ttype} cannot be {name} (only {', '.join(sorted(allowed))})")
  require(not (over_theme and locked), f"{tag}: locked already wins over the theme; drop over_theme")
  options = {key: val for key, val in raw.items() if key not in ("id", "type", "required", "locked", "over_theme")}
  return Transform(tid, ttype, raw.get("required", False), options, locked or ttype == "shell.plugins.remove", over_theme)
def _check_plugins(raw_list) -> tuple[list, set]:
  plugins, seen = [], set()
  script_ok = lambda val: plain_text(val) and not val.startswith("/") and ".." not in Path(val).parts
  allowed = {"id", "repo", "commit", "section", "index", "note", "setup", "teardown"}
  for where, raw in _iter_tables(raw_list, "plugin", ("id", "repo", "commit"), allowed, truthy=True):
    pid = raw["id"]
    require(_match(r"[0-9a-f]{40}", raw["commit"]), f"{where} ({pid}): commit must be a full 40-character sha, so the pin is exact")
    require(isinstance(pid, str) and tiers.SHELL_ID.fullmatch(pid) and pid not in seen, f"{where}: bad or duplicate plugin id {pid!r}")
    seen.add(pid)
    require(plain_text(raw["repo"]) and ("note" not in raw or isinstance(raw["note"], str)), f"{where} ({pid}): invalid repo or note")
    require("section" not in raw or (plain_text(raw["section"]) and raw["section"] in BAR_SECTIONS), f"{where} ({pid}): section must be one of {', '.join(sorted(BAR_SECTIONS))}")
    require("index" not in raw or (type(raw["index"]) is int and raw["index"] >= 0), f"{where} ({pid}): index must be a whole number")
    require(all(step not in raw or script_ok(raw[step]) for step in ("setup", "teardown")) and ("teardown" not in raw or "setup" in raw),
            f'{where} ({pid}): setup/teardown is a script inside the plugin, and teardown needs setup')
    plugins.append(dict(raw))
  return plugins, seen
def _read(path):
  try: return tomllib.loads(path.read_text())
  except (OSError, ValueError) as error: raise RecipeError(f"cannot read recipe {path}: {error}") from error
def group_paths(path, root, *, collection=True, meta=None):
  if meta is None: meta = _read(path).get("flavor", {})
  require(isinstance(meta, dict), "[flavor] must be a table")
  names = meta.get("include", [])
  require(_all_list(names, lambda name: _match(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", name)) and len(names) == len(set(names)),
          "[flavor] include must list distinct group names, without paths")
  groups = {}
  for name in names:
    origin = f"shared/{name}/recipe.toml"
    file = root / origin
    if collection and not (root / "shared").exists(): file = root.parent / origin
    require(file.resolve() == file and file.is_file(), f"missing or linked group {origin} for {path}")
    groups[origin] = file
  return groups
def _changes(recipe, data, meta, collection):
  recipe.groups = group_paths(recipe.path, recipe.root, collection=collection, meta=meta)
  excluded = meta.get("exclude", [])
  require(_all_list(excluded, plain_text) and len(excluded) == len(set(excluded)), "[flavor] exclude must list distinct group:id entries")
  skip, targets, seen, plugins = set(excluded), {}, set(), []
  for origin, file in [*recipe.groups.items(), ("recipe.toml", recipe.path)]:
    shared = origin in recipe.groups
    section = _read(file) if shared else data
    if shared: _check_keys(section, {"transform", "plugin"}, origin)
    group = file.parent.name
    for where, raw in _iter_tables(section.get("transform", []), "transform"):
      where = f"{origin} {where}" if shared else where
      token = f"{group}:{raw.get('id')}"
      if shared and token in skip:
        skip.remove(token)
        continue
      item = _check_transform(where, raw, seen)
      item.origin = origin
      keys = []
      if item.type == "lua.set": keys.append(("setting", item.get("path")))
      if item.type.startswith("bind."): keys.append(("binding", lua.normalize_keys(item.get("keys"))))
      edits = [raw] if item.type in ("json.add", "menu.add") else item.get("edits", [])
      for edit in edits: keys.extend((jsonedit.target(edit), key) for key in edit["entries"])
      for target in keys:
        previous = targets.setdefault(target, item)
        require(previous.origin == origin, f"{origin} ({item.id}) conflicts with {previous.origin} ({previous.id}) on {target[1]}. "
                f"Exclude {Path(previous.origin).parent.name}:{previous.id} to replace it.")
      recipe.transforms.append(item)
      if reason := tiers.code_reason(item.type, item.options): recipe.code_transforms.append((item.id, reason))
    for where, raw in _iter_tables(section.get("plugin", []), "plugin"):
      pid = raw.get("id")
      token = f"{group}:plugin:{pid}"
      if shared and token in skip:
        skip.remove(token)
        continue
      if isinstance(pid, str):
        if prior := recipe.plugin_origins.get(pid):
          raise RecipeError(f"{origin} {where}: bad or duplicate plugin id {pid!r} already pinned in {prior}. Select one pin.")
        recipe.plugin_origins[pid] = origin
      plugins.append(raw)
  require(not skip, f"[flavor] unknown exclusion: {', '.join(sorted(skip))}")
  return _check_plugins(plugins)
def load(path, *, collection=True) -> Recipe:
  path = Path(path).resolve()
  data = _read(path)
  _check_keys(data, {"flavor", "transform", "defaults", "locked", "plugin", "package", "suite", "system"}, str(path))
  meta = data.get("flavor", {})
  require(isinstance(meta, dict), "[flavor] must be a table")
  _check_keys(meta, {"name", "code", "omarchy", "include", "exclude"}, "[flavor]")
  require("omarchy" not in meta or plain_text(meta["omarchy"]), "[flavor] omarchy must be a version string")
  require(isinstance(meta, dict) and meta.get("name") and plain_text(meta["name"]), "[flavor] name must be one line of text")
  require(isinstance(code := meta.get("code", False), bool), "[flavor] code must be true or false")
  recipe = Recipe(name=meta["name"], path=path, omarchy=meta.get("omarchy", ""), code=code)
  recipe.plugins, seen_plugins = _changes(recipe, data, meta, collection)
  recipe.defaults, recipe.locked = check_user_table("defaults", data.get("defaults", {})), check_user_table("locked", data.get("locked", {}))
  if overlap := set(recipe.defaults) & set(recipe.locked): raise RecipeError(f"keys in both [defaults] and [locked]: {', '.join(sorted(overlap))}")
  for bg in (table["background"] for table in (recipe.defaults, recipe.locked) if "background" in table):
    parts = Path(os.path.normpath(bg)).parts
    require(parts and parts[0] not in RESERVED_BG and parts[0] != ".." and not (recipe.groups and parts[0] == "shared"),
            f"background {bg!r} collides with reserved metadata files")
    require(recipe.resolve_source(bg).is_file(), f"background {bg} is not a file in the recipe's directory")
  if (recipe.defaults.get("apps") or {}).get("tuis"): recipe.code_transforms.append(("defaults.apps.tuis", "adds a TUI launcher that runs a shell command"))
  if recipe.code_transforms and not code:
    reasons = "; ".join(f"{tid} {reason}" for tid, reason in recipe.code_transforms)
    raise RecipeError(f"these transforms run code: {reasons}. A flavor that runs code is trusted like a package; add code = true to [flavor] to allow it")
  checked = check_packages(data.get("package", []))
  recipe.packages, recipe.drops = [pkg for pkg in checked if not pkg.get("remove")], [pkg["name"] for pkg in checked if pkg.get("remove")]
  recipe.suites = check_suites(data.get("suite", []), {pkg["name"] for pkg in recipe.packages}, seen_plugins)
  for transform in (item for item in recipe.transforms if item.type == "plugin.hypr"):
    require(transform.get("plugin") in seen_plugins, f"{transform.id}: plugin.hypr names {transform.get('plugin')!r}, which is not a [[plugin]] of this recipe")
  recipe.system = check_system(data.get("system", {}))
  return recipe
def check_system(table) -> dict:
  require(isinstance(table, dict), "[system] must be a table")
  _check_keys(table, {"boot", "sleep", "services", "groups", "timezone", "channel", "firewall", "wake_on_lan"}, "[system]")
  system, services, seen = {}, table.get("services", {}), set()
  for key, valid, msg, keep, convert in (
      ("boot", lambda val: val in ("console", "desktop"), '[system] boot is "console" or "desktop"', lambda val: val == "console", lambda val: val),
      ("sleep", lambda val: isinstance(val, bool), "[system] sleep is true or false", lambda val: not val, lambda val: val),
      ("timezone", lambda val: _match(r"[A-Za-z0-9_+-]+(/[A-Za-z0-9_+-]+)*", val), '[system] timezone is a zone such as "Europe/Amsterdam"', lambda _: True, lambda val: val),
      ("channel", lambda val: val in ("stable", "rc", "edge"), '[system] channel is "stable", "rc" or "edge"', lambda _: True, lambda val: val),
      ("wake_on_lan", lambda val: isinstance(val, bool), "[system] wake_on_lan is true or false", bool, lambda val: val),
      ("groups", lambda val: _all_list(val, lambda grp: _match(r"[a-z_][a-z0-9_-]*", grp)),
       '[system] groups is a list of group names, such as "docker"', bool, list),
      ("firewall", lambda val: isinstance(val, dict) and not set(val) - {"allow"} and _all_list(val.get("allow", []), _port_ok),
       '[system] firewall has allow, a list of ports such as "443/tcp" or "60000:61000/udp"', lambda val: bool(val.get("allow")), lambda val: {"allow": list(val["allow"])}),
  ):
    if key in table:
      require(valid(table[key]), msg)
      if keep(table[key]): system[key] = convert(table[key])
  require(isinstance(services, dict) and not set(services) - {"enable", "disable"}, "[system] services has enable and disable lists")
  for action in ("enable", "disable"):
    names = services.get(action, [])
    require(_all_list(names, lambda u: _match(r"[A-Za-z0-9][A-Za-z0-9@._-]*", u)), f"[system] services.{action} must be a list of systemd unit names")
    units = [unit if unit.endswith(UNIT_KINDS) else unit + ".service" for unit in names]
    require(not (seen & set(units)), f"[system] services: {', '.join(sorted(seen & set(units)))} is both enabled and disabled")
    seen |= set(units)
    if units: system.setdefault("services", {})[action] = units
  return system
def check_user_table(name: str, table) -> dict:
  require(isinstance(table, dict), f"[{name}] must be a table")
  user_keys = {"theme", "bar", "font", "background", "terminal", "browser", "editor", "text_size", "idle", "power_profile"}
  _check_keys(table, user_keys | ({"apps"} if name == "defaults" else set()), f"[{name}]")
  idle_ok = lambda val: isinstance(val, dict) and bool(val) and not set(val) - {"screensaver", "lock"} and all(type(s) is int and s >= 0 for s in val.values())
  for key, valid, msg in [
      ("theme", lambda val: isinstance(val, str) and plain_text(val) and plain_text(val.strip()) and not val.strip().startswith("-"), "theme must be a theme name"),
      ("font", plain_text, "font must be a font name, as omarchy font list shows it"),
      ("background", lambda val: plain_text(val) and not val.startswith("/"), "background must be an image or video in the recipe's directory"),
      ("text_size", lambda val: type(val) is int and 8 <= val <= 40, "text_size must be a size in pixels, 8 to 40"),
      ("power_profile", lambda val: val in POWER_PROFILES, f"power_profile is one of {', '.join(POWER_PROFILES)}"),
      ("idle", idle_ok, "idle has screensaver and lock, in seconds (0 turns it off)"),
      *((key, lambda val: _match(r"[a-z0-9][a-z0-9_-]*", val), f"{key} must be a name, as omarchy default {key} takes it") for key in ("terminal", "browser", "editor")),
  ]:
    require(key not in table or valid(table[key]), f"[{name}] {msg}")
  if "bar" in table: check_bar_defaults(table["bar"], name)
  if "apps" in table: check_apps(table["apps"])
  return dict(table)
def check_apps(apps):
  require(isinstance(apps, dict) and not set(apps) - {"hide", "webapps", "tuis", "open"}, "[defaults.apps] has hide, webapps, tuis and open")
  opens = apps.get("open", {})
  require(isinstance(opens, dict) and all(
      _match(r"[a-z]+/[A-Za-z0-9][A-Za-z0-9.+_-]*", m) and _match(r"[A-Za-z0-9][A-Za-z0-9._-]*\.desktop", a) for m, a in opens.items()),
      '[defaults.apps.open] maps a type to an app, such as "application/pdf" = "org.gnome.Papers.desktop"')
  launcher = lambda val: plain_text(val) and "/" not in val and not val.startswith("-") and val not in (".", "..")
  icon_ok = lambda val: plain_text(val) and not val.startswith("-") and ("://" not in val or val.startswith("https://"))
  list_of = lambda key, pred, msg: require(_all_list(apps.get(key, []), pred), f"[defaults.apps] {msg}")
  list_of("hide", launcher, 'hide is a list of launcher names, such as "YouTube"')
  list_of("webapps", lambda e: isinstance(e, dict) and set(e) == {"name", "url", "icon"} and launcher(e["name"])
          and plain_text(e["url"]) and e["url"].startswith("https://") and icon_ok(e["icon"]),
          "webapps entries need name, an https url and icon")
  list_of("tuis", lambda e: isinstance(e, dict) and set(e) == {"name", "command", "style", "icon"} and launcher(e["name"])
          and plain_text(e["command"]) and e["style"] in ("float", "tile") and icon_ok(e["icon"]),
          "tuis entries need name, command, style (float or tile) and icon")
def check_bar_defaults(bar, name="defaults"):
  require(isinstance(bar, dict), f"[{name}.bar] must be a table")
  _check_keys(bar, {"remove", "add", "move", "set"}, f"[{name}.bar]")
  require(_all_list(bar.get("remove", []), lambda wid: plain_text(wid) and not wid.startswith("-")),
          f"[{name}.bar] remove must be a list of widget ids")
  for kind in ("add", "move"):
    entries = bar.get(kind, [])
    ok = lambda e: (isinstance(e, dict) and not set(e) - {"id", "section", "index"} and plain_text(e.get("id"))
                    and plain_text(e.get("section")) and e["section"] in BAR_SECTIONS)
    require(_all_list(entries, ok), f"[{name}.bar] {kind} entries need id and a section ({', '.join(sorted(BAR_SECTIONS))}), optional index")
    require(all("index" not in e or (type(e["index"]) is int and e["index"] >= 0) for e in entries), f"[{name}.bar] {kind} index must be a whole number")
  set_ok = lambda e: isinstance(e, dict) and set(e) == {"id", "key", "value"} and isinstance(e["value"], str) and plain_text(e["id"]) and plain_text(e["key"])
  require(_all_list(bar.get("set", []), set_ok), f"[{name}.bar] set entries need id, key and a string value")
def check_packages(raw_list) -> list:
  packages, seen = [], set()
  for where, raw in _iter_tables(raw_list, "package"):
    require(_match(r"[a-z0-9@_+][a-z0-9@._+-]*", name := raw.get("name")), f"{where}: needs a package name")
    _check_keys(raw, {"name", "note", "remove"}, f"{where} ({name})")
    require(isinstance(raw.get("note", ""), str), f"{where}: note must be text")
    require(name not in seen and isinstance(raw.get("remove", False), bool), f"{where}: duplicate or invalid package {name!r}")
    seen.add(name)
    packages.append(dict(raw))
  return packages
def check_suites(raw_list, packages: set, plugins: set) -> list:
  suites, seen, cols = [], set(), ("id", "package", "command", "install", "update", "uninstall")
  for where, raw in _iter_tables(raw_list, "suite", cols, {*cols, "note"}):
    sid = raw["id"]
    require(isinstance(sid, str) and tiers.SHELL_ID.fullmatch(sid) and sid not in seen and sid not in plugins, f"{where}: bad or duplicate suite id {sid!r}")
    seen.add(sid)
    require(isinstance(raw.get("note", ""), str), f"{where}: note must be text")
    require(plain_text(raw["package"]) and raw["package"] in packages, f"{where} ({sid}): package {raw['package']!r} is not a [[package]] of this recipe")
    require(_match(r"[a-z0-9][a-z0-9._-]*", raw["command"]), f"{where} ({sid}): command must be a bare command name")
    for step in ("install", "update", "uninstall"):
      require(bool(raw[step]) and _all_list(raw[step], lambda arg: _match(r"-{0,2}[A-Za-z0-9][A-Za-z0-9._=-]*", arg)),
              f"{where} ({sid}): {step} must be a non-empty list of plain arguments")
    suites.append(dict(raw))
  return suites
