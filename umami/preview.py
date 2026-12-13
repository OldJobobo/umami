import difflib, os, re, shutil, stat, subprocess
from dataclasses import dataclass, field
from pathlib import Path
from . import compose, jsonedit, lua
from .recipe import RecipeError

@dataclass
class Scope:
  reads: set = field(default_factory=set)
  writes: set = field(default_factory=set)
  deletes: set = field(default_factory=set)
  generated: set = field(default_factory=set)
  direct: set = field(default_factory=set)

  @property
  def paths(self): return self.reads | self.writes | self.deletes | self.generated

def diff_paths(path):
  text = path.read_text()
  if re.search(r"^(?:rename |copy |(?:old|new|deleted)(?: file)? mode (?!100)|diff --(?!git))", text, re.M): return None
  headers = set()
  for line in text.splitlines():
    if not line.startswith("diff --git "): continue
    match = re.fullmatch(r"diff --git a/([A-Za-z0-9_./-]+) b/([A-Za-z0-9_./-]+)", line)
    if not match or match[1] != match[2]: return None
    headers.add(match[1])
  if not headers: return None
  proc = subprocess.run(["git", "apply", "--numstat", "-z", "-p1", "--", str(path)], capture_output=True, cwd="/", text=True)
  paths = {item.split("\t", 2)[-1] for item in proc.stdout.split("\0") if item}
  return paths if not proc.returncode and paths == headers else None

def _signature(path):
  try: info = path.stat()
  except FileNotFoundError: return None
  return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size, info.st_mode

class SourceIndex:
  def __init__(self, root):
    self.root = Path(root).resolve()
    self._groups, self._files, self._dirs, self._patches = {}, {}, {}, {}
    self.hypr = self.manifests = None

  def group(self, directory, suffix):
    if directory not in self._groups:
      found = set()
      root = self.root / directory
      if root.is_symlink() or root.parent.is_symlink(): raise ValueError("linked directory")
      for current, dirs, names in os.walk(root, onerror=_walk_error):
        folder = Path(current)
        if any((folder / name).is_symlink() for name in dirs): raise ValueError("linked directory")
        self._dirs[folder] = _signature(folder)
        prefix = os.path.relpath(current, self.root)
        found.update(prefix + "/" + name for name in names if name.endswith(suffix))
      self._groups[directory] = found
    return self._groups[directory]

  def scope(self, recipe):
    scope = Scope()
    scope.reads.add("version")
    needs_hypr = False
    needs_manifests = not recipe.code and any(t.get("bar", {}).get("remove") for t in (recipe.defaults, recipe.locked))
    for item in recipe.transforms:
      kind = item.type
      if kind.startswith("bind.") or kind == "lua.set":
        needs_hypr = True
        if cmd := item.get("action", {}).get("omarchy"): scope.reads.add("bin/" + cmd.split()[0])
      elif kind in ("lua", "window.rule", "plugin.hypr"): continue
      elif kind == "menu.add": scope.writes.add(jsonedit.MENU)
      elif kind == "json.add": scope.writes.add(item.get("file"))
      elif kind == "patch": scope.writes.add(item.get("file"))
      elif kind == "file.add": scope.writes.add(item.get("path"))
      elif kind == "file.remove": scope.deletes.add(item.get("path"))
      elif kind in ("command.wrap", "command.replace"):
        scope.writes.add("bin/" + item.get("command"))
        if kind == "command.wrap": scope.generated.add(compose.WRAPPED_DIR + "/" + item.get("command"))
      elif kind == "diff" and item.get("strip", 1) == 1:
        scope.writes.update(jsonedit.target(edit) for edit in item.get("edits", []))
        for source in item.get("sources") or [item.get("source")]:
          try: path = recipe.resolve_source(source, item)
          except RecipeError: return None
          if path not in self._patches: self._patches[path] = (_signature(path), diff_paths(path))
          stamp, touched = self._patches[path]
          if stamp != _signature(path): raise RecipeError(f"{path} changed during preview. Run the check again.")
          if not touched: return None
          scope.writes.update(touched)
          scope.deletes.update(touched)
      else: return None
    for needed, directory, ext in ((needs_hypr, "default/hypr", ".lua"), (needs_manifests, "shell/plugins", "manifest.json")):
      if not needed: continue
      names = self.group(directory, ext)
      if any(name.startswith(directory + "/") or directory.startswith(name + "/") or name == directory for name in scope.writes | scope.deletes):
        scope.reads.update(names)
      else:
        scope.direct.add(directory)
        for name in names:
          path = self.root / name
          if path not in self._files:
            stamp = _signature(path)
            if not stamp or not stat.S_ISREG(stamp[-1]): return None
            self._files[path] = (stamp, None)
    scope.writes.update(p[1] for p in compose.BUILTIN_PATCHES)
    scope.writes.update(("default/hypr/omarchy.lua", compose.LOCKED_ENTRY))
    scope.generated.update((compose.FLAVOR_LUA, compose.OVER_THEME_LUA, compose.LOCKED_LUA))
    return scope

  def select(self, recipe):
    try:
      if (self.root / compose.REPORT_DIR).exists(): return None
      scope = self.scope(recipe)
      if not scope: return None
      selected, parents = {}, set()
      for name in sorted(scope.paths):
        relative = Path(name)
        if relative.is_absolute() or ".." in relative.parts or not relative.parts or str(relative) != name: return None
        if relative.parts[0] in (compose.REPORT_DIR, ".git"): return None
        path = self.root / name
        for parent in relative_parents(path, self.root):
          if parent in parents: break
          if parent.is_symlink() or (parent.exists() and not parent.is_dir()): return None
          parents.add(parent)
        stamp = _signature(path)
        if stamp is None and path.is_symlink(): return None
        if stamp and not stat.S_ISREG(stamp[-1]): return None
        if path not in self._files:
          content = path.read_bytes() if stamp and stamp[-2] <= 2_000_000 else None
          self._files[path] = (stamp, content)
        if self._files[path][0] != stamp: raise RecipeError(f"{path} changed during preview. Run the check again.")
        if stamp: selected[name] = self._files[path]
      return Selection(self, scope, selected)
    except (ValueError, OSError): return None

  def verify(self):
    for path, stamp in self._dirs.items():
      if _signature(path) != stamp: raise RecipeError(f"{path} changed during preview. Run the check again.")
    for entries in (self._files, self._patches):
      for path, (stamp, _) in entries.items():
        if _signature(path) != stamp: raise RecipeError(f"{path} changed during preview. Run the check again.")

def relative_parents(path, root):
  while path.parent != root:
    path = path.parent
    yield path

@dataclass
class Selection:
  index: SourceIndex
  scope: Scope
  selected: dict

  @property
  def size(self): return sum(stamp[-2] for stamp, _ in self.selected.values())

  def hypr_index(self, dest):
    if "default/hypr" not in self.scope.direct: return lua.scan_hypr(dest / "default/hypr")
    if self.index.hypr is None:
      paths = map(Path, self.index.group("default/hypr", ".lua"))
      self.index.hypr = lua.scan_hypr(self.index.root / "default/hypr", paths)
    return self.index.hypr

  def manifests(self, dest):
    if "shell/plugins" not in self.scope.direct: return compose.scan_manifests(dest)
    if self.index.manifests is None:
      paths = (self.index.root / name for name in self.index.group("shell/plugins", "manifest.json"))
      self.index.manifests = compose.scan_manifests(self.index.root, paths)
    return self.index.manifests

  def stage(self, source, dest):
    if source != self.index.root: raise RecipeError("The selected files belong to a different source.")
    for name, (stamp, content) in self.selected.items():
      target = dest / name
      target.parent.mkdir(parents=True, exist_ok=True)
      if content is None: shutil.copy2(source / name, target)
      else:
        target.write_bytes(content)
        target.chmod(stat.S_IMODE(stamp[-1]))

def _walk_error(error): raise error

def files(root: Path, follow=True) -> set:
  result = set()
  for folder, dirs, names in os.walk(root, followlinks=follow, onerror=_walk_error):
    current = Path(folder)
    if current == root: dirs[:] = [p for p in dirs if p not in (compose.REPORT_DIR, ".git")]
    if not follow: names.extend(name for name in dirs if (current / name).is_symlink())
    prefix = "" if current == root else os.path.relpath(folder, root) + "/"
    result.update(prefix + name for name in names)
  return result

def plan_tree(recipe, index, dest, full=False, against=None, diff=False):
  selection = None if full or against else index.select(recipe)
  report = compose.Composer(recipe, index.root, dest, selection=selection).run()
  if selection and any(name not in selection.scope.paths for item in report["transforms"] for name in item["changed"]):
    shutil.rmtree(dest)
    return plan_tree(recipe, index, dest, full=True, against=against, diff=diff)
  base = against or index.root
  report["files"] = changed_files(base, dest, selection)
  if diff:
    report["diff"] = unified(base, dest, report["files"], label="active" if against else "stock")
  index.verify()
  return report

def _same(a, b):
  if b.is_symlink(): return False
  if a.stat().st_size != b.stat().st_size: return False
  with a.open("rb") as old, b.open("rb") as new:
    while chunk := old.read(256 * 1024):
      if chunk != new.read(len(chunk)): return False
    return not new.read(1)

def _mode(path, follow=True):
  info = path.stat() if follow else path.lstat()
  return f"{info.st_mode:06o}"

def changed_files(source: Path, dest: Path, selection=None) -> dict:
  before = set(selection.selected) if selection else files(source)
  after = files(dest, follow=False)
  changed, modes = [], {}
  for name in sorted(before & after):
    a, b = source / name, dest / name
    old, new = _mode(a), _mode(b, follow=False)
    if old != new: modes[name] = {"before": old, "after": new}
    if old != new or not _same(a, b): changed.append(name)
  result = {"added": sorted(after - before), "removed": sorted(before - after), "changed": changed}
  if modes: result["modes"] = modes
  return result

def _lines(data): return data.decode("utf-8", errors="replace").splitlines(keepends=True)

def unified(source: Path, dest: Path, changes: dict, label="stock") -> str:
  parts = []
  for kind in ("added", "changed", "removed"):
    for name in changes[kind]:
      a, b = source / name, dest / name
      old = b"" if kind == "added" else a.read_bytes()
      new = b"" if kind == "removed" else (os.fsencode(os.readlink(b)) if b.is_symlink() else b.read_bytes())
      if kind == "added": parts.append(f"diff --git {label}/{name} flavor/{name}\nnew file mode {_mode(b, False)}\n")
      elif kind == "removed": parts.append(f"diff --git {label}/{name} flavor/{name}\ndeleted file mode {_mode(a)}\n")
      elif (modes := changes.get("modes", {}).get(name)):
        parts.append(f"diff --git {label}/{name} flavor/{name}\nold mode {modes['before']}\nnew mode {modes['after']}\n")
      if old == new: continue
      if b"\0" in old or b"\0" in new:
        parts.append(f"Binary files {label}/{name} and flavor/{name} differ\n")
        continue
      left, right = ("/dev/null" if kind == "added" else f"{label}/{name}"), ("/dev/null" if kind == "removed" else f"flavor/{name}")
      for line in difflib.unified_diff(_lines(old), _lines(new), left, right):
        parts.append(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")
  return "".join(parts)
