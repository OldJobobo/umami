import argparse, difflib, filecmp, json, os, subprocess, sys, tempfile
from pathlib import Path
from . import system, ui, user
from .compose import REPORT_DIR, Composer
from .recipe import UmamiError, load

DEFAULT_SOURCE, JSON_HELP = "/usr/share/omarchy", "print the full report as JSON, for scripts and agents"
def note_package(report: dict, source: str):
  if Path(source).resolve() == Path(DEFAULT_SOURCE).resolve():
    report["package"] = report.get("package") or system.package_version()
def print_report(report: dict, changes: dict | None = None, recipe_dir: str = "", verbose: bool = False):
  lines = [f"Flavor {report['flavor']}, {ui.tier(report)} · onto {ui.base(report)}"]
  if report["transforms"]:
    lines += [f"Changes: {ui.applied_count(report)} {'apply' if len(report['transforms']) > 1 else 'applies'}",
              *ui.transform_lines(report["transforms"], verbose=verbose)]
    if (notes := ui.hidden_notes(report["transforms"])) and not verbose:
      lines.append(f"  ({ui.plural(notes, 'note')} on applied changes: --verbose shows them)")
  lines += ui.extras(report, system.locked_items(report))
  if changes is not None:
    counts = [f"{len(changes[key])} {key}" for key in ("added", "removed", "changed") if changes[key]]
    lines.append(f"Files against stock: {' · '.join(counts) or 'none'} (--files lists them, --diff shows the changes)")
  steps = ui.next_steps(report, recipe_dir or report["flavor"])
  lines += [*ui.builtin_lines(report), ui.verdict(report), *steps, *([f"Install it with: sudo umami flavor {recipe_dir}"] if not steps and recipe_dir else [])]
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
  return "".join(f"  {kind:<8} {path}\n" for kind in ("added", "removed", "changed") for path in changes[kind])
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
  if args.login: return user.login()
  if args.remove: return user.remove(interactive=args.review, assume_yes=args.yes, dry_run=args.dry_run, everything=args.all)
  return user.sync(args.recipe, dry_run=args.dry_run, interactive=args.review, assume_yes=args.yes)
def main(argv=None) -> int:
  parser = argparse.ArgumentParser(prog="umami", description="Compose a flavor recipe onto stock Omarchy.")
  sub = parser.add_subparsers(dest="command", required=True)
  flag = lambda *names, **kw: (names, {"action": "store_true", **kw})
  common = ((("recipe",), {}), (("--source",), {"default": DEFAULT_SOURCE, "help": f"Omarchy tree to compose onto (default {DEFAULT_SOURCE})"}),
            flag("--json", help=JSON_HELP), flag("-v", "--verbose", help="show each change's type and informational notes"))
  commands = [
      ("plan", "compose into a scratch directory and show what would change", cmd_plan,
       (*common, flag("--files", help="list the files that differ from stock"),
        flag("--diff", help="show the full unified diff against stock"), (("--keep",), {"metavar": "DIR", "help": "keep a copy of the composed tree"}))),
      ("compose", "compose into a new directory", cmd_compose, (*common, (("--out",), {"required": True}))),
      ("recompose", "root: compose /etc/umami/recipe.toml onto stock into /var/lib/umami/tree",
       lambda args: system.recompose(hook=args.hook), (flag("--hook", help="called from the pacman hook: exit 0 even when the composition fails"),)),
      ("flavor", "root: install a flavor (a name, or a directory with recipe.toml), compose and enable it",
       lambda args: system.flavor(args.flavor, assume_yes=args.yes),
       ((("flavor",), {}), flag("--yes", help="remove the stock apps the flavor leaves out without asking"))),
      ("remove", "root: remove the flavor: back to stock, its packages, plugins, theme and bar",
       lambda args: system.remove(assume_yes=args.yes), (flag("--yes", help="remove its packages without asking"),)),
      ("user-sync", "as your user: install the flavor's plugins (runs at login)", _run_user_sync,
       ((("--recipe",), {"default": str(user.TREE_RECIPE), "help": "recipe to read (default: the composed tree's copy)"}),
        flag("--dry-run", help="say what would be installed, change nothing"), flag("--yes", help="say yes to those plugins without asking"),
        flag("--review", help="ask about plugins you haven't said yes or no to (opened for you at login)"),
        flag("--remove", help="after umami remove: put back your theme and bar, and ask about the flavor's plugins"),
        flag("--all", help=argparse.SUPPRESS), flag("--login", help=argparse.SUPPRESS))),
      ("system-sync", argparse.SUPPRESS, lambda _: system.system_sync(), ()),
      ("refresh", "as your user, in your session: pick up a flavor switched live (umami flavor runs it)", lambda _: user.refresh(), ()),
      ("enable", "root: point Omarchy at the composed tree (after reboot)", lambda _: system.enable(), ()),
      ("disable", "root: point Omarchy back at stock (after reboot)", lambda _: system.disable(), ()),
      ("status", "show which flavor runs, and how its last composition went", lambda args: system.status(as_json=args.json), (flag("--json", help=JSON_HELP),)),
  ]
  for name, help_text, func, specs in commands:
    cmd = sub.add_parser(name, help=help_text)
    for opt_names, kw in specs: cmd.add_argument(*opt_names, **kw)
    cmd.set_defaults(func=func)
  args = parser.parse_args(argv)
  try: return args.func(args)
  except UmamiError as error: return ui.error(str(error)) or 1
  except KeyboardInterrupt: return 130
  except BrokenPipeError:
    os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    return 0
if __name__ == "__main__": sys.exit(main())
