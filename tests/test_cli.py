import contextlib
import io
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

if __package__ in (None, ""):
  sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from umami import cli, system, ui
from tests.test_compose import Fixture

BODY = """
    [[transform]]
    id = "gaps"
    type = "lua.set"
    path = "general.gaps_out"
    value = 4
"""


def report(*statuses, status="ok", **extra):
  transforms = [{"id": f"t{i}", "type": "lua.set", "required": False, "status": s, "detail": "",
                 "warnings": [], "what": "general.gaps_in = 1"} for i, s in enumerate(statuses)]
  return {"flavor": "test", "status": status, "blocking": [], "transforms": transforms, **extra}


class VerdictTest(unittest.TestCase):
  def test_skipped_and_to_check_are_counted_apart(self):
    self.assertEqual(ui.verdict(report("drift", "stale", "stale", status="degraded")),
                     "Works, with 2 changes skipped and 1 change to check.")
    self.assertIn("t0 could not apply", ui.verdict(report("stale", status="failed", blocking=["t0"])))

  def test_a_failed_patch_reads_as_a_sentence(self):
    t = report("stale")["transforms"][0]
    t["detail"] = "no longer applies: a.diff: patch failed: default/x.json:46; b.diff: patch failed: y.lua:3"
    self.assertEqual(ui.detail_lines(t), ["a.diff doesn't fit default/x.json near line 46",
                                          "b.diff doesn't fit y.lua near line 3"])

  def test_notes_on_applied_changes_wait_for_verbose(self):
    t = report("applied")["transforms"][0]
    t["warnings"] = ["informational"]
    self.assertEqual(ui.detail_lines(t), [])
    self.assertEqual(ui.detail_lines(t, verbose=True), ["note: informational"])

  def test_the_pacman_lines_name_each_problem_and_where_to_look(self):
    lines = ui.one_line(report("applied", "stale", status="degraded")).splitlines()
    self.assertTrue(lines[1].startswith("umami:   t1: skipped"))
    self.assertIn("umami status", lines[-1])

  def test_only_a_skipped_change_gets_the_steps_to_fix_it(self):
    self.assertIn("sudo umami flavor x", "\n".join(ui.next_steps(report("stale", status="degraded"), "x")))
    self.assertNotIn("sudo", "\n".join(ui.next_steps(report("drift", status="degraded"), "x")))

  def test_the_error_label_is_red_only_on_a_terminal(self):
    base_env = {k: v for k, v in os.environ.items() if k not in ("NO_COLOR", "TERM")}
    with mock.patch.dict(os.environ, {**base_env, "TERM": "xterm-256color"}, clear=True):
      for tty, coloured in ((True, True), (False, False)):
        err = io.StringIO()
        err.isatty = lambda tty=tty: tty
        with contextlib.redirect_stderr(err):
          ui.error("broken")
        self.assertEqual("\033[" in err.getvalue(), coloured)
        self.assertIn("Error:", err.getvalue())
    for env in ({"NO_COLOR": "1", "TERM": "xterm-256color"}, {"TERM": "dumb"}):
      with mock.patch.dict(os.environ, {**base_env, **env}, clear=True):
        err = io.StringIO()
        err.isatty = lambda: True
        with contextlib.redirect_stderr(err):
          ui.error("broken")
        self.assertNotIn("\033[", err.getvalue())
        self.assertIn("Error:", err.getvalue())

  def test_verdict_distinguishes_empty_recipe_from_non_transform_recipe(self):
    self.assertEqual(ui.verdict(report()), "Nothing to change.")
    self.assertEqual(ui.verdict(report(plugins=["acme.dock"])), "Ready (no base-tree transforms).")

  def test_transform_lines_show_accessible_status_badges(self):
    items = report("applied", "drift", "stale", "failed")["transforms"]
    rendered = ui.transform_lines(items)
    for line, badge in zip(rendered, ("  ok  ", "  warn", "  skip", "  fail")):
      self.assertTrue(line.startswith(badge), line)


class OutputTest(Fixture):
  def run_cli(self, *argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
      code = cli.main(list(argv))
    return code, out.getvalue()

  def test_a_closed_output_pipe_preserves_success_errors_and_strict_failures(self):
    self.recipe(BODY + """
      [[transform]]
      id = "optional"
      type = "file.remove"
      path = "missing-file"
    """)
    launcher = Path(cli.__file__).resolve().parents[1] / "bin/umami"
    plan = ["plan", str(self.recipe_dir), "--source", str(self.source)]
    # Close the reader before spawning. A small report can stay buffered until
    # interpreter shutdown, while the line-oriented output fails on the first flush.
    for args, expected in ((["--version"], 0), (plan, 0), ([*plan, "--json"], 0),
                           (["plan", str(self.dest / "absent"), "--json"], 1),
                           ([*plan, "--strict"], 2), ([*plan, "--strict", "--json"], 2)):
      with self.subTest(args=args):
        reader, writer = os.pipe()
        os.close(reader)
        with os.fdopen(writer, "wb") as pipe:
          proc = subprocess.run([sys.executable, "-IS", str(launcher), *args], stdout=pipe, stderr=subprocess.PIPE, text=True)
        self.assertEqual(proc.returncode, expected, proc.stderr)
        self.assertEqual(proc.stderr, "")

  def test_status_summary_distinguishes_active_attempt_and_user_issues(self):
    data = {"schema": 1, "scope": "machine_and_user", "this_session": str(system.TREE), "next_boot": str(system.STOCK),
            "locks": [], "recovery": [], "base_changes": {}, "next": "umami explain /etc/umami/recipe.toml",
            "report": report("stale", status="degraded", builtin=[{"id": "guard", "status": "stale"}]),
            "last_attempt": {"status": "failed", "report": {"blocking": ["missing-test-binding"]}, "fallback": True},
            "activation": {"status": "ok"}, "user": {"status": "pending", "issues": [{"action": "plugin approval"}]}}
    with mock.patch.object(system, "status_data", return_value=data):
      code, out = self.run_cli("status", "--json", "--summary")
    self.assertEqual(code, 0)
    result = json.loads(out)
    self.assertEqual(result["active_issues"], ["t0", "guard"])
    self.assertEqual(result["blocking"], ["missing-test-binding"])
    self.assertTrue(result["fallback"])
    self.assertEqual(result["user_issues"], ["plugin approval"])

  def test_plan_json_is_the_whole_report_and_nothing_else(self):
    self.recipe(BODY)
    code, out = self.run_cli("plan", str(self.recipe_dir / "recipe.toml"), "--source", str(self.source), "--json")
    data = json.loads(out)
    self.assertEqual(data["transforms"][0]["what"], "general.gaps_out = 4")
    self.assertIn("default/hypr/flavor.lua", data["files"]["added"])

  def test_plan_lists_files_only_when_asked(self):
    self.recipe(BODY)
    recipe = str(self.recipe_dir / "recipe.toml")
    code, out = self.run_cli("plan", recipe, "--source", str(self.source))
    self.assertNotIn("default/hypr/flavor.lua", out)
    code, out = self.run_cli("plan", recipe, "--source", str(self.source), "--files")
    self.assertIn("default/hypr/flavor.lua", out)

  def test_status_json_says_where_omarchy_runs_from(self):
    state = Path(self.tmp.name) / "state"
    state.mkdir()
    (state / "report.json").write_text(json.dumps(report("applied", composed_at="2026-11-18T16:48:37+00:00")))
    conf = state / "omarchy.conf"
    conf.write_text(f'export OMARCHY_PATH="{system.TREE}"\n')
    with mock.patch.object(system, "STATE", state), mock.patch.object(system, "REPORT", state / "report.json"), mock.patch.object(system, "OMARCHY_CONF", conf), \
            mock.patch.dict(os.environ, {"OMARCHY_PATH": str(system.STOCK)}):
      code, out = self.run_cli("status", "--json")
      data = json.loads(out)
      self.assertEqual((data["next_boot"], data["this_session"]), (str(system.TREE), str(system.STOCK)))

  def test_unified_reports_binary_files_without_diffing_bytes(self):
    (self.source / "assets").mkdir()
    (self.dest / "assets").mkdir(parents=True)
    (self.source / "assets/icon.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00old")
    (self.dest / "assets/icon.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00new")
    (self.dest / "assets/new.bin").write_bytes(b"\x00\x01\x02")
    diff = cli.unified(self.source, self.dest, {
        "added": ["assets/new.bin"],
        "removed": [],
        "changed": ["assets/icon.png"],
    })
    self.assertIn("Binary files stock/assets/new.bin and flavor/assets/new.bin differ\n", diff)
    self.assertIn("Binary files stock/assets/icon.png and flavor/assets/icon.png differ\n", diff)

  def test_plan_diff_emits_binary_notice_for_added_binary_file(self):
    (self.recipe_dir / "files").mkdir(parents=True)
    (self.recipe_dir / "files/logo.bin").write_bytes(b"\x00\xfflogo")
    self.recipe("""
      [[transform]]
      id = "bin"
      type = "file.add"
      path = "assets/logo.bin"
      source = "files/logo.bin"
    """)
    code, out = self.run_cli("plan", str(self.recipe_dir / "recipe.toml"), "--source", str(self.source), "--diff")
    self.assertEqual(code, 0)
    self.assertIn("Binary files stock/assets/logo.bin and flavor/assets/logo.bin differ", out)

  def test_help_hides_internal_system_sync_and_documents_json(self):
    out = io.StringIO()
    with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as ctx:
      cli.main(["--help"])
    self.assertEqual(ctx.exception.code, 0)
    text = out.getvalue()
    self.assertNotIn("==SUPPRESS==", text)
    self.assertNotIn("system-sync", text)
    self.assertIn("<command>", text)
    self.assertIn("--json", text)

  def test_root_repair_never_looks_for_root_desktop_confirmation(self):
    state = Path(self.tmp.name)
    (state / "report.json").write_text(json.dumps(report("applied", operation_id="switch")))
    with mock.patch.object(system, "STATE", state), mock.patch.object(system, "REPORT", state / "report.json"), \
         mock.patch.object(system, "configured_path", return_value=str(system.TREE)), mock.patch("os.geteuid", return_value=0), \
         mock.patch("umami.user.session_path", side_effect=AssertionError("read root session")):
      code, out = self.run_cli("repair", "--dry-run", "--json")
      self.assertEqual(code, 0)
      self.assertEqual(json.loads(out)["action"], "none")
      summary = json.loads(self.run_cli("status", "--json", "--summary")[1])
      self.assertIsNone(summary["user"])
      self.assertEqual(summary["scope"], "machine")

  def test_status_text_uses_aligned_sections_without_ansi_when_piped(self):
    state = Path(self.tmp.name) / "state"
    state.mkdir()
    (state / "report.json").write_text(json.dumps(report("applied", composed_at="2026-11-18T16:48:37+00:00")))
    conf = state / "omarchy.conf"
    conf.write_text(f'export OMARCHY_PATH="{system.TREE}"\n')
    with mock.patch.object(system, "STATE", state), mock.patch.object(system, "REPORT", state / "report.json"), mock.patch.object(system, "OMARCHY_CONF", conf), \
            mock.patch.dict(os.environ, {"OMARCHY_PATH": str(system.STOCK)}):
      code, out = self.run_cli("status")
      self.assertEqual(code, 0)
      self.assertNotIn("\033[", out)
      self.assertIn("Flavor:", out)
      self.assertIn("Active:", out)
      self.assertIn("stock Omarchy (this session) -> flavor (next boot)", out)
      self.assertIn("Result: All recipe changes applied.", out)
      self.assertNotIn("Everything applied.", out)


if __name__ == "__main__":
  unittest.main()
