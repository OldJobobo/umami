import datetime, hashlib, os, shutil, stat, uuid
from pathlib import Path
from . import ui
from .recipe import UmamiError

def now() -> str: return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")

def fingerprint(root: Path, follow=False) -> str:
  digest = hashlib.sha256()
  def add(value): digest.update(os.fsencode(str(value)) + b"\0")
  def visit(path: Path, seen: set):
    info = path.stat() if follow else path.lstat()
    add(path.relative_to(root))
    add(info.st_mode)
    if stat.S_ISLNK(info.st_mode): add(os.readlink(path))
    elif stat.S_ISREG(info.st_mode):
      with path.open("rb") as handle: digest.update(hashlib.file_digest(handle, "sha256").digest())
    elif stat.S_ISDIR(info.st_mode):
      key = (info.st_dev, info.st_ino)
      if key in seen: raise UmamiError(f"Directory loop at {path}")
      for child in sorted(path.iterdir()):
        if child.name != ".git": visit(child, seen | {key})
    else: raise UmamiError(f"Unsupported file in {root}: {path}")
  visit(root, set())
  return digest.hexdigest()

class Operation:
  def __init__(self, state: Path, data: dict):
    self.state, self.data = state, data

  @classmethod
  def start(cls, state, action, name, build, **fields):
    if (state / "recovery.json").exists(): raise UmamiError("An interrupted publication needs attention. Run sudo umami repair --dry-run.")
    op = cls(state, {"schema": 1, "id": uuid.uuid4().hex, "action": action, "flavor": name, "build": build,
                     "started": now(), "steps": {}, **fields})
    op.begin("prepare")
    return op

  @classmethod
  def read(cls, state):
    data = ui.read_ledger(state / "operation.json", {})
    if data and (data.get("schema") != 1 or not data.get("id") or not isinstance(data.get("steps"), dict)):
      raise UmamiError("Unknown operation record. Keep it for recovery and check the Umami version.")
    return cls(state, data)

  @property
  def id(self): return self.data["id"]

  def save(self, **fields):
    self.data.update(fields, updated=now())
    ui.write_json(self.state / "operation.json", self.data)
    if (self.data["action"] == "flavor" and self.data.get("published")) or self.data["action"] == "remove":
      ui.write_json(self.state / "activation.json", self.data)

  def begin(self, phase, **fields):
    self.data.pop("error", None)
    self.data["steps"][phase] = "running"
    self.save(phase=phase, status="running", **fields)

  def done(self, **fields):
    self.data["steps"][self.data["phase"]] = "ok"
    self.save(**fields)

  def finish(self, **fields):
    self.done(status="ok", **fields)

  def fail(self, error, **fields):
    self.data["steps"][self.data["phase"]] = "failed"
    self.save(status="failed", error=str(error)[:800] or type(error).__name__, **fields)

def _identity(path):
  if path.is_symlink(): raise UmamiError(f"Refusing a symlink at {path}")
  if not path.exists(): return None
  if not path.is_dir(): raise UmamiError(f"Expected a directory at {path}")
  return [path.stat().st_ino, fingerprint(path)]

def _file(path):
  if path.is_symlink(): raise UmamiError(f"Refusing a symlink at {path}")
  if not path.exists(): return None
  return [path.read_text(), stat.S_IMODE(path.stat().st_mode)]

def sibling(target, suffix): return target.with_name(target.name + "." + suffix)

class Publication:
  def __init__(self, state, folders, files):
    self.path = state / "recovery.json"
    self.folders, self.files = folders, files

  def prepare(self, operation, expected, **fields):
    if self.path.exists(): raise UmamiError("A previous publication still needs repair.")
    dirs = {}
    for key, target in self.folders.items():
      old = sibling(target, "old")
      if old.exists() or old.is_symlink(): raise UmamiError(f"An earlier backup exists at {old}. Check it before switching.")
      dirs[key] = [_identity(target), _identity(sibling(target, "new"))]
      if dirs[key][1] is None: raise UmamiError(f"Missing staged {key}")
    files = {k: [_file(path), expected[k]] for k, path in self.files.items()}
    ui.write_json(self.path, {"id": operation.id, "folders": dirs, "files": files, **fields}, private=True)
    return dirs["tree"][1][1]

  def inspect(self, operation, *, finishing=False):
    data = ui.read_ledger(self.path, {})
    if not data or data.get("id") != operation.id or set(data["folders"]) != set(self.folders) or set(data["files"]) != set(self.files):
      raise UmamiError("The activation and its recovery record do not match. Review the saved state before retrying.")
    for key, path in self.files.items():
      allowed = data["files"][key][1:] if finishing else data["files"][key]
      if _file(path) not in allowed: raise UmamiError(f"{path} changed independently. Left it alone.")
    for key, target in self.folders.items():
      before, after = data["folders"][key]
      found = [_identity(p) for p in (target, sibling(target, "new"), sibling(target, "old"))]
      if found[0] not in (before, after, None) or any(v not in (before, after, None) for v in found[1:]):
        raise UmamiError(f"{target} or its backup changed independently. Left it alone.")
      if finishing:
        if found[0] != after: raise UmamiError(f"Cannot verify the published {key}. Keep the staged files for recovery.")
      elif before and before not in found: raise UmamiError(f"Cannot find the previous {key} for {target}. Keep the staged files for recovery.")
    return data

  def rollback(self, operation):
    data = self.inspect(operation)
    for key, target in reversed(list(self.folders.items())):
      before, after = data["folders"][key]
      new, old = sibling(target, "new"), sibling(target, "old")
      if _identity(target) == after:
        if _identity(new) == before and before: new.rename(old)
        target.rename(new)
      if before and not target.exists(): old.rename(target)
    for key, path in self.files.items():
      before = data["files"][key][0]
      if before == _file(path): continue
      if before is None: path.unlink(missing_ok=True)
      else: ui.write_atomic(path, before[0], before[1])
    for key, target in self.folders.items():
      if _identity(target) != data["folders"][key][0]: raise UmamiError(f"Could not restore {target}. Keep the recovery files.")
    return data

  def discard(self):
    for target in self.folders.values():
      for suffix in ("old", "new"):
        backup = sibling(target, suffix)
        if backup.is_dir(): shutil.rmtree(backup)
    self.path.unlink(missing_ok=True)
