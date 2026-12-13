import contextlib, datetime, fcntl, json, os, re, shutil, stat, subprocess, sys, tempfile
from pathlib import Path
from .recipe import UmamiError

SAYS = {"applied": "applied", "drift": "applied, but check it",
        "stale": "skipped, Omarchy changed what it edits", "failed": "failed, the recipe has a mistake"}
_ANSI = {"bold": "1", "dim": "2", "green": "32", "yellow": "33", "red": "1;31", "cyan": "36"}
_BADGE = {"applied": ("ok", "green", ""), "drift": ("warn", "yellow", "check notes"),
          "stale": ("skip", "yellow", "Omarchy changed target"), "failed": ("fail", "red", "recipe mistake")}
_VERBS = {"ok": "green", "installed": "green", "updated": "green", "set": "green", "locked": "green", "restored": "green",
          "added": "green", "hid": "green", "opens": "green", "removed": "yellow", "skipped": "yellow", "waiting": "yellow",
          "kept": "dim", "leftover": "yellow", "would": "cyan", "FAILED": "red", "note": "dim", "opened": "green", "closed": "yellow",
          "enabled": "green", "disabled": "yellow", "sleep": "green", "boot": "green", "timezone": "green", "wake": "green"}
PATCH_FAILED = re.compile(r"^(?P<diff>.+?): patch failed: (?P<file>.+?):(?P<line>\d+)$")
SETTING_KEYS = ("font", "background", "terminal", "browser", "editor", "text_size", "power_profile", "idle")
def color_enabled(stream=None) -> bool:
  stream = sys.stdout if stream is None else stream
  if os.environ.get("NO_COLOR") or os.environ.get("TERM") == "dumb": return False
  return bool(getattr(stream, "isatty", lambda: False)())
def style(text: str, role: str, stream=None) -> str:
  return f"\033[{_ANSI[role]}m{text}\033[0m" if role and color_enabled(stream) else text
def tint_action(line: str) -> str:
  if not color_enabled() or not line.startswith("  "): return line
  head, sep, rest = line[2:].partition(" ")
  return f"  {style(head, _VERBS[head])}{sep}{rest}" if head in _VERBS else line
def open_regular(path: Path, text: bool = True):
  fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
  try:
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode): raise OSError("not a regular file")
    handle = os.fdopen(fd, "r" if text else "rb", encoding="utf-8" if text else None)
    fd = -1
    return handle, st
  finally:
    if fd >= 0: os.close(fd)
def say(message: str = ""): print(message, flush=True)
def run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
  return subprocess.run(cmd, capture_output=True, text=True, **kwargs)
@contextlib.contextmanager
def file_lock(path: Path, held: list[int], busy_msg: str, wait: bool = True):
  with contextlib.ExitStack() as stack:
    if not held[0]:
      path.parent.mkdir(parents=True, exist_ok=True)
      handle = stack.enter_context(open(path, "w"))
      try: fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
      except BlockingIOError:
        if not wait: raise
        print(busy_msg, file=sys.stderr, flush=True)
        fcntl.flock(handle, fcntl.LOCK_EX)
    held[0] += 1
    try: yield
    finally: held[0] -= 1
def confirm(prompt: str) -> bool:
  if shutil.which("gum") and os.isatty(0):
    return subprocess.run(["gum", "confirm", "--default=false", prompt]).returncode == 0
  try: return input(f"{prompt} [y/N] ").strip().lower() in ("y", "yes")
  except EOFError: return False
def write_atomic(path: Path, text: str, mode: int = 0o644, check=None):
  path.parent.mkdir(parents=True, exist_ok=True)
  with tempfile.NamedTemporaryFile("w", dir=path.parent, prefix=".umami-", delete=False) as tmp:
    try:
      tmp.write(text)
      tmp.flush()
      os.fsync(tmp.fileno())
    except BaseException:
      Path(tmp.name).unlink(missing_ok=True)
      raise
  try:
    if check: check(tmp.name)
    os.chmod(tmp.name, mode)
    os.replace(tmp.name, path)
    directory = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY)
    try: os.fsync(directory)
    finally: os.close(directory)
  finally: Path(tmp.name).unlink(missing_ok=True)
def read_json(path: Path, default=None):
  try: data = json.loads(path.read_text())
  except (OSError, ValueError): return default
  return data if default is None or isinstance(data, type(default)) else default
def read_ledger(path: Path, default):
  try: data = json.loads(path.read_text())
  except FileNotFoundError: return default
  except (OSError, ValueError) as error: raise UmamiError(f"Cannot read {path}. Restore the file before retrying. {error}") from error
  if not isinstance(data, type(default)): raise UmamiError(f"Unexpected data in {path}. Restore the file before retrying.")
  return data
def write_json(path: Path, data, unlink_empty: bool = False, private: bool = False):
  if unlink_empty and not data: path.unlink(missing_ok=True)
  else: write_atomic(path, json.dumps(data, indent=2, sort_keys=isinstance(data, dict)) + "\n", mode=0o600 if private else 0o644)
def error(message: str):
  prefix = ("\n" if color_enabled(sys.stderr) else "") + style("Error:", "red", sys.stderr)
  print(f"{prefix} {message}", file=sys.stderr)
def plural(count: int, word: str) -> str: return f"{count} {word if count == 1 else word + 's'}"
def stale_builtins(report): return [p for p in report.get("builtin", []) if p["status"] == "stale"]
def problems(report: dict) -> list: return [item for item in report["transforms"] if item["status"] != "applied"]
def hidden_notes(transforms: list) -> int: return sum(len(item.get("warnings") or []) for item in transforms if item["status"] == "applied")
def base(report: dict) -> str: return report.get("package") or f"Omarchy {report.get('source_version') or '?'}"
def tier(report: dict) -> str:
  return f"runs code: {plural(len(c), 'transform')}, trusted like a package" if (c := report.get("code")) else "declarative"
def plainer(reason: str) -> str:
  return f"{m['diff']} doesn't fit {m['file']} near line {m['line']}" if (m := PATCH_FAILED.match(reason)) else reason
def flags(item: dict) -> list:
  return [label for label, on in (("required", item.get("required")), ("locked", item.get("locked")), ("over the theme", item.get("over_theme"))) if on]
def applied_count(report: dict) -> str:
  t, a = len(report["transforms"]), sum(1 for item in report["transforms"] if item["status"] in ("applied", "drift"))
  return f"{a} of {plural(t, 'change')}" if a != t else ("the 1 change" if t == 1 else f"all {t} changes")
def verdict(report: dict, done: bool = False) -> str:
  if report.get("error"): return f"Not applied: composing it stopped on an error: {report['error']}"
  if report["status"] == "failed": return f"Not applied: {', '.join(report.get('blocking') or []) or 'a required change'} could not apply, and the flavor needs it."
  if stale_builtins(report) and not problems(report): return "Recipe applies. Review the compatibility warnings."
  if not report["transforms"]:
    has_other = any(report.get(k) for k in ("defaults", "locked", "plugins", "packages", "drops", "suites", "system"))
    return "Ready (no base-tree transforms)." if has_other else "Nothing to change."
  if not (off := problems(report)): return "All recipe changes applied." if done else "Everything applies."
  skipped = sum(1 for item in off if item["status"] in ("stale", "failed"))
  parts = ([plural(skipped, "change") + " skipped"] if skipped else []) + ([plural(len(off) - skipped, "change") + " to check"] if len(off) > skipped else [])
  if stale_builtins(report): parts.append("compatibility warnings")
  return f"Works, with {' and '.join(parts)}."
def verdict_line(report: dict, done: bool = False) -> str:
  role = "red" if report.get("error") or report["status"] == "failed" else ("yellow" if problems(report) or stale_builtins(report) else "green")
  return f"{style('Result:', 'bold')} {style(verdict(report, done=done), role)}"
def header_lines(report: dict, rows: list[tuple[str, str]]) -> list[str]:
  all_rows = [("Flavor", f"{style(report['flavor'], 'bold')}  {style(f'({tier(report)})', 'dim')}"), *rows]
  w = max(len(k) for k, _ in all_rows) + 1
  return [f"{style(f'{k}:'.ljust(w), 'dim')} {v}" for k, v in all_rows]
def kv_lines(title: str, rows: list[tuple[str, str]]) -> list[str]:
  rows = [(k, v) for k, v in rows if v]
  if not rows: return []
  w = max(len(k) for k, _ in rows)
  return ["", style(f"{title}:", "bold"), *(f"  {style(f'{k:<{w}}', 'dim')}  {v}" for k, v in rows)]
def detail_lines(item: dict, verbose: bool = False) -> list:
  detail = (item.get("detail") or "").removeprefix("no longer applies: ")
  lines = [plainer(part.strip()) for part in detail.split("; ") if part.strip()]
  return lines + ([f"note: {w}" for w in item.get("warnings") or []] if verbose or item["status"] != "applied" else [])
def transform_lines(transforms: list, verbose: bool = False) -> list:
  width = min(max((len(item["id"]) for item in transforms), default=0), 34)
  lines = []
  for item in transforms:
    tag, role, why = _BADGE.get(item["status"], (item["status"][:4], "dim", ""))
    facts = [item.get("what") or item["type"], *(style(f"[{f}]", "dim") for f in flags(item)), *([style(item["type"], "dim")] if verbose else [])]
    if why: facts.append(style(f"[{why}]", role))
    lines += [f"  {style(f'{tag:<4}', role)}  {item['id']:<{width}}  {' '.join(facts)}",
              *(f"        {style(line, 'dim')}" for line in detail_lines(item, verbose))]
  return lines
def when(iso: str) -> str:
  try: return datetime.datetime.fromisoformat(iso).astimezone().strftime("%b %-d, %H:%M")
  except (TypeError, ValueError): return iso or "?"
def bar_summary(bar: dict) -> str:
  specs = (("remove", lambda count: f"{plural(count, 'widget')} off"), ("add", lambda count: f"{count} added"),
           ("move", lambda count: f"{count} moved"), ("set", lambda count: plural(count, "setting")))
  return ", ".join(fmt(len(bar[key])) for key, fmt in specs if bar.get(key))
def suite_text(suite) -> str:
  if isinstance(suite, str): return suite
  src = suite["package"] if suite["command"] == suite["package"] else f"{suite['command']} from {suite['package']}"
  return f"{suite['id']} ({src}'s installer; prompted)"
def _setting_rows(table: dict) -> list[tuple[str, str]]:
  fmt_idle = lambda d: ", ".join(f"{name} {'off' if secs == 0 else f'{secs}s'}" for name, secs in sorted(d.items()))
  return [(key.replace("_", " "), fmt_idle(table[key]) if key == "idle" else str(table[key])) for key in SETTING_KEYS if key in table]
def setting_parts(table: dict) -> list:
  return [f"{k} {v}" for k, v in _setting_rows(table)]
def _apps_rows(apps: dict) -> list[tuple[str, str]]:
  counts = [f"{len(apps[key])} {label}" for key, label in (("hide", "hidden"), ("webapps", "web apps added"), ("tuis", "TUIs added")) if apps.get(key)]
  opens = ", ".join(f"{mime} -> {app.removesuffix('.desktop')}" for mime, app in (apps.get("open") or {}).items())
  return [("launchers", ", ".join(counts)), ("opens", opens)]
def _system_rows(system: dict) -> list[tuple[str, str]]:
  short = lambda units: ", ".join(unit.removesuffix(".service") for unit in units)
  svc = system.get("services") or {}
  svc_parts = [p for p in (svc.get("enable") and "on: " + short(svc["enable"]), svc.get("disable") and "off: " + short(svc["disable"])) if p]
  return [
      ("boot", "console (sudo systemctl start sddm for desktop)" if system.get("boot") == "console" else ""),
      ("sleep", "off" if system.get("sleep") is False else ""),
      ("services", " · ".join(svc_parts)),
      ("groups", ", ".join(system.get("groups") or [])),
      ("timezone", system.get("timezone") or ""),
      ("channel", f"expects {system['channel']}" if system.get("channel") else ""),
      ("firewall", ", ".join((system.get("firewall") or {}).get("allow") or [])),
      ("wake", "Wake-on-LAN" if system.get("wake_on_lan") else ""),
  ]
def _package_rows(report):
  plan = report.get("package_plan", {})
  adds, drops = report.get("packages", []), report.get("drops", [])
  rows = [("suites", ", ".join(suite_text(s) for s in report.get("suites", [])))]
  if plan.get("checked"):
    for key, label in (("missing", "missing"), ("present", "installed"), ("removable_candidates", "requested removals"), ("absent", "already absent")):
      if names := plan[key]: rows.append((f"{label} ({len(names)})", ", ".join(names)))
    if plan["removable_candidates"]: rows.append(("pending", "dependency check and removal confirmation"))
  else:
    rows.extend([("requested installs", ", ".join(adds)), ("requested removals", ", ".join(drops))])
    if plan and (adds or drops): rows.append(("pending", "installed packages and dependencies have not been checked"))
  return rows
def extras(report: dict, locked: list) -> list:
  defaults = report.get("defaults") or {}
  over = [i["id"] for i in report["transforms"] if i.get("over_theme")]
  return [
      *kv_lines("User defaults (first login; editable)", [
          ("theme", defaults.get("theme") or ""), ("bar", bar_summary(defaults.get("bar") or {})),
          *_setting_rows(defaults), *_apps_rows(defaults.get("apps") or {}),
          ("plugins", ", ".join(report["plugins"]) + " (prompted)" if report.get("plugins") else ""),
      ]),
      *kv_lines("Packages & suites", _package_rows(report)),
      *kv_lines("System (undone by umami remove)", _system_rows(report.get("system") or {})),
      *kv_lines("Overrides & locks", [
          ("over theme", ", ".join(over) + " (user can override)" if over else ""),
          ("locked", ", ".join(locked) + " (user cannot override)" if locked else ""),
      ]),
  ]
def builtin_lines(report: dict) -> list:
  by_file = {}
  for patch in report.get("builtin") or []:
    if patch["status"] == "stale": by_file.setdefault(patch["file"], []).append(patch["why"])
  return [f"{style('Warning:', 'yellow')} umami's own edit to {path} no longer fits, so this may not hold: {'; '.join(whys)}" for path, whys in by_file.items()]
def next_steps(report: dict, flavor: str) -> list:
  off = problems(report)
  if any(item["status"] in ("stale", "failed") for item in off):
    return ["To fix it, update or remove it in the recipe and check with: umami plan <recipe>", f"Then apply it with: sudo umami flavor {flavor}"]
  if stale_builtins(report): return ["Check Umami compatibility with this Omarchy version before switching."]
  return ["These still applied; review the notes above."] if off else []
def next_step_lines(steps: list, install_dir: str = "") -> list:
  if steps: return [style("Next:", "bold"), *(f"  {step}" for step in steps)]
  return [f"{style('Install:', 'bold')} {style(f'sudo umami flavor {install_dir}', 'cyan')}"] if install_dir else []
def one_line(report: dict) -> str:
  head, sentence = f"umami: flavor {report['flavor']}: ", verdict(report)
  lines = [head + (sentence[0].lower() + sentence[1:] if report["status"] == "failed" else applied_count(report) + " applied")]
  if off := problems(report):
    lines += [*(f"umami:   {item['id']}: {SAYS[item['status']]}" for item in off), "umami:   details and how to fix: umami status"]
  if stale_builtins(report): lines.append("umami: compatibility edits no longer fit. See umami status.")
  return "\n".join(lines)
