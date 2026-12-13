import datetime, hashlib, json, os, re, shutil, subprocess
from dataclasses import dataclass, field
from pathlib import Path
from . import ipc, jsonedit, lua, tiers, ui
from .recipe import Recipe, RecipeError, UmamiError, require
REPORT_DIR, WRAPPED_DIR, FLAVOR_PLUGINS = ".flavor", "bin/.flavor", "shell/plugins/flavor"
FLAVOR_LUA, LOCKED_LUA, LOCKED_ENTRY = "default/hypr/flavor.lua", "default/hypr/flavor-locked.lua", "default/hypr/toggles.lua"
OVER_THEME_LUA, THEME_ANCHOR = "default/hypr/flavor-over-theme.lua", 'require_optional.module("omarchy.current.theme.hyprland")'
USER_SYNC, PRIVILEGED_MARKER, LIVE_TREE = "/usr/lib/umami/bin/umami user-sync", "omarchy_security_require_source_root", "/var/lib/umami/tree"
LUA_HOOK_ANCHORS = (THEME_ANCHOR, 'require("default.hypr.software-rendering")')
_NOT_STOCK = lambda old, var="OMARCHY_PATH": (old, old.replace('"/usr/share/omarchy"', f'"/usr/share/omarchy" && ${var} != "{{tree}}"'))
_KEEP_TREE = lambda line: (f"  {line}\n", f'  [[ $OMARCHY_PATH == "{{tree}}" ]] || {line}\n')
BUILTIN_PATCHES = [
    ("channel-check", "bin/omarchy-channel-set", "switching channel keeps the flavor", True, *_NOT_STOCK('if [[ -z $dev_checkout && $OMARCHY_PATH != "/usr/share/omarchy" ]]; then')),
    ("channel-unlink", "bin/omarchy-channel-set", "switching channel doesn't point Omarchy back at stock", True, *_KEEP_TREE("omarchy-dev-unlink --no-reboot")),
    ("channel-export", "bin/omarchy-channel-set", "the update after a switch runs from the flavor", True, *_KEEP_TREE("export OMARCHY_PATH=/usr/share/omarchy")),
    ("channel-current", "bin/omarchy-channel-current", "the channel reads stable or edge, not dev", True, *_NOT_STOCK('if [[ $OMARCHY_PATH != "/usr/share/omarchy" ]]; then')),
    ("version", "bin/omarchy-version", "the version reads the package's, not dev", True, *_NOT_STOCK('if [[ $omarchy_path != "/usr/share/omarchy" ]]; then', "omarchy_path")),
    ("version-branch", "bin/omarchy-version-branch", "no dev branch is reported", True, *_NOT_STOCK('[[ $omarchy_path != "/usr/share/omarchy" ]] || exit 1', "omarchy_path")),
    ("update-dev", "bin/omarchy-update-dev", "omarchy update doesn't treat the tree as a checkout", True, *_NOT_STOCK('[[ $OMARCHY_PATH != "/usr/share/omarchy" ]] || exit 0')),
    ("plugin-enable", "bin/omarchy-plugin-enable", "a plugin the flavor removed says so", False, "  fail \"plugin '$id' is not known; run: omarchy-shell shell rescanPlugins\"",
     '  grep -qxF -- "$id" "{tree}/.flavor/removed" 2>/dev/null &&\n'
     '    fail "plugin \'$id\' is not available: this machine\'s flavor removes it (see: umami status)"\n'
     '  fail "plugin \'$id\' is not known; run: omarchy-shell shell rescanPlugins"'),
]
class Stale(Exception): pass
def _need(ok, message: str):
  if not ok: raise Stale(message)
@dataclass
class Result:
  id: str
  type: str
  required: bool
  status: str = "applied"
  detail: str = ""
  warnings: list = field(default_factory=list)
  changed: list = field(default_factory=list)
  locked: bool = False
  over_theme: bool = False
  what: str = ""
  origin: str = "recipe.toml"
  matched: str = ""
  verify: str = ""
def describe(transform) -> str:
  opts = transform.options
  short = lambda val, limit=48: val if len(val) <= limit else val[:limit - 1] + "…"
  srcs = opts.get("sources") or [opts.get("source")]
  rule_fmt = lambda: " ".join(f"{k} {v}" for k, v in (opts.get("match") or {}).items()) + ": " + ", ".join(
      k if v is True else f"{k} {lua.literal(v)}" for k, v in (opts.get("rules") or {}).items())
  bind_fmt = lambda: f"{opts.get('keys')}: {short(str(opts.get('description') or ''), 36)}"
  return {
      "diff": lambda: short(str(srcs[0])) + (f" (+{len(srcs) - 1} fallback)" if len(srcs) > 1 else ""),
      "menu.add": lambda: short("add menu items " + ", ".join(opts["entries"])),
      "json.add": lambda: short(f"add {', '.join(opts['entries'])} to {opts['file']}"),
      "window.rule": lambda: short(rule_fmt(), 60),
      "lua.set": lambda: f"{opts.get('path')} = {lua.literal(opts.get('value'))}", "bind.remove": lambda: f"unbind {opts.get('keys')}",
      "bind.add": bind_fmt, "bind.replace": bind_fmt,
      "patch": lambda: f"edit {opts.get('file')}", "file.add": lambda: f"add {opts.get('path')}", "file.remove": lambda: f"remove {opts.get('path')}",
      "command.wrap": lambda: f"wrap {opts.get('command')}", "command.replace": lambda: f"replace {opts.get('command')}",
      "shell.plugins.remove": lambda: "remove " + ", ".join(opts.get("ids") or []), "plugin.hypr": lambda: f"{opts.get('plugin')}'s {opts.get('file')}",
      "lua": lambda: short(str(opts.get("source") or "inline Lua")),
  }.get(transform.type, lambda: short(str(opts.get("source") or opts.get("plugin") or "")))()
def sha256(path: Path) -> str: return hashlib.sha256(path.read_bytes()).hexdigest()
def copy_tree(source: Path, dest: Path):
  require(source.is_dir(), f"source directory not found: {source}")
  try: subprocess.run(["cp", "-rL", "--preserve=mode,timestamps", "--reflink=auto", f"{source}/.", str(dest)], check=True, capture_output=True, text=True)
  except subprocess.CalledProcessError as error: raise RecipeError(f"cannot copy {source}: {(error.stderr or error.stdout or str(error)).strip()}") from error
def scan_manifests(root, paths=None) -> dict:
  found = {}
  for path in sorted((root / "shell/plugins").rglob("*.json") if paths is None else paths):
    if (path.name == "manifest.json" or path.name.endswith(".manifest.json")) and isinstance(data := ui.read_json(path), dict) and data.get("id"):
      found.setdefault(data["id"], path)
  return found
class Composer:
  LIVE_TREE, BUILTIN_PATCHES = LIVE_TREE, BUILTIN_PATCHES
  def __init__(self, recipe: Recipe, source: Path, dest: Path, selection=None):
    self.selection = selection
    self.recipe, self.source, self.dest = recipe, Path(source).resolve(), Path(dest).resolve()
    self.results, self.unbound_keys, self.added_keys, self._hypr = [], set(), {}, None
    self._lua = {"default": ([], []), "locked": ([], []), "over_theme": ([], [])}
  def inside(self, relative: str) -> Path:
    path = (self.dest / relative).resolve()
    require(path.is_relative_to(self.dest) and path != self.dest, f"path escapes the tree: {relative}")
    return path
  def rel(self, path: Path) -> str: return str(path.relative_to(self.dest))
  def resolve_file(self, name: str, transform) -> Path:
    source = self.recipe.resolve_source(name, transform)
    require(source.is_file(), f"source not found: {name}")
    return source
  def command(self, name: str) -> Path:
    require(re.fullmatch(r"omarchy-[A-Za-z0-9._-]+", name), f"not an omarchy command name: {name!r}")
    path = self.dest / "bin" / name
    _need(path.is_file(), f"command {name} no longer exists upstream")
    return path
  def check_upstream_hash(self, path: Path, expected, result: Result):
    if not expected: result.warnings.append(f"no upstream_sha256 recorded for {self.rel(path)}; upstream changes to it won't be detected")
    elif (actual := sha256(self.source / self.rel(path))) != expected:
      result.status = "drift"
      result.warnings.append(f"{self.rel(path)} changed upstream (sha256 {actual[:12]}, recipe expects {expected[:12]})")
  def t_file_add(self, transform, result):
    target, source = self.inside(transform.get("path")), self.resolve_file(transform.get("source"), transform)
    if (self.source / self.rel(target)).is_file(): self.check_upstream_hash(target, transform.get("upstream_sha256"), result)
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)
    if (mode := transform.get("mode")) is not None: target.chmod(int(mode, 8))
    result.changed.append(self.rel(target))
  def t_file_remove(self, transform, result):
    target = self.inside(transform.get("path"))
    _need(target.exists(), f"{transform.get('path')} no longer exists upstream")
    shutil.rmtree(target) if target.is_dir() else target.unlink()
    result.changed.append(self.rel(target))
  def t_patch(self, transform, result):
    target = self.inside(transform.get("file"))
    _need(target.is_file(), f"{transform.get('file')} no longer exists upstream")
    text, anchor = target.read_text(), transform.get("anchor")
    _need(text.count(anchor) == 1, f"anchor found {text.count(anchor)} times in {transform.get('file')} (needs exactly 1)")
    edits = {"insert_before": lambda val: val + anchor, "insert_after": lambda val: anchor + val, "replace_with": lambda val: val}
    target.write_text(text.replace(anchor, next(fn(transform.get(k)) for k, fn in edits.items() if k in transform.options)))
    result.changed.append(self.rel(target))
  def _prepare_edits(self, edits, name=None):
    files = {}
    for edit in edits:
      if edit.get("for_source", name) != name: continue
      rel = jsonedit.target(edit)
      path = self.inside(rel)
      _need(path.is_file(), f"{rel} no longer exists upstream")
      content = files[rel] if rel in files else path.read_text()
      try: files[rel] = jsonedit.insert(content, edit)
      except jsonedit.Outdated as error: raise Stale(str(error)) from error
    return files
  def _write_edits(self, files, result):
    for rel, text in files.items():
      try: self.inside(rel).write_text(text)
      except (RecipeError, OSError) as error: raise UmamiError(f"Could not finish {result.id}. Discard this tree. {error}") from error
      result.changed.append(rel)
  def t_json_add(self, transform, result):
    self._write_edits(self._prepare_edits([{"type": transform.type, **transform.options}]), result)
  t_menu_add = t_json_add
  def t_diff(self, transform, result):
    names, reasons = transform.get("sources") or [transform.get("source")], []
    env = {**os.environ, "GIT_CEILING_DIRECTORIES": str(self.dest.resolve().parent)}
    base = ["git", "apply", f"-p{int(transform.get('strip', 1))}", "--whitespace=nowarn"]
    git_apply = lambda args, check=False: subprocess.run(base + args, cwd=self.dest, env=env, capture_output=True, text=True, check=check)
    for name in names:
      src = str(self.resolve_file(name, transform))
      if (check := git_apply(["--check", src])).returncode != 0:
        reasons.append(f"{name}: {next((line for line in check.stderr.splitlines() if line.startswith('error:')), check.stderr.strip()).removeprefix('error: ')}")
        continue
      stat = git_apply(["--numstat", "-z", src], check=True)
      paths = [entry.split("\t", 2)[-1] for entry in stat.stdout.split("\0") if entry.strip()]
      try: edits = self._prepare_edits(transform.get("edits", []), name)
      except Stale as error:
        reasons.append(f"{name}: {error}")
        continue
      for rel in edits:
        require(not any(p == rel or p.startswith(rel + "/") or rel.startswith(p + "/") for p in paths),
                f"{rel} is in both the patch and structured edits")
      git_apply([src], check=True)
      result.changed.extend(paths)
      self._write_edits(edits, result)
      result.matched = name
      if len(names) > 1: result.warnings.append(f"applied {name}")
      return
    raise Stale("no longer applies: " + "; ".join(reasons))
  def t_lua(self, transform, result):
    code = (self.resolve_file(transform.get("source"), transform).read_text() if "source" in transform.options else str(transform.get("code"))).strip("\n")
    require(code, "lua needs code")
    self.add_lua(transform, "lua", code, result)
  def t_plugin_hypr(self, transform, result):
    path = f"/.config/omarchy/plugins/{transform.get('plugin')}/{transform.get('file')}"
    code = ('do\n  local file = (os.getenv("HOME") or "") .. ' + lua.literal(path)
            + '\n  local handle = io.open(file, "r")\n  if handle then\n    handle:close()\n    pcall(dofile, file)\n  end\nend')
    self.add_lua(transform, f"{transform.get('plugin')}'s {transform.get('file')}, if installed", code, result)
  def _hypr_index(self):
    if self._hypr is None: self._hypr = self.selection.hypr_index(self.dest) if self.selection else lua.scan_hypr(self.dest / "default/hypr")
    return self._hypr
  def t_lua_set(self, transform, result):
    try: chunk = f"hl.config({lua.literal(lua.nested(transform.get('path'), transform.get('value')))})"
    except ValueError as error: raise RecipeError(str(error)) from error
    if (leaf := transform.get("path").split(".")[-1]) not in self._hypr_index()[2]:
      result.verify = "Hyprland"
      result.warnings.append(f"{leaf} is not set anywhere in Omarchy's defaults; Hyprland validates it at load")
    self.add_lua(transform, f"lua.set {transform.get('path')}", chunk, result)
  def _dispatcher(self, transform) -> str:
    if "action" in transform.options:
      action = transform.get("action")
      if "omarchy" in action: _need((self.dest / "bin" / action["omarchy"].split()[0]).is_file(), f"{action['omarchy'].split()[0]} is not an Omarchy command here")
      return tiers.action_lua(action)
    return transform.get("lua") if "lua" in transform.options else lua.literal(transform.get("run"))
  def _bind_info(self, transform):
    keys, (bound, syms, _) = transform.get("keys"), self._hypr_index()
    norm = lua.normalize_keys(keys)
    return keys, norm, lua.key_expr(keys, self.dest / "default/hypr", syms), bound, norm in self.added_keys or (norm in bound and norm not in self.unbound_keys)
  def _bind_emit(self, transform, result, fn, expr, norm):
    self.add_lua(transform, f"{transform.type} {transform.get('keys')}",
                 f"{fn}({expr}, {lua.literal(transform.get('description'))}, {self._dispatcher(transform)})", result)
    self.unbound_keys.discard(norm)
  def t_bind_add(self, transform, result):
    keys, norm, expr, bound, _ = self._bind_info(transform)
    if norm in self.added_keys: result.warnings.append(f"{keys} is already bound by earlier transform {self.added_keys[norm]}; both bindings will fire (use bind.replace)")
    elif norm in bound and norm not in self.unbound_keys: result.warnings.append(f"{keys} is already bound in {bound[norm]}; both bindings will fire (use bind.replace)")
    self._bind_emit(transform, result, "o.bind", expr, norm)
    self.added_keys[norm] = transform.id
  def t_bind_replace(self, transform, result):
    keys, norm, expr, _, is_bound = self._bind_info(transform)
    _need(is_bound, f"{keys} is no longer bound in Omarchy's defaults")
    self._bind_emit(transform, result, "o.rebind", expr, norm)
  def t_bind_remove(self, transform, result):
    keys, norm, expr, _, is_bound = self._bind_info(transform)
    if not is_bound:
      _need(transform.get("optional", False), f"{keys} is no longer bound in Omarchy's defaults")
      result.warnings.append(f"{keys} is not bound in this Omarchy; unbinding it anyway")
    self.add_lua(transform, f"bind.remove {keys}", f"hl.unbind({expr})", result)
    self.unbound_keys.add(norm)
    self.added_keys.pop(norm, None)
  def t_window_rule(self, transform, result):
    self.add_lua(transform, f"window.rule {describe(transform)}", f"o.window({lua.literal(transform.get('match'))}, {lua.literal(transform.get('rules'))})", result)
  def add_lua(self, transform, label, chunk, result):
    bucket, suffix = ("locked", " (locked)") if transform.locked else (("over_theme", " (over the theme)") if transform.over_theme else ("default", ""))
    chunks, owners = self._lua[bucket]
    chunks.append(f"-- [{transform.id}] {' '.join(label.split())}{suffix}\n{chunk}\n")
    owners.append(result)
  def t_command_wrap(self, transform, result):
    name, target = transform.get("command"), self.command(transform.get("command"))
    original = target.read_text(errors="replace")
    _need(PRIVILEGED_MARKER not in original, f"{name} is a privileged entrypoint that verifies its own path; it cannot be wrapped (use command.replace)")
    require(transform.get("before") or transform.get("after"), "command.wrap needs before and/or after")
    moved = self.dest / WRAPPED_DIR / name
    moved.parent.mkdir(parents=True, exist_ok=True)
    require(not moved.exists(), f"{name} is already wrapped by another transform")
    target.rename(moved)
    metadata = "\n".join(line for line in original.splitlines() if line.startswith("# omarchy:"))
    upstream = f'"${{BASH_SOURCE[0]%/*}}/.flavor/{name}"'
    tail = ([f'{upstream} "$@"', "status=$?", "", after if transform.get("after_on_failure", False) else f"if (( status == 0 )); then\n  {after}\nfi", "", "exit $status"]
            if (after := transform.get("after")) else [f'exec {upstream} "$@"'])
    lines = ["#!/bin/bash", "", metadata, "", f"# Wrapped by umami ({self.recipe.name}, transform {transform.id}).", f"# The upstream command is {WRAPPED_DIR}/{name}.", "",
             *([transform.get("before"), ""] if transform.get("before") else []), *tail]
    target.write_text("\n".join(lines) + "\n")
    target.chmod(0o755)
    result.changed += [self.rel(target), self.rel(moved)]
  def t_command_replace(self, transform, result):
    target, source = self.command(transform.get("command")), self.resolve_file(transform.get("source"), transform)
    self.check_upstream_hash(target, transform.get("upstream_sha256"), result)
    shutil.copy2(source, target)
    target.chmod(0o755)
    result.changed.append(self.rel(target))
  def plugin_manifests(self) -> dict:
    return self.selection.manifests(self.dest) if self.selection else scan_manifests(self.dest)
  def _text_contains(self, path: Path, needle: str) -> bool:
    try: return needle in path.read_text(errors="strict")
    except (UnicodeDecodeError, OSError): return False
  def references(self, plugin_id: str, exclude: Path) -> list:
    paths = (p for folder in ("bin", "default", "shell") for p in (self.dest / folder).rglob("*"))
    return [self.rel(p) for p in paths if p.is_file() and not p.is_relative_to(exclude) and p.stat().st_size <= 2_000_000 and self._text_contains(p, plugin_id)]
  def _require_removable(self, manifest: Path, message_fn):
    kinds = set(json.loads(manifest.read_text()).get("kinds") or []) - tiers.REMOVABLE_KINDS
    require(not kinds, message_fn(", ".join(sorted(kinds))))
  def _record_ipc_gaps(self, old_dir: Path, new_dir: Path, result: Result, fmt, limit: int | None = None):
    if gaps := ipc.missing(ipc.surface(old_dir), ipc.surface(new_dir)):
      result.status = "drift"
      result.warnings.append(fmt(len(gaps), ", ".join(gaps[:limit] if limit else gaps) + (" ..." if limit and len(gaps) > limit else "")))
  def _read_manifest(self, source: Path) -> dict:
    manifest = source / "manifest.json"
    require(manifest.is_file(), f"{source} has no manifest.json")
    require(isinstance(data := ui.read_json(manifest), dict), f"{manifest}: invalid json")
    require(isinstance(pid := data.get("id"), str) and tiers.SHELL_ID.fullmatch(pid), f"{manifest}: id {pid!r} is not a plugin id (letters, digits, . _ -)")
    return data
  def t_shell_plugins_remove(self, transform, result):
    manifests, ids = self.plugin_manifests(), transform.get("ids")
    absent = [pid for pid in ids if pid not in manifests]
    _need(len(absent) < len(ids), f"none of these plugins exist upstream: {', '.join(absent)}")
    if absent:
      result.status = "drift"
      result.warnings.append(f"no longer upstream (skipped): {', '.join(absent)}")
    present = [pid for pid in ids if pid not in absent]
    for pid in ([] if self.recipe.code else present):
      self._require_removable(manifests[pid], lambda ks, pid=pid: f"{pid} is a {ks}; removing it runs without part of Omarchy, so it needs code = true in [flavor]")
    (self.dest / REPORT_DIR).mkdir(exist_ok=True)
    with (self.dest / REPORT_DIR / "removed").open("a") as handle: handle.write("".join(pid + "\n" for pid in present))
    for pid in present:
      manifest = manifests[pid]
      manifest.unlink()
      result.changed.append(self.rel(manifest))
      if callers := self.references(pid, manifest.parent):
        result.warnings.append(f"{pid} is still referenced by: {', '.join(callers[:8])}" + (" ..." if len(callers) > 8 else ""))
  def t_shell_plugins_add(self, transform, result):
    source = self.recipe.resolve_source(transform.get("source"), transform)
    pid = self._read_manifest(source)["id"]
    require(pid not in self.plugin_manifests(), f"plugin {pid} already exists upstream (use shell.plugins.replace)")
    result.changed.append(self.rel(shutil.copytree(source, self.dest / FLAVOR_PLUGINS / pid)))
    result.warnings.append(f"{pid} runs as a first-party plugin with Omarchy's trusted host objects")
  def t_shell_plugins_replace(self, transform, result):
    pid, manifests = transform.get("plugin"), self.plugin_manifests()
    _need(pid in manifests, f"plugin {pid} no longer exists upstream")
    source = self.recipe.resolve_source(transform.get("source"), transform)
    require((data := self._read_manifest(source))["id"] == pid, f"replacement manifest id is {data['id']!r}, expected {pid!r}")
    target, old_manifest = self.dest / FLAVOR_PLUGINS / pid, manifests[pid]
    require(not target.exists(), f"plugin {pid} was already replaced by another transform")
    self._record_ipc_gaps(old_manifest.parent, source, result, lambda _, shown: f"replacement does not answer IPC the original did: {shown}")
    old_manifest.unlink()
    shutil.copytree(source, target)
    result.changed += [self.rel(old_manifest), self.rel(target)]
  def t_shell(self, transform, result):
    source = self.recipe.resolve_source(transform.get("source"), transform)
    require((source / "shell.qml").is_file(), f"{transform.get('source')} has no shell.qml")
    self._record_ipc_gaps(self.dest / "shell", source, result, lambda count, shown: f"replacement shell does not answer {count} IPC calls: {shown}", limit=12)
    shutil.rmtree(self.dest / "shell")
    shutil.copytree(source, self.dest / "shell")
    result.changed.append("shell")
  def _write_lua_layer(self, rel_path, note, chunks, owners, hooked, fallback=None):
    (self.dest / rel_path).write_text(f'-- Generated by umami for flavor "{self.recipe.name}". Do not edit.\n{note}\n\n' + "\n".join(chunks))
    changed = [rel_path] + ([hooked] if hooked else [])
    if not hooked and fallback: self._lua["default"][0].append(fallback[0])
    for result in owners:
      if result.status in ("applied", "drift"):
        result.changed += changed
        if not hooked and fallback:
          result.status = "drift"
          result.warnings.append(fallback[1])
  def write_lua(self):
    entry = self.dest / "default/hypr/omarchy.lua"
    require(entry.is_file(), "default/hypr/omarchy.lua not found")
    for key, target, anchor, prefix, note, missing in (
        ("locked", LOCKED_LUA, None, "", "-- Locked by the flavor: runs after your ~/.config/hypr files, so these win.",
         f"{LOCKED_ENTRY} not found: locked settings load before your config and do not hold"),
        ("over_theme", OVER_THEME_LUA, THEME_ANCHOR, "\n",
         "-- Over the theme: runs after the theme's settings and before your\n-- ~/.config/hypr files, so these win over the theme and you win over them.",
         "the theme line was not found in omarchy.lua: these load before the theme and a theme still wins"),
    ):
      chunks, owners = self._lua[key]
      if not chunks: continue
      mod, hooked = f"default.hypr.{Path(target).stem}", None
      if anchor is None and (toggles := self.dest / LOCKED_ENTRY).is_file():
        toggles.write_text(toggles.read_text().rstrip("\n") + f'\n\n-- umami: the flavor\'s locked settings\nrequire("{mod}")\n')
        hooked = LOCKED_ENTRY
      elif anchor and (txt := entry.read_text()).count(anchor) == 1:
        entry.write_text(txt.replace(anchor, f'{anchor}{prefix}require_optional.module("{mod}")'))
        hooked = "default/hypr/omarchy.lua"
      self._write_lua_layer(target, note, chunks, owners, hooked, (f'-- [{key}] hook not found\nrequire("{mod}")\n', missing))
    default_chunks, default_owners = self._lua["default"]
    default_chunks.append(f'-- [user] user layer: the flavor\'s plugins and defaults for this user\nhl.on("hyprland.start", function()\n  hl.exec_cmd("{USER_SYNC}")\nend)\n')
    self._write_lua_layer(FLAVOR_LUA, "-- Runs after Omarchy's defaults and before your ~/.config/hypr overrides.", default_chunks, default_owners, "default/hypr/omarchy.lua")
    text = entry.read_text()
    if (anchor := next((item for item in LUA_HOOK_ANCHORS if text.count(item) == 1), None)) and "require_optional" in text:
      entry.write_text(text.replace(anchor, 'require_optional.module("default.hypr.flavor")\n' + anchor))
    else:
      entry.write_text(text + '\n-- umami\nrequire("default.hypr.flavor")\n')
      if default_owners: default_owners[0].warnings.append("flavor.lua is loaded at the end of omarchy.lua (anchor not found)")
  def check_bar_removals(self):
    if self.recipe.code or not any(t.get("bar", {}).get("remove") for t in (self.recipe.defaults, self.recipe.locked)): return
    manifests = self.plugin_manifests()
    for table, name in ((self.recipe.defaults, "defaults"), (self.recipe.locked, "locked")):
      for wid in (w for w in (table.get("bar") or {}).get("remove", []) if w in manifests):
        self._require_removable(manifests[wid], lambda ks, name=name, wid=wid: (
            f"[{name}.bar] remove names {wid}, a {ks}: turning it off stops part of Omarchy, so it needs code = true in [flavor]"))
  def builtin_patches(self) -> list:
    results = []
    for identity, rel, why, path_type, old, new in self.BUILTIN_PATCHES:
      text = path.read_text(errors="replace") if (path := self.dest / rel).is_file() else ""
      if path_type and "OMARCHY_PATH_TYPE" in text: status = "upstream"
      elif text.count(old) == 1:
        path.write_text(text.replace(old, new.format(tree=self.LIVE_TREE)))
        status = "applied"
      else: status = "stale"
      results.append({"id": identity, "file": rel, "why": why, "status": status})
    return results
  def run(self) -> dict:
    require(self.source.is_dir(), f"source directory not found: {self.source}")
    require(not (self.dest.exists() and any(self.dest.iterdir())), f"destination is not empty: {self.dest}")
    self.dest.mkdir(parents=True, exist_ok=True)
    if self.selection: self.selection.stage(self.source, self.dest)
    else: copy_tree(self.source, self.dest)
    for transform in self.recipe.transforms:
      result = Result(transform.id, transform.type, transform.required, locked=transform.locked, over_theme=transform.over_theme, what=describe(transform),
                      origin=transform.origin)
      try: getattr(self, "t_" + transform.type.replace(".", "_"))(transform, result)
      except Stale as error: result.status, result.detail = "stale", str(error)
      except (RecipeError, OSError, ValueError) as error: result.status, result.detail = "failed", str(error)
      self.results.append(result)
      if any(p.startswith("default/hypr") or p == "default" for p in result.changed): self._hypr = None
    self.check_bar_removals()
    self.write_lua()
    builtin, blocking = self.builtin_patches(), [res for res in self.results if res.required and res.status in ("stale", "failed")]
    status = "failed" if blocking else ("degraded" if any(res.status != "applied" for res in self.results) else "ok")
    report = {
        "compatibility": "stale" if any(p["status"] == "stale" for p in builtin) else "ok",
        "pins": {p["id"]: p["commit"] for p in self.recipe.plugins},
        "groups": list(self.recipe.groups), "plugin_origins": self.recipe.plugin_origins,
        "flavor": self.recipe.name, "code": [f"{tid}: {r}" for tid, r in self.recipe.code_transforms], "recipe": str(self.recipe.path), "source": str(self.source),
        "source_version": (self.source / "version").read_text().strip() if (self.source / "version").is_file() else "", "status": status, "builtin": builtin,
        "composed_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"), "blocking": [r.id for r in blocking],
        "transforms": [r.__dict__ for r in self.results], "locked": self.recipe.locked, "defaults": self.recipe.defaults,
        "plugins": [p["id"] for p in self.recipe.plugins], "packages": [p["name"] for p in self.recipe.packages], "drops": self.recipe.drops,
        "system": self.recipe.system, "suites": [{"id": s["id"], "command": s["command"], "package": s["package"]} for s in self.recipe.suites],
    }
    (self.dest / REPORT_DIR).mkdir(exist_ok=True)
    report_dir = self.dest / REPORT_DIR
    (report_dir / "report.json").write_text(json.dumps(report, indent=2) + "\n")
    bgs = [(self.recipe.resolve_source(bg), report_dir / bg) for t in (self.recipe.defaults, self.recipe.locked) if (bg := t.get("background"))]
    manifests = [(path, report_dir / origin) for origin, path in self.recipe.groups.items()]
    for src, dst in [(self.recipe.path, report_dir / "recipe.toml"), *manifests, *bgs]:
      dst.parent.mkdir(parents=True, exist_ok=True)
      shutil.copyfile(src, dst)
      dst.chmod(0o644)
    return report
