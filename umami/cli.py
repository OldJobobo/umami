import argparse, difflib, filecmp, json, os, subprocess, sys, tempfile
from pathlib import Path
from . import build, system, ui, user
from .compose import REPORT_DIR, Composer
from .recipe import UmamiError, load

DEFAULT_SOURCE, JSON_HELP = "/usr/share/omarchy", "print the full report as JSON, for scripts and agents"
def note_package(report: dict, source: str):
  if Path(source).resolve() == Path(DEFAULT_SOURCE).resolve():
    report["package"] = report.get("package") or system.package_version()
def print_report(report: dict, changes: dict | None = None, recipe_dir: str = "", verbose: bool = False):
  lines = ui.header_lines(report, [("Base", ui.base(report))])
  if report["transforms"]:
    total, ok = len(report["transforms"]), sum(1 for item in report["transforms"] if item["status"] == "applied")
    lines += ["", ui.style(f"Changes ({ok}/{total} {'apply' if total != 1 else 'applies'}):", "bold"),
              *ui.transform_lines(report["transforms"], verbose=verbose)]
    if (notes := ui.hidden_notes(report["transforms"])) and not verbose:
      lines.append(ui.style(f"  ({ui.plural(notes, 'note')} hidden; pass -v to show)", "dim"))
  lines += ui.extras(report, system.locked_items(report))
  if changes is not None:
    counts = [f"{len(changes[key])} {key}" for key in ("added", "removed", "changed") if changes[key]]
    lines += ["", f"{ui.style('Files vs stock:', 'bold')} {', '.join(counts) or 'none'}  {ui.style('(--files to list, --diff to inspect)', 'dim')}"]
  if builtin := ui.builtin_lines(report): lines += ["", *builtin]
  steps = ui.next_steps(report, recipe_dir or report["flavor"])
  lines += ["", ui.verdict_line(report), *ui.next_step_lines(steps, recipe_dir)]
  for line in lines: ui.say(line)
def files(root: Path) -> set:
  result = set()
  for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
    if Path(dirpath) == root and REPORT_DIR in dirnames: dirnames.remove(REPORT_DIR)
    result.update(str((Path(dirpath) / name).relative_to(root)) for name in filenames)
  return result
def changed_files(source: Path, dest: Path) -> dict:
  before, after = files(source), files(dest)
  return {"added": sorted(after - before), "removed": sorted(before - after),
          "changed": [path for path in sorted(before & after) if not filecmp.cmp(source / path, dest / path, shallow=False)]}
def file_list(changes: dict) -> str:
  roles = {"added": "green", "removed": "red", "changed": "yellow"}
  rows = [f"  {ui.style(f'{kind:<8}', roles[kind])} {path}" for kind in ("added", "removed", "changed") for path in changes[kind]]
  return (ui.style("Files:", "bold") + "\n" + "\n".join(rows) + "\n") if rows else ""
def unified(source: Path, dest: Path, changes: dict) -> str:
  added, parts = set(changes["added"]), []
  for path in changes["added"] + changes["changed"]:
    old_bytes, new_bytes = (b"" if path in added else (source / path).read_bytes()), (dest / path).read_bytes()
    if b"\0" in old_bytes or b"\0" in new_bytes:
      parts.append(f"Binary files stock/{path} and flavor/{path} differ\n")
    else:
      parts.extend(difflib.unified_diff(old_bytes.decode("utf-8", errors="replace").splitlines(keepends=True),
                                        new_bytes.decode("utf-8", errors="replace").splitlines(keepends=True), f"stock/{path}", f"flavor/{path}"))
  return "".join(parts) + "".join(f"--- stock/{path}\n+++ /dev/null (removed)\n" for path in changes["removed"])
def recipe_hint(path: str) -> str:
  folder = Path(path).resolve().parent
  return folder.name if folder.parent in [entry.resolve() for entry in (system.own_flavors(), system.EXAMPLES) if entry] else str(folder)
def cmd_plan(args) -> int:
  recipe, source = load(args.recipe), Path(args.source).resolve()
  with tempfile.TemporaryDirectory(prefix="umami-plan-") as scratch:
    dest = Path(scratch) / "tree"
    report = Composer(recipe, source, dest).run()
    note_package(report, args.source)
    changes = changed_files(source, dest)
    if args.json:
      report["files"] = changes
      if args.diff: report["diff"] = unified(source, dest, changes)
      print(json.dumps(report, indent=2))
    else:
      print_report(report, changes, recipe_hint(args.recipe), args.verbose)
      if args.files or args.diff: print("\n" + file_list(changes), end="")
      if args.diff: print(unified(source, dest, changes), end="")
    if args.keep:
      subprocess.run(["cp", "-a", "--reflink=auto", str(dest), str(Path(args.keep))], check=True)
      if not args.json: ui.say(f"Composed tree kept at {Path(args.keep)}")
  return 2 if report["status"] == "failed" else 0
def cmd_compose(args) -> int:
  report = Composer(load(args.recipe), Path(args.source), Path(args.out)).run()
  note_package(report, args.source)
  if args.json: print(json.dumps(report, indent=2))
  else:
    print_report(report, verbose=args.verbose)
    ui.say(f"Composed into {args.out}")
  return 2 if report["status"] == "failed" else 0
def _run_user_sync(args) -> int:
  if args.login:
    if args.dry_run or args.json: raise UmamiError("Use user-sync --remove --dry-run to preview cleanup.")
    return user.login()
  if args.json and args.review: raise UmamiError("Run user-sync --review separately from --json.")
  opts = dict(interactive=args.review, assume_yes=args.yes, dry_run=args.dry_run, as_json=args.json, operation=args.operation)
  if args.remove: return user.remove(everything=args.all, **opts)
  return user.sync(args.recipe, **opts)
def main(argv=None) -> int:
  epilog = ("Examples:\n  umami status\n  umami plan examples/zen/recipe.toml\n  sudo umami flavor zen\n\n"
            "Pass --json to plan, compose, or status for structured output.")
  parser = argparse.ArgumentParser(prog="umami", description="Compose a flavor recipe onto stock Omarchy.",
                                   epilog=epilog, formatter_class=argparse.RawDescriptionHelpFormatter)
  if "--version" in (sys.argv[1:] if argv is None else argv):
    stamp = build.identity()
    print(f"umami {stamp['version']} ({stamp['revision'][:12]})")
    return 0
  parser.add_argument("--version", action="store_true", help="show the version and build revision")
  sub = parser.add_subparsers(dest="command", metavar="<command>", required=True)
  flag = lambda *names, **kw: (names, {"action": "store_true", **kw})
  common = ((("recipe",), {"help": "path to a flavor's recipe.toml"}),
            (("--source",), {"default": DEFAULT_SOURCE, "help": f"Omarchy tree to compose onto (default {DEFAULT_SOURCE})"}),
            flag("--json", help=JSON_HELP), flag("-v", "--verbose", help="show transform types and informational notes"))
  commands = [
      ("status", "show active flavor and last composition result", lambda args: system.status(as_json=args.json, summary=args.summary),
       (flag("--json", help=JSON_HELP), flag("--summary", help="use compact JSON"))),
      ("repair", "inspect or resume interrupted machine changes", lambda args: system.repair(dry_run=args.dry_run, as_json=args.json),
       (flag("--dry-run", help="show pending steps without changing anything"), flag("--json", help=JSON_HELP))),
      ("plan", "preview a recipe in a scratch directory without changing the system", cmd_plan,
       (*common, flag("--files", help="list files that differ from stock"),
        flag("--diff", help="show full unified diff against stock"), (("--keep",), {"metavar": "DIR", "help": "keep a copy of the composed tree"}))),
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
       ((("--recipe",), {"default": str(user.TREE_RECIPE), "help": "recipe to read (default: composed tree's copy)"}),
        flag("--dry-run", help="preview changes without applying them"), flag("--yes", help="approve new plugins and suites, or confirm their removal with --remove"),
        flag("--json", help=JSON_HELP), (("--operation",), {"help": argparse.SUPPRESS}),
        flag("--review", help="prompt for undecided plugins and suites"),
        flag("--remove", help="restore user defaults/bar and prompt to remove flavor plugins"),
        flag("--all", help=argparse.SUPPRESS), flag("--login", help=argparse.SUPPRESS))),
      ("refresh", "reload Hyprland and omarchy-shell after a live flavor switch", lambda args: user.refresh(args.operation), ((("--operation",), {"help": argparse.SUPPRESS}),)),
      ("compose", "compose a recipe directly into an output directory", cmd_compose,
       (*common, (("--out",), {"required": True, "help": "destination directory for the composed tree"}))),
      ("system-sync", None, lambda _: system.system_sync(), ()),
  ]
  for name, help_text, func, specs in commands:
    cmd = sub.add_parser(name, **({"help": help_text} if help_text is not None else {}))
    for opt_names, kw in specs: cmd.add_argument(*opt_names, **kw)
    cmd.set_defaults(func=func)
  args = parser.parse_args(argv)
  if getattr(args, "summary", False) and not args.json: parser.error("--summary requires --json")
  try: return args.func(args)
  except (UmamiError, OSError, subprocess.SubprocessError) as error:
    if isinstance(error, BrokenPipeError): return 0
    if getattr(args, "json", False): print(json.dumps({"schema": 1, "status": "error", "error": str(error)}))
    else: ui.error(str(error))
    return 1
  except KeyboardInterrupt: return 130
if __name__ == "__main__": sys.exit(main())
