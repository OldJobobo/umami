import argparse, contextlib, json, os, shlex, subprocess, sys, tempfile
from pathlib import Path
from . import build, review, system, ui
from .compose import Composer
from .preview import SourceIndex, changed_files as changed_files, files as files, plan_tree, unified as unified
from .recipe import UmamiError, load

DEFAULT_SOURCE, JSON_HELP = "/usr/share/omarchy", "print the full report as JSON, for scripts and agents"
class Version(argparse.Action):
  def __call__(self, parser, namespace, values, option_string=None):
    stamp = build.identity()
    print(f"umami {stamp['version']} ({stamp['revision'][:12]})")
    parser.exit()

def print_report(report: dict, changes: dict | None = None, recipe_dir: str = "", verbose: bool = False):
  lines = ui.header_lines(report, [("Base", ui.base(report))])
  if report["transforms"]:
    total, ok = len(report["transforms"]), sum(1 for item in report["transforms"] if item["status"] in ("applied", "drift"))
    lines += ["", ui.style(f"Changes ({ok}/{total} {'apply' if total != 1 else 'applies'}):", "bold"),
              *ui.transform_lines(report["transforms"], verbose=verbose)]
    if (notes := ui.hidden_notes(report["transforms"])) and not verbose:
      lines.append(ui.style(f"  ({ui.plural(notes, 'note')} hidden; pass -v to show)", "dim"))
  lines += ui.extras(report, system.locked_items(report))
  if report.get("runtime"):
    lines += ["", "Verify in Hyprland after login  " + ", ".join(report["runtime"])]
  if active := report.get("active_changes"):
    rows = []
    for key, value in active.items():
      if key == "flavor": continue
      if set(value) == {"added", "removed"}: parts = [f"+{name}" for name in value["added"]] + [f"-{name}" for name in value["removed"]]
      else: parts = sorted(value)
      rows.append((key, ", ".join(parts)))
    lines += ui.kv_lines(f"Recipe changes from {active['flavor']}", rows or [("declarations", "no changes to listed keys or IDs")])
  if changes is not None:
    counts = [f"{len(changes[key])} {key}" for key in ("added", "removed", "changed") if changes[key]]
    lines += ["", f"{ui.style('Files vs ' + report.get('against', 'stock') + ':', 'bold')} {', '.join(counts) or 'none'}  {ui.style('(--files to list, --diff to inspect)', 'dim')}"]
  if builtin := ui.builtin_lines(report): lines += ["", *builtin]
  steps = ui.next_steps(report, recipe_dir or report["flavor"])
  lines += ["", ui.verdict_line(report), *ui.next_step_lines(steps, recipe_dir)]
  for line in lines: ui.say(line)
def file_list(changes: dict) -> str:
  roles = {"added": "green", "removed": "red", "changed": "yellow"}
  rows = []
  for kind in ("added", "removed", "changed"):
    for path in changes[kind]:
      mode = changes.get("modes", {}).get(path)
      suffix = f"  (mode {mode['before']} -> {mode['after']})" if mode else ""
      rows.append(f"  {ui.style(f'{kind:<8}', roles[kind])} {path}{suffix}")
  return (ui.style("Files:", "bold") + "\n" + "\n".join(rows) + "\n") if rows else ""
def recipe_hint(path: str) -> str:
  folder = Path(path).resolve().parent
  return shlex.quote(folder.name if folder.parent in [entry.resolve() for entry in system.flavor_dirs()] else str(folder))
def recipe_path(value, dirs=None):
  path = Path(value)
  return path.resolve() if path.suffix == ".toml" and path.is_file() else system.find_flavor(value, dirs) / "recipe.toml"
def emit(report, summary):
  print(json.dumps(review.summary(report) if summary else report, indent=None if summary else 2, separators=(",", ":") if summary else None))
def _paths(args):
  dirs = [Path(args.collection).resolve()] if args.collection else system.flavor_dirs()
  if args.all and args.recipes: raise UmamiError("Use either --all or specific flavor names.")
  if args.all:
    paths = review.recipes(dirs)
    if paths: return paths
    raise UmamiError("No recipes found. Check the collection directory.")
  if not args.recipes: raise UmamiError("Provide flavor names or use --all.")
  paths = {}
  for value in args.recipes:
    path = recipe_path(value, dirs)
    key = path.parent.name if path.name == "recipe.toml" else path.stem
    if key in paths: raise UmamiError(f"Duplicate flavor key {key!r}. Check each collection separately.")
    paths[key] = path
  return paths
def cmd_check(args):
  paths = _paths(args)
  previous = review.baseline(args.baseline) if args.baseline else None
  reports = review.check(paths, args.source, previous=previous, full=args.full)
  missing = sorted(set(previous or {}) - set(paths)) if args.all else []
  codes = [review.exit_code(r, args.strict) for r in reports]
  code = 1 if 1 in codes else 2 if 2 in codes or (args.strict and missing) else 0
  if args.json:
    result = {"schema": 1, "command": "check", "strict": args.strict, "missing": missing, "exit_code": code,
              "results": [review.summary(r) for r in reports] if args.summary else reports}
    print(json.dumps(result, indent=None if args.summary else 2, separators=(",", ":") if args.summary else None))
  else:
    ui.say(f"Checking {ui.plural(len(paths), 'flavor')} on {Path(args.source).resolve()}")
    for row in reports:
      if row.get("error"):
        ui.say(f"  error     {row['key']}  {row['error']}")
        continue
      label = "review" if row["issues"] and row["status"] == "ok" else row["status"]
      applied = sum(t["status"] in ("applied", "drift") for t in row["transforms"])
      ui.say(f"  {label:<9} {row['key']}  {applied}/{len(row['transforms'])} applied")
      for issue in row["issues"]:
        prefix = "new " if issue in row.get("new", []) else ""
        kind = "built-in " if issue.get("kind") == "builtin" else ""
        ui.say(f"    {prefix}{kind}{issue['id']}  {issue['state']}")
      for issue in row.get("resolved", []): ui.say(f"    cleared {issue['id']} ({issue['state']})")
      for tid, match in row.get("match_changes", {}).items(): ui.say(f"    {tid}  {match['before']} -> {match['after']}")
      if row["runtime"]: ui.say("    Verify in Hyprland  " + ", ".join(row["runtime"]))
      if args.verbose:
        for tid, name in row["matches"].items(): ui.say(f"    {tid}  {name}")
    if missing: ui.say("Missing baseline flavors  " + ", ".join(missing))
    if code: ui.say("Check failed. Use umami explain <flavor> for details.")
  return code
def cmd_explain(args):
  dirs = [Path(args.collection).resolve()] if args.collection else system.flavor_dirs()
  recipe = load(recipe_path(args.recipe, dirs))
  index = SourceIndex(args.source)
  with tempfile.TemporaryDirectory(prefix="umami-explain-") as tmp:
    report = plan_tree(recipe, index, Path(tmp) / "tree", full=args.full)
    review.assess(report, review.inventory(index.root))
    review.explain(recipe, report, index, [recipe.root.parent, *dirs], args.id)
  if args.json: emit(report, args.summary)
  else:
    ui.say(f"{recipe.name} on {ui.base(report)}")
    ui.say(f"Recipe  {recipe.path}")
    for entry in report["explanations"]:
      ui.say(f"\n{entry['id']}  {entry['status']}  {entry['what']}")
      ui.say(f"  From {entry['file']}")
      if entry.get("matched"): ui.say(f"  Matched {entry['matched']}")
      for line in ui.detail_lines(entry, args.verbose):
        if line != f"note: applied {entry.get('matched')}": ui.say(f"  {line}")
      if entry.get("verify"): ui.say(f"  Verify this setting in {entry['verify']} after login.")
      if proof := entry.get("evidence"):
        reason = {"literal": "the author's literal check matched", "reverse_patch": "the reverse patch applies",
                  "exact_replacement": "the exact replacement is present"}[proof["kind"]]
        ui.say(f"  Review possible upstream replacement in {proof.get('file') or proof.get('source')}. {reason.capitalize()}.")
      elif candidate := entry.get("candidate"):
        ui.say(f"  This patch applied in a trial of {recipe.name}. Review before adopting it.")
        ui.say(f"  {candidate['source']}")
      elif entry.get("unchecked"): ui.say(f"  Could not check alternatives. {entry['unchecked']}")
      elif entry["status"] == "stale": ui.say("  No exact upstream match found. Review the current file before changing this recipe.")
    if not args.id:
      for line in ui.builtin_lines(report): ui.say(line)
  return review.exit_code(report, args.strict)
def cmd_plan(args) -> int:
  recipe, source = load(recipe_path(args.recipe)), Path(args.source).resolve()
  index = SourceIndex(source)
  against = system.TREE if args.against == "active" else None
  if against and not (system.REPORT.is_file() and against.is_dir()): raise UmamiError("There is no active flavor to compare.")
  with tempfile.TemporaryDirectory(prefix="umami-plan-") as scratch:
    dest = Path(scratch) / "tree"
    report = plan_tree(recipe, index, dest, full=bool(args.full or args.keep), against=against, diff=args.diff)
    review.assess(report, review.inventory(source))
    if against: report["active_changes"] = review.active_changes(report, ui.read_ledger(system.REPORT, {}))
    report["against"] = args.against
    if args.keep:
      target = Path(args.keep)
      if target.exists() or target.is_symlink(): raise UmamiError(f"{target} already exists. Choose a new directory for --keep.")
      subprocess.run(["cp", "-a", "--reflink=auto", "--", str(dest), str(target)], check=True)
    if args.json: emit(report, args.summary)
    else:
      print_report(report, report["files"], recipe_hint(str(recipe.path)), args.verbose)
      if args.files or args.diff: print("\n" + file_list(report["files"]), end="")
      if args.diff: print(report["diff"], end="")
      if args.keep: ui.say(f"Composed tree kept at {args.keep}")
  return review.exit_code(report, args.strict)
def cmd_compose(args) -> int:
  report = Composer(load(recipe_path(args.recipe)), Path(args.source), Path(args.out)).run()
  review.assess(report, review.inventory(Path(args.source).resolve()))
  if args.json: emit(report, args.summary)
  else:
    print_report(report, verbose=args.verbose)
    ui.say(f"Composed into {args.out}")
  return review.exit_code(report, args.strict)
def _refresh(args):
  from . import user
  return user.refresh(args.operation)
def _run_user_sync(args) -> int:
  from . import user
  if args.login:
    if args.dry_run or args.json: raise UmamiError("Use user-sync --remove --dry-run to preview cleanup.")
    return user.login()
  if args.json and args.review: raise UmamiError("Run user-sync --review separately from --json.")
  opts = dict(interactive=args.review, assume_yes=args.yes, dry_run=args.dry_run, as_json=args.json, operation=args.operation)
  if args.remove: return user.remove(everything=args.all, **opts)
  return user.sync(args.recipe, **opts)
def main(argv=None) -> int:
  epilog = ("Examples:\n  umami status\n  umami plan zen\n  umami check --all\n  umami explain zen\n  sudo umami flavor zen\n\n"
            "Use --json for structured output. Add --summary for compact triage.")
  parser = argparse.ArgumentParser(prog="umami", description="Compose a flavor recipe onto stock Omarchy.",
                                   epilog=epilog, formatter_class=argparse.RawDescriptionHelpFormatter)
  parser.add_argument("--version", action=Version, nargs=0, help="show the version and build revision")
  sub = parser.add_subparsers(dest="command", metavar="<command>", required=True)
  flag = lambda *names, **kw: (names, {"action": "store_true", **kw})
  output = (flag("--summary", help="use compact JSON for triage"), flag("--strict", help="fail on new issues, including stale compatibility edits"),
            (("--source",), {"default": DEFAULT_SOURCE, "help": f"Omarchy tree to compose onto (default {DEFAULT_SOURCE})"}),
            flag("--json", help=JSON_HELP), flag("-v", "--verbose", help="show transform types and informational notes"))
  common = ((("recipe",), {"help": "flavor name, directory or recipe.toml path"}), *output)
  collection = ((("--collection",), {"metavar": "DIR", "help": "only use flavors in this collection"}),
                flag("--full", help="compose the entire tree"))
  commands = [
      ("check", "check a collection of recipes against one Omarchy tree", cmd_check,
       ((("recipes",), {"nargs": "*", "help": "flavor names or paths"}), flag("--all", help="check every flavor"),
        (("--baseline",), {"metavar": "FILE", "help": "compare with a reviewed check --json report"}), *collection, *output)),
      ("explain", "trace changes and test alternatives for stale patches", cmd_explain,
       (*common, (("id",), {"nargs": "?", "help": "show only this change"}), *collection)),
      ("status", "show active flavor and last composition result", lambda args: system.status(as_json=args.json, summary=args.summary),
       (flag("--json", help=JSON_HELP), flag("--summary", help="use compact JSON"))),
      ("repair", "inspect or resume interrupted machine changes", lambda args: system.repair(dry_run=args.dry_run, as_json=args.json),
       (flag("--dry-run", help="show pending steps without changing anything"), flag("--json", help=JSON_HELP))),
      ("plan", "preview a recipe in a scratch directory without changing the system", cmd_plan,
       (*common, flag("--full", help="stage the entire stock tree for comparison"), flag("--files", help="list files that differ from stock"),
        (("--against",), {"choices": ("stock", "active"), "default": "stock", "help": "compare files against stock or the active flavor"}),
        flag("--diff", help="show the unified file diff"), (("--keep",), {"metavar": "DIR", "help": "keep a copy of the composed tree"}))),
      ("export", "copy a flavor with its shared groups into a new directory", lambda args: system.export(args.flavor, Path(args.out)),
       ((("flavor",), {"help": "flavor name or directory"}), (("--out",), {"required": True, "help": "new flavor directory"}))),
      ("flavor", "[root] install, compose, and enable a flavor", lambda args: system.flavor(args.flavor, assume_yes=args.yes),
       ((("flavor",), {"help": "flavor name or directory containing recipe.toml"}),
        flag("--yes", help="remove dropped stock apps without asking"))),
      ("remove", "[root] remove the active flavor and restore stock Omarchy", lambda args: system.remove(assume_yes=args.yes),
       (flag("--yes", help="remove flavor-installed packages without asking"),)),
      ("recompose", "[root] recompose /etc/umami/recipe.toml onto stock Omarchy", lambda args: system.recompose(hook=args.hook),
       (flag("--hook", help="pacman hook mode: exit 0 even if composition fails"),)),
      ("enable", "[root] point Omarchy at the composed flavor tree (next boot)", lambda _: system.enable(), ()),
      ("disable", "[root] point Omarchy back to stock (next boot)", lambda _: system.disable(), ()),
      ("user-sync", "sync flavor plugins, defaults, and locks for your user", _run_user_sync,
       ((("--recipe",), {"help": "recipe to read (default: composed tree's copy)"}),
        flag("--dry-run", help="preview changes without applying them"), flag("--yes", help="approve new plugins and suites, or confirm their removal with --remove"),
        flag("--json", help=JSON_HELP), (("--operation",), {"help": argparse.SUPPRESS}),
        flag("--review", help="prompt for undecided plugins and suites"),
        flag("--remove", help="restore user defaults/bar and prompt to remove flavor plugins"),
        flag("--all", help=argparse.SUPPRESS), flag("--login", help=argparse.SUPPRESS))),
      ("refresh", "reload Hyprland and omarchy-shell after a live flavor switch", _refresh, ((("--operation",), {"help": argparse.SUPPRESS}),)),
      ("compose", "compose a recipe directly into an output directory", cmd_compose,
       (*common, (("--out",), {"required": True, "help": "destination directory for the composed tree"}))),
      ("system-sync", None, lambda _: system.system_sync(), ()),
  ]
  tokens = list(sys.argv[1:] if argv is None else argv)
  selected = tokens[0] if tokens and any(tokens[0] == row[0] for row in commands) else None
  for name, help_text, func, specs in commands:
    if selected and name != selected: continue
    cmd = sub.add_parser(name, **({"help": help_text} if help_text is not None else {}))
    for opt_names, kw in specs: cmd.add_argument(*opt_names, **kw)
    cmd.set_defaults(func=func)
  if tokens and tokens[0] in ("check", "explain"):
    args = sub.choices[tokens[0]].parse_intermixed_args(tokens[1:])
    args.command = tokens[0]
  else: args = parser.parse_args(tokens)
  if getattr(args, "summary", False) and not args.json: parser.error("--summary requires --json")
  if getattr(args, "summary", False) and getattr(args, "diff", False): parser.error("--summary omits diffs. Use --json --diff for the full report.")
  try: return args.func(args)
  except (UmamiError, OSError, subprocess.SubprocessError) as error:
    if getattr(args, "json", False): print(json.dumps({"schema": 1, "status": "error", "error": str(error)}))
    else: ui.error(str(error))
    return 1
  except KeyboardInterrupt: return 130

class _PipedOutput:
  """Closing a reader early must not interrupt a switch or replace its exit code."""
  def __init__(self, stream): self.stream = stream
  def __getattr__(self, name): return getattr(self.stream, name)

  def _discard(self):
    # Python retries buffered output at shutdown, which would otherwise exit 120.
    with open(os.devnull, "w") as sink: os.dup2(sink.fileno(), self.stream.fileno())

  def write(self, text):
    try: return self.stream.write(text)
    except BrokenPipeError:
      self._discard()
      return len(text)

  def flush(self):
    try: self.stream.flush()
    except BrokenPipeError: self._discard()

def entrypoint():
  if sys.stdout.isatty(): return main()
  with contextlib.redirect_stdout(_PipedOutput(sys.stdout)):
    try: return main()
    finally: sys.stdout.flush()

if __name__ == "__main__": sys.exit(entrypoint())
