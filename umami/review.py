import contextlib, json, shutil, subprocess, tempfile
from dataclasses import dataclass, replace
from pathlib import Path
from . import system, ui
from .compose import sha256
from .preview import SourceIndex, diff_paths, plan_tree
from .recipe import UmamiError, load, require

def recipes(dirs):
  found = {}
  for folder in dirs:
    if folder.is_dir():
      for entry in sorted(folder.iterdir()):
        if (entry / "recipe.toml").is_file(): found.setdefault(entry.name, entry / "recipe.toml")
  return found

def inventory(source):
  if source != system.STOCK.resolve(): return None
  try: query = ui.run(["pacman", "-Q"])
  except OSError: return None
  if query.returncode: return None
  return dict(line.split(maxsplit=1) for line in query.stdout.splitlines() if " " in line)

def package_plan(report, installed):
  adds, drops = report["packages"], report["drops"]
  if installed is None: return {"checked": False}
  return {"checked": True, "present": [p for p in adds if p in installed], "missing": [p for p in adds if p not in installed],
          "removable_candidates": [p for p in drops if p in installed], "absent": [p for p in drops if p not in installed]}

def active_changes(report, active):
  changes = {"flavor": active["flavor"]}
  for key in ("defaults", "locked", "system", "pins"):
    before, after = active.get(key, {}), report.get(key, {})
    if key == "pins" and key not in active: continue
    changed = {name: {"before": before.get(name), "after": after.get(name)} for name in sorted(set(before) | set(after))
               if before.get(name) != after.get(name)}
    if changed: changes[key] = changed
  for key in ("transforms", "plugins", "packages", "drops", "suites"):
    def ids(row): return {v["id"] if isinstance(v, dict) else v for v in row.get(key, [])}
    before, after = ids(active), ids(report)
    if before != after: changes[key] = {"added": sorted(after - before), "removed": sorted(before - after)}
  return changes

@dataclass(frozen=True)
class Issue:
  id: str
  state: str
  required: bool = False
  kind: str = "transform"

  def record(self):
    if self.kind == "builtin": return {"id": self.id, "state": self.state, "kind": self.kind}
    return {"id": self.id, "state": self.state, "required": self.required}

def issues(report):
  return [Issue(t["id"], t["status"], t["required"]) for t in ui.problems(report)] + [
      Issue(patch["id"], "stale", kind="builtin") for patch in ui.stale_builtins(report)]

def assess(report, installed=None):
  report["schema"] = 1
  if installed is not None:
    for name in ("omarchy-dev", "omarchy"):
      if name in installed:
        report["package"] = f"{name} {installed[name]}"
        break
  packages = report["package_plan"] = package_plan(report, installed)
  pending = []
  if not packages["checked"] and (report["packages"] or report["drops"]): pending.append("installed_packages")
  if packages.get("missing", report["packages"]): pending.append("package_install")
  if packages.get("removable_candidates", report["drops"]): pending.extend(["removal_dependencies", "removal_consent"])
  if report["system"]: pending.append("machine")
  if report["plugins"] or report["suites"]: pending.append("user_consent")
  if report["defaults"] or report["locked"]: pending.append("user_settings")
  if runtime := [item["id"] for item in report["transforms"] if item.get("verify")]: pending.append("hyprland")
  report["unverified"], report["runtime"] = pending, runtime
  report["issues"] = [item.record() for item in issues(report)]
  report["matches"] = {t["id"]: t["matched"] for t in report["transforms"] if t.get("matched")}
  return report

def summary(report):
  if "error" in report: return report
  changes, packages, files = report["transforms"], report["package_plan"], report.get("files")
  result = {"schema": 1, "scope": "composition", "flavor": report["flavor"], "base": ui.base(report), "status": report["status"],
            "counts": {state: sum(t["status"] == state for t in changes) for state in ("applied", "drift", "stale", "failed")},
            "code": len(report["code"]), "issues": report["issues"], "unverified": report["unverified"],
            "declared": {key: len(report[key]) for key in ("packages", "drops", "plugins", "suites", "system")}}
  result["declared"]["locks"] = len(system.locked_items(report))
  if files is not None: result["files"] = sum(len(files[key]) for key in ("added", "changed", "removed"))
  if packages["checked"] and (report["packages"] or report["drops"]):
    result["missing"] = len(packages["missing"])
    result["drop_candidates"] = len(packages["removable_candidates"])
  for key in ("key", "matches", "runtime", "against", "new", "resolved", "match_changes", "explanations"):
    if key in report and (report[key] or key in ("new", "resolved")): result[key] = report[key]
  return result

def exit_code(report, strict):
  if report["status"] == "error": return 1
  return 2 if report["status"] == "failed" or (strict and report.get("new", report["issues"])) else 0

def baseline(path):
  try: data = json.loads(Path(path).read_text())
  except (OSError, ValueError) as error: raise UmamiError(f"Cannot read baseline {path}. {error}") from error
  require(isinstance(data, dict) and data.get("schema") == 1 and data.get("command") == "check" and
          isinstance(data.get("results"), list) and data["results"], "Expected a baseline from umami check --json.")
  by_name = {}
  for row in data["results"]:
    require(isinstance(row, dict) and isinstance(row.get("key"), str) and row["key"] not in by_name and
            row.get("status") in ("ok", "degraded", "failed") and isinstance(row.get("issues"), list) and
            all(isinstance(i, dict) and isinstance(i.get("id"), str) and isinstance(i.get("state"), str) for i in row["issues"])
            and isinstance(row.get("matches", {}), dict), "Invalid or incomplete baseline. Review each flavor and save a clean check.")
    by_name[row["key"]] = row
  return by_name

def compare(report, before):
  if before.get("flavor") != report["flavor"]: before = {}
  old, new = before.get("issues", []), report["issues"]
  report["new"] = [i for i in new if i not in old]
  report["resolved"] = [i for i in old if i not in new]
  report["match_changes"] = {tid: {"before": match, "after": report["matches"][tid]} for tid, match in before.get("matches", {}).items()
                             if tid in report["matches"] and report["matches"][tid] != match}

def check(paths, source, *, previous=None, full=False):
  index, results = SourceIndex(source), []
  installed = inventory(index.root)
  for key, path in paths.items():
    try:
      with tempfile.TemporaryDirectory(prefix="umami-check-") as folder:
        report = plan_tree(load(path), index, Path(folder) / "tree", full=full)
      assess(report, installed)
      if previous is not None: compare(report, previous.get(key, {}))
    except (OSError, UmamiError, ValueError, subprocess.SubprocessError) as error:
      report = {"schema": 1, "status": "error", "flavor": key, "error": str(error)}
    results.append({"key": key, **report})
  index.verify()
  return results

def sources(recipe, item):
  for name in item.get("sources") or [item.get("source")]:
    path = recipe.resolve_source(name, item)
    if path.is_file(): yield name, path

def reverse_check(patch, root):
  paths = diff_paths(patch)
  if not paths: return False
  with tempfile.TemporaryDirectory(prefix="umami-evidence-") as tmp:
    for name in paths:
      relative = Path(name)
      if relative.is_absolute() or ".." in relative.parts or ".git" in relative.parts: return False
      if (root / relative).is_file():
        target = Path(tmp) / relative
        target.parent.mkdir(exist_ok=True, parents=True)
        shutil.copy2(root / relative, target)
    return not ui.run(["git", "apply", "--reverse", "--check", "--", str(patch)], cwd=tmp).returncode

def evidence(recipe, item, root):
  if check := item.get("satisfied_if"):
    path = root / check["file"]
    if path.is_file() and check["contains"] in path.read_text(errors="replace"):
      return {"kind": "literal", **check}
  if item.type == "diff" and not item.get("edits") and item.get("strip", 1) == 1:
    for name, patch in sources(recipe, item):
      if reverse_check(patch, root): return {"kind": "reverse_patch", "source": name}
  if item.type == "patch" and (text := item.get("replace_with")) and text.strip():
    edited = Path(item.get("file"))
    path = root / edited
    if edited.is_absolute() or ".." in edited.parts or not path.is_file(): return None
    content = path.read_text(errors="replace")
    if content.count(text) == 1 and item.get("anchor") not in content: return {"kind": "exact_replacement", "file": item.get("file")}
  return None

def alternatives(recipe, item, report, index, others):
  seen = {sha256(path) for _, path in sources(recipe, item)}
  states = {entry["id"]: entry["status"] for entry in report["transforms"]}
  for other in others:
    sibling = next((t for t in other.transforms if t.id == item.id and t.type == "diff" and t.get("strip", 1) == item.get("strip", 1)), None)
    if not sibling: continue
    for name, path in sources(other, sibling):
      digest = sha256(path)
      if digest in seen: continue
      seen.add(digest)
      origin = "candidate/recipe.toml"
      options = {k: v for k, v in item.options.items() if k not in ("source", "sources")}
      replacement = replace(item, options={**options, "source": name}, origin=origin)
      manifests = {**recipe.groups, origin: other.groups.get(sibling.origin, other.path)}
      trial = replace(recipe, transforms=[replacement if t is item else t for t in recipe.transforms], groups=manifests)
      with tempfile.TemporaryDirectory(prefix="umami-explain-") as tmp:
        result = plan_tree(trial, index, Path(tmp) / "tree")
      if all(t["status"] == ("applied" if t["id"] == item.id else states[t["id"]]) for t in result["transforms"]):
        return {"flavor": other.name, "source": str(path), "sha256": digest}
  return None

def explain(recipe, report, index, dirs, tid=None):
  changes = {item.id: item for item in recipe.transforms}
  require(not tid or tid in changes, f"No change {tid!r} in {recipe.name}. Run umami explain without the ID to list changes.")
  others, details = None, []
  for row in report["transforms"]:
    if tid and row["id"] != tid: continue
    item = changes[row["id"]]
    detail = {k: row[k] for k in ("id", "status", "origin", "type", "what") if row.get(k)}
    for key in ("matched", "verify", "detail", "warnings", "changed"):
      if row[key]: detail[key] = row[key]
    detail["file"] = str(recipe.groups.get(item.origin, recipe.path))
    if row["status"] == "stale":
      try:
        if proof := evidence(recipe, item, index.root): detail["evidence"] = proof
        elif item.type == "diff" and not item.get("edits"):
          if others is None:
            others = []
            for path in recipes(dirs).values():
              if path.resolve() != recipe.path:
                with contextlib.suppress(UmamiError, OSError): others.append(load(path))
          if candidate := alternatives(recipe, item, report, index, others): detail["candidate"] = candidate
      except (OSError, UmamiError, ValueError, subprocess.SubprocessError) as error: detail["unchecked"] = str(error)
    details.append(detail)
  report["explanations"] = details
  index.verify()
