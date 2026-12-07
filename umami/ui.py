import contextlib, datetime, fcntl, json, os, re, shutil, stat, subprocess, sys, tempfile
from pathlib import Path

SAYS = {"applied": "applied", "drift": "applied, but check it",
        "stale": "skipped, Omarchy changed what it edits", "failed": "failed, the recipe has a mistake"}
PATCH_FAILED = re.compile(r"^(?P<diff>.+?): patch failed: (?P<file>.+?):(?P<line>\d+)$")
SETTING_KEYS = ("font", "background", "terminal", "browser", "editor", "text_size", "power_profile", "idle")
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
def file_lock(path: Path, held: list[int], busy_msg: str):
  with contextlib.ExitStack() as stack:
    if not held[0]:
      path.parent.mkdir(parents=True, exist_ok=True)
      handle = stack.enter_context(open(path, "w"))
      try: fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
      except BlockingIOError:
        say(busy_msg)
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
    tmp.write(text)
    tmp_name = tmp.name
  try:
    if check: check(tmp_name)
    os.chmod(tmp_name, mode)
    os.replace(tmp_name, path)
  except BaseException:
    Path(tmp_name).unlink(missing_ok=True)
    raise
def read_json(path: Path, default=None):
  try: data = json.loads(path.read_text())
  except (OSError, ValueError): return default
  return data if default is None or isinstance(data, type(default)) else default
def write_json(path: Path, data, unlink_empty: bool = False):
  if unlink_empty and not data: path.unlink(missing_ok=True)
  else: write_atomic(path, json.dumps(data, indent=2, sort_keys=isinstance(data, dict)) + "\n")
def error(message: str):
  print(("\n\033[1;31mError:\033[0m" if sys.stderr.isatty() else "Error:") + f" {message}", file=sys.stderr)
def plural(count: int, word: str) -> str: return f"{count} {word if count == 1 else word + 's'}"
def problems(report: dict) -> list: return [item for item in report["transforms"] if item["status"] != "applied"]
def hidden_notes(transforms: list) -> int: return sum(len(item.get("warnings") or []) for item in transforms if item["status"] == "applied")
def base(report: dict) -> str: return report.get("package") or f"Omarchy {report.get('source_version') or '?'}"
def tier(report: dict) -> str:
  return f"runs code ({plural(len(c), 'transform')}), trusted like a package" if (c := report.get("code")) else "declarative: nothing in it runs as written"
def plainer(reason: str) -> str:
  return f"{m['diff']} doesn't fit {m['file']} near line {m['line']}" if (m := PATCH_FAILED.match(reason)) else reason
def flags(item: dict) -> list:
  return [label for label, on in (("required", item.get("required")), ("locked", item.get("locked")), ("over the theme", item.get("over_theme"))) if on]
def applied_count(report: dict) -> str:
  t, a = len(report["transforms"]), sum(1 for item in report["transforms"] if item["status"] == "applied")
  return f"{a} of {plural(t, 'change')}" if a != t else ("the 1 change" if t == 1 else f"all {t} changes")
def verdict(report: dict, done: bool = False) -> str:
  if report.get("error"): return f"Not applied: composing it stopped on an error: {report['error']}"
  if report["status"] == "failed": return f"Not applied: {', '.join(report.get('blocking') or []) or 'a required change'} could not apply, and the flavor needs it."
  if not report["transforms"]: return "Nothing to change."
  if not (off := problems(report)): return "Everything applied." if done else "Everything applies."
  skipped = sum(1 for item in off if item["status"] in ("stale", "failed"))
  parts = ([plural(skipped, "change") + " skipped"] if skipped else []) + ([plural(len(off) - skipped, "change") + " to check"] if len(off) > skipped else [])
  return f"Works, with {' and '.join(parts)}."
def detail_lines(item: dict, verbose: bool = False) -> list:
  detail = (item.get("detail") or "").removeprefix("no longer applies: ")
  lines = [plainer(part.strip()) for part in detail.split("; ") if part.strip()]
  return lines + ([f"note: {w}" for w in item.get("warnings") or []] if verbose or item["status"] != "applied" else [])
def transform_lines(transforms: list, verbose: bool = False) -> list:
  width = min(max((len(item["id"]) for item in transforms), default=0), 34)
  lines = []
  for item in transforms:
    facts = ([SAYS[item["status"]]] if item["status"] != "applied" else []) + [item.get("what") or item["type"], *flags(item), *([item["type"]] if verbose else [])]
    lines += [f"  {item['id']:<{width}}  {' · '.join(facts)}", *(f"    {line}" for line in detail_lines(item, verbose))]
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
  return f"{suite['id']} ({src}'s installer)"
def extras(report: dict, locked: list) -> list:
  defaults = report.get("defaults") or {}
  bar = bar_summary(defaults.get("bar") or {})
  first = [p for p in (defaults.get("theme") and f"theme {defaults['theme']}", bar and f"bar: {bar}", *setting_parts(defaults),
                       apps_summary(defaults.get("apps") or {}), report.get("plugins") and "plugins " + ", ".join(report["plugins"])) if p]
  installs = [p for p in (report.get("packages") and "packages " + ", ".join(report["packages"]),
                          report.get("suites") and "plugin suites " + ", ".join(suite_text(s) for s in report["suites"])) if p]
  return [f"{label}: {value}" for label, value in (
      ("At each user's first login, theirs to change afterwards", " · ".join(first)),
      ("Installed with the flavor, each user asked before a plugin or suite", " · ".join(installs)),
      ("Removed with the flavor, reinstalled by umami remove", ", ".join(report.get("drops") or [])),
      ("On the machine, undone by umami remove", " · ".join(system_parts(report.get("system") or {}))),
      ("Over any theme, though users can still change them", ", ".join(i["id"] for i in report["transforms"] if i.get("over_theme"))),
      ("Locked, users can't change", ", ".join(locked)),
  ) if value]
def setting_parts(table: dict) -> list:
  return ["idle " + ", ".join(f"{name} {'off' if secs == 0 else f'{secs}s'}" for name, secs in sorted(table[key].items()))
          if key == "idle" else f"{key.replace('_', ' ')} {table[key]}" for key in SETTING_KEYS if key in table]
def apps_summary(apps: dict) -> str:
  counts = [f"{len(apps[key])} {label}" for key, label in (("hide", "hidden"), ("webapps", "web apps added"), ("tuis", "TUIs added")) if apps.get(key)]
  parts = (["launchers: " + ", ".join(counts)] if counts else []) + (
      ["opens " + ", ".join(f"{mime} with {app.removesuffix('.desktop')}" for mime, app in apps["open"].items())] if apps.get("open") else [])
  return " · ".join(parts)
def system_parts(system: dict) -> list:
  short = lambda units: ", ".join(unit.removesuffix(".service") for unit in units)
  svc = system.get("services") or {}
  return [part for part in (system.get("boot") == "console" and "boots to a console (sudo systemctl start sddm for the desktop)",
                            system.get("sleep") is False and "never sleeps", svc.get("enable") and "on: " + short(svc["enable"]),
                            svc.get("disable") and "off: " + short(svc["disable"]), system.get("groups") and "users in " + ", ".join(system["groups"]),
                            system.get("timezone") and f"timezone {system['timezone']}", system.get("channel") and f"expects the {system['channel']} channel",
                            system.get("firewall") and "ports open: " + ", ".join(system["firewall"]["allow"]), system.get("wake_on_lan") and "wakes on LAN") if part]
def builtin_lines(report: dict) -> list:
  by_file = {}
  for patch in report.get("builtin") or []:
    if patch["status"] == "stale": by_file.setdefault(patch["file"], []).append(patch["why"])
  return [f"umami's own edit to {path} no longer fits, so this may not hold: {'; '.join(whys)}" for path, whys in by_file.items()]
def next_steps(report: dict, flavor: str) -> list:
  off = problems(report)
  if any(item["status"] in ("stale", "failed") for item in off):
    return ["To fix it, update or remove it in the recipe and check with: umami plan <recipe>", f"Then apply it with: sudo umami flavor {flavor}"]
  return ["These still applied; the notes say what to look at."] if off else []
def one_line(report: dict) -> str:
  head, sentence = f"umami: flavor {report['flavor']}: ", verdict(report)
  lines = [head + (sentence[0].lower() + sentence[1:] if report["status"] == "failed" else applied_count(report) + " applied")]
  if off := problems(report):
    lines += [*(f"umami:   {item['id']}: {SAYS[item['status']]}" for item in off), "umami:   details and how to fix: umami status"]
  return "\n".join(lines)
