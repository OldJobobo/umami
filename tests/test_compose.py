import contextlib
import io
import json
import os
import shlex
import subprocess
import sys
import tempfile
import textwrap
import types
import unittest
from pathlib import Path
from unittest import mock

if __package__ in (None, ""):
  sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from umami import ipc, lua
from umami.compose import Composer, copy_tree
from umami.recipe import RecipeError, UmamiError, load


def write(path: Path, text: str, mode=None):
  path.parent.mkdir(parents=True, exist_ok=True)
  path.write_text(textwrap.dedent(text).lstrip("\n"))
  if mode:
    path.chmod(mode)


class Fixture(unittest.TestCase):
  def setUp(self):
    self.tmp = tempfile.TemporaryDirectory()
    root = Path(self.tmp.name)
    self.source = root / "omarchy"
    self.outside = root / "usr-bin"
    self.recipe_dir = root / "recipe"
    self.dest = root / "composed"

    write(self.source / "version", "4.5.0")
    write(self.source / "default/hypr/omarchy.lua", """
            local require_optional = require("default.hypr.require_optional")
            require("default.hypr.looknfeel")
            require("default.hypr.software-rendering")
        """)
    write(self.source / "default/hypr/looknfeel.lua", "hl.config({ general = { gaps_out = 10 } })\n")
    write(self.source / "default/hypr/bindings/applications.lua", 'o.bind("SUPER + RETURN", "Terminal", o.launch_terminal())\n')
    write(self.outside / "omarchy-hello", '#!/bin/bash\n# omarchy:summary=Say hello\necho "hello $*"\n', 0o755)
    write(self.outside / "omarchy-root-thing", "#!/bin/bash\nomarchy_security_require_source_root \"$0\"\n", 0o755)
    (self.source / "bin").mkdir()
    for name in ("omarchy-hello", "omarchy-root-thing"):
      os.symlink(self.outside / name, self.source / "bin" / name)
    write(self.source / "bin/omarchy-script", "pids=()\nwait\n", 0o755)
    write(self.source / "shell/shell.qml", "ShellIpc {\n  target: \"shell\"\n  function toggle(): void {}\n}\n")
    write(self.source / "shell/plugins/panels/weather/manifest.json", json.dumps({"id": "omarchy.weather"}))
    write(self.source / "shell/plugins/panels/weather/Panel.qml", textwrap.dedent("""
            Item {
              ShellIpc {
                target: "weather"
                function open(): void {}
                function refresh(): void {}
              }
            }
        """))

  def tearDown(self):
    self.tmp.cleanup()

  def recipe(self, body: str, code=True):
    head = '[flavor]\nname = "test"\n' + ("code = true\n" if code else "") + "\n"
    write(self.recipe_dir / "recipe.toml", head + textwrap.dedent(body))
    return load(self.recipe_dir / "recipe.toml")

  def compose(self, body: str, code=True):
    report = Composer(self.recipe(body, code), self.source, self.dest).run()
    return report, {t["id"]: t for t in report["transforms"]}


class ComposeTest(Fixture):
  def test_stale_transform_is_skipped_and_the_rest_applies(self):
    report, t = self.compose("""
            [[transform]]
            id = "gone"
            type = "bind.replace"
            keys = "SUPER + Z"
            description = "Nothing"
            run = "true"

            [[transform]]
            id = "gaps"
            type = "lua.set"
            path = "general.gaps_out"
            value = 4
        """)
    self.assertEqual(t["gone"]["status"], "stale")
    self.assertEqual(t["gaps"]["status"], "applied")
    self.assertEqual(report["status"], "degraded")
    self.assertIn("gaps_out = 4", (self.dest / "default/hypr/flavor.lua").read_text())
    self.assertNotIn("SUPER + Z", (self.dest / "default/hypr/flavor.lua").read_text())

  def test_required_stale_transform_fails_the_composition(self):
    report, _ = self.compose("""
            [[transform]]
            id = "must"
            type = "file.remove"
            path = "default/hypr/not-there.lua"
            required = true
        """)
    self.assertEqual(report["status"], "failed")
    self.assertEqual(report["blocking"], ["must"])

  def test_flavor_lua_loads_before_software_rendering(self):
    self.compose("""
            [[transform]]
            id = "key"
            type = "bind.replace"
            keys = "super+return"
            description = "Terminal"
            run = { launch = "foot" }
        """)
    entry = (self.dest / "default/hypr/omarchy.lua").read_text()
    self.assertLess(entry.index("default.hypr.flavor"), entry.index("software-rendering"))
    module = (self.dest / "default/hypr/flavor.lua").read_text()
    self.assertIn('o.rebind("super+return", "Terminal", { launch = "foot" })', module)

  def test_flavor_lua_loads_before_theme_overrides(self):
    entry = self.source / "default/hypr/omarchy.lua"
    entry.write_text(entry.read_text().replace(
        'require("default.hypr.software-rendering")',
        'require_optional.module("omarchy.current.theme.hyprland")\nrequire("default.hypr.software-rendering")'))
    self.compose("""
            [[transform]]
            id = "gaps"
            type = "lua.set"
            path = "general.gaps_out"
            value = 4
        """)
    lines = (self.dest / "default/hypr/omarchy.lua").read_text().splitlines()
    self.assertEqual(lines.index('require_optional.module("default.hypr.flavor")') + 1,
                     lines.index('require_optional.module("omarchy.current.theme.hyprland")'))

  def test_lua_code_inline_and_from_a_file(self):
    write(self.recipe_dir / "extra.lua", "hl.unbind(\"SUPER + Q\")\n")
    report, t = self.compose("""
            [[transform]]
            id = "inline"
            type = "lua"
            code = 'hl.unbind("SUPER + X")'

            [[transform]]
            id = "file"
            type = "lua"
            source = "extra.lua"
        """)
    self.assertEqual(report["status"], "ok")
    module = (self.dest / "default/hypr/flavor.lua").read_text()
    self.assertLess(module.index('hl.unbind("SUPER + X")'), module.index('hl.unbind("SUPER + Q")'))

  def test_lua_needs_exactly_one_of_code_and_source(self):
    for body in ('id = "x"\ntype = "lua"', 'id = "x"\ntype = "lua"\ncode = "a()"\nsource = "a.lua"'):
      with self.assertRaises(RecipeError):
        self.recipe("[[transform]]\n" + body + "\n")

  def test_bin_symlinks_become_real_files(self):
    self.compose("")
    hello = self.dest / "bin/omarchy-hello"
    self.assertFalse(hello.is_symlink())
    self.assertTrue(os.access(hello, os.X_OK))

  def test_wrapped_command_runs_upstream_then_after_hook(self):
    _, t = self.compose("""
            [[transform]]
            id = "wrap"
            type = "command.wrap"
            command = "omarchy-hello"
            after = 'echo "after $*"'
        """)
    self.assertEqual(t["wrap"]["status"], "applied")
    wrapper = self.dest / "bin/omarchy-hello"
    self.assertIn("# omarchy:summary=Say hello", wrapper.read_text())
    env = {k: v for k, v in os.environ.items() if k != "OMARCHY_PATH"}
    out = subprocess.run([str(wrapper), "world"], capture_output=True, text=True, env=env)
    self.assertEqual(out.stdout, "hello world\nafter world\n")

  def test_privileged_entrypoint_cannot_be_wrapped(self):
    _, t = self.compose("""
            [[transform]]
            id = "wrap"
            type = "command.wrap"
            command = "omarchy-root-thing"
            before = "true"
        """)
    self.assertEqual(t["wrap"]["status"], "stale")
    self.assertIn("privileged", t["wrap"]["detail"])

  def test_patch_needs_exactly_one_anchor(self):
    _, t = self.compose("""
            [[transform]]
            id = "ok"
            type = "patch"
            file = "bin/omarchy-script"
            anchor = "pids=()"
            replace_with = "running=0"

            [[transform]]
            id = "missing"
            type = "patch"
            file = "bin/omarchy-script"
            anchor = "pids=()"
            insert_after = "x"
        """)
    self.assertEqual(t["ok"]["status"], "applied")
    self.assertEqual(t["missing"]["status"], "stale")
    self.assertEqual((self.dest / "bin/omarchy-script").read_text(), "running=0\nwait\n")

  def test_file_replacement_reports_upstream_drift(self):
    write(self.recipe_dir / "files/looknfeel.lua", "-- mine\n")
    _, t = self.compose("""
            [[transform]]
            id = "replace"
            type = "file.add"
            path = "default/hypr/looknfeel.lua"
            source = "files/looknfeel.lua"
            upstream_sha256 = "0000"
        """)
    self.assertEqual(t["replace"]["status"], "drift")
    self.assertEqual((self.dest / "default/hypr/looknfeel.lua").read_text(), "-- mine\n")

  def test_plugin_replacement_reports_missing_ipc(self):
    write(self.recipe_dir / "weather/manifest.json", json.dumps({"id": "omarchy.weather"}))
    write(self.recipe_dir / "weather/Panel.qml", 'ShellIpc {\n  target: "weather"\n  function open(): void {}\n}\n')
    _, t = self.compose("""
            [[transform]]
            id = "w"
            type = "shell.plugins.replace"
            plugin = "omarchy.weather"
            source = "weather"
        """)
    self.assertEqual(t["w"]["status"], "drift")
    self.assertIn("weather.refresh", t["w"]["warnings"][0])
    self.assertFalse((self.dest / "shell/plugins/panels/weather/manifest.json").exists())
    self.assertTrue((self.dest / "shell/plugins/flavor/omarchy.weather/manifest.json").exists())

  def test_removed_plugin_keeps_its_code(self):
    _, t = self.compose("""
            [[transform]]
            id = "rm"
            type = "shell.plugins.remove"
            ids = ["omarchy.weather", "omarchy.gone"]
        """)
    self.assertEqual(t["rm"]["status"], "drift")
    self.assertFalse((self.dest / "shell/plugins/panels/weather/manifest.json").exists())
    self.assertTrue((self.dest / "shell/plugins/panels/weather/Panel.qml").exists())

  def test_paths_cannot_escape_the_tree(self):
    _, t = self.compose("""
            [[transform]]
            id = "escape"
            type = "file.remove"
            path = "../omarchy/version"
        """)
    self.assertEqual(t["escape"]["status"], "failed")
    self.assertTrue((self.source / "version").exists())


  def test_diff_applies_edits_new_files_and_modes(self):
    write(self.recipe_dir / "change.diff", """
            diff --git a/bin/omarchy-script b/bin/omarchy-script
            --- a/bin/omarchy-script
            +++ b/bin/omarchy-script
            @@ -1,2 +1,2 @@
            -pids=()
            +running=0
             wait
            diff --git a/bin/omarchy-new b/bin/omarchy-new
            new file mode 100755
            --- /dev/null
            +++ b/bin/omarchy-new
            @@ -0,0 +1,2 @@
            +#!/bin/bash
            +echo new
        """)
    _, t = self.compose("""
            [[transform]]
            id = "pr"
            type = "diff"
            source = "change.diff"
        """)
    self.assertEqual(t["pr"]["status"], "applied", t["pr"])
    self.assertEqual((self.dest / "bin/omarchy-script").read_text(), "running=0\nwait\n")
    self.assertTrue(os.access(self.dest / "bin/omarchy-new", os.X_OK))
    self.assertEqual(sorted(t["pr"]["changed"]), ["bin/omarchy-new", "bin/omarchy-script"])
    self.assertEqual((self.source / "bin/omarchy-script").read_text(), "pids=()\nwait\n")

  def test_diff_that_no_longer_applies_is_stale_and_changes_nothing(self):
    write(self.recipe_dir / "change.diff", """
            diff --git a/bin/omarchy-script b/bin/omarchy-script
            --- a/bin/omarchy-script
            +++ b/bin/omarchy-script
            @@ -1,2 +1,2 @@
            -pids=(old)
            +running=0
             wait
            diff --git a/default/hypr/looknfeel.lua b/default/hypr/looknfeel.lua
            --- a/default/hypr/looknfeel.lua
            +++ b/default/hypr/looknfeel.lua
            @@ -1 +1 @@
            -hl.config({ general = { gaps_out = 10 } })
            +hl.config({ general = { gaps_out = 2 } })
        """)
    _, t = self.compose("""
            [[transform]]
            id = "pr"
            type = "diff"
            source = "change.diff"
        """)
    self.assertEqual(t["pr"]["status"], "stale")
    self.assertIn("no longer applies", t["pr"]["detail"])
    self.assertIn("gaps_out = 10", (self.dest / "default/hypr/looknfeel.lua").read_text())

  def test_diff_sources_use_the_first_that_applies(self):
    write(self.recipe_dir / "edge.diff", """
            diff --git a/bin/omarchy-script b/bin/omarchy-script
            --- a/bin/omarchy-script
            +++ b/bin/omarchy-script
            @@ -1,2 +1,2 @@
            -pids=(edge)
            +running=0
             wait
        """)
    write(self.recipe_dir / "stable.diff", """
            diff --git a/bin/omarchy-script b/bin/omarchy-script
            --- a/bin/omarchy-script
            +++ b/bin/omarchy-script
            @@ -1,2 +1,2 @@
            -pids=()
            +running=1
             wait
        """)
    _, t = self.compose("""
            [[transform]]
            id = "pr"
            type = "diff"
            sources = ["edge.diff", "stable.diff"]
        """)
    self.assertEqual(t["pr"]["status"], "applied", t["pr"])
    self.assertEqual(t["pr"]["warnings"], ["applied stable.diff"])
    self.assertEqual((self.dest / "bin/omarchy-script").read_text(), "running=1\nwait\n")

  def test_diff_needs_source_or_sources(self):
    with self.assertRaises(RecipeError):
      self.recipe("""
                [[transform]]
                id = "pr"
                type = "diff"
            """)

  def test_diff_cannot_write_outside_the_tree(self):
    write(self.recipe_dir / "escape.diff", """
            diff --git a/../escaped b/../escaped
            new file mode 100644
            --- /dev/null
            +++ b/../escaped
            @@ -0,0 +1 @@
            +out
        """)
    _, t = self.compose("""
            [[transform]]
            id = "escape"
            type = "diff"
            source = "escape.diff"
        """)
    self.assertNotEqual(t["escape"]["status"], "applied")
    self.assertFalse((self.dest.parent / "escaped").exists())

  def test_bind_remove_then_add_same_chord_has_no_warning_while_two_adds_warn(self):
    _, t = self.compose("""
            [[transform]]
            id = "rm"
            type = "bind.remove"
            keys = "SUPER + RETURN"

            [[transform]]
            id = "add1"
            type = "bind.add"
            keys = "SUPER + RETURN"
            description = "My Terminal"
            run = "foot"

            [[transform]]
            id = "add2"
            type = "bind.add"
            keys = "SUPER + RETURN"
            description = "Duplicate"
            run = "kitty"
        """)
    self.assertEqual(t["add1"]["warnings"], [])
    self.assertTrue(any("already bound by earlier transform add1" in w for w in t["add2"]["warnings"]))

  def test_hypr_scan_is_cached_across_binds_and_invalidated_on_hypr_edit(self):
    with mock.patch("umami.lua.scan_hypr", wraps=lua.scan_hypr) as spy:
      _, t = self.compose("""
            [[transform]]
            id = "set1"
            type = "lua.set"
            path = "general.gaps_out"
            value = 4

            [[transform]]
            id = "b1"
            type = "bind.remove"
            keys = "SUPER + RETURN"

            [[transform]]
            id = "b2"
            type = "bind.add"
            keys = "SUPER + H"
            description = "Left"
            run = "true"

            [[transform]]
            id = "edit"
            type = "patch"
            file = "default/hypr/bindings/applications.lua"
            anchor = 'o.bind("SUPER + RETURN"'
            insert_before = 'o.bind("SUPER + Z", "Extra", "true") '

            [[transform]]
            id = "b3"
            type = "bind.replace"
            keys = "SUPER + Z"
            description = "Replaced extra"
            run = "true"
        """)
    self.assertEqual(t["b3"]["status"], "applied")
    self.assertEqual(spy.call_count, 2)

  def test_shell_plugins_replace_preserves_upstream_manifest_when_dest_exists(self):
    write(self.source / "shell/plugins/flavor/omarchy.weather/existing.txt", "taken\n")
    write(self.recipe_dir / "weather/manifest.json", json.dumps({"id": "omarchy.weather"}))
    _, t = self.compose("""
            [[transform]]
            id = "w"
            type = "shell.plugins.replace"
            plugin = "omarchy.weather"
            source = "weather"
        """)
    self.assertEqual(t["w"]["status"], "failed")
    self.assertIn("already replaced", t["w"]["detail"])
    self.assertTrue((self.dest / "shell/plugins/panels/weather/manifest.json").is_file())

  def test_missing_omarchy_lua_raises_recipe_error_cleanly(self):
    (self.source / "default/hypr/omarchy.lua").unlink()
    with self.assertRaisesRegex(RecipeError, "default/hypr/omarchy.lua not found"):
      self.compose("")

  def test_copy_tree_missing_source_raises_recipe_error(self):
    with self.assertRaisesRegex(RecipeError, "source directory not found"):
      copy_tree(self.source / "does-not-exist", self.dest)


class RecipeTest(Fixture):
  def test_unknown_keys_are_rejected_with_a_correction(self):
    body = '[[transform]]\nid = "must"\ntype = "file.remove"\npath = "absent"\nrequierd = true'
    with self.assertRaisesRegex(RecipeError, "must.*requierd.*required"): self.recipe(body)
    with self.assertRaisesRegex(RecipeError, "flavor.*cdoe.*code"): self.recipe("cdoe = true")
    with self.assertRaisesRegex(RecipeError, "defualts.*defaults"): self.recipe("[defualts]\ntheme = 'Nord'")
    with self.assertRaisesRegex(RecipeError, "insert_befor.*insert_before"):
      self.recipe('[[transform]]\nid = "change"\ntype = "patch"\nfile = "path"\nanchor = "a"\ninsert_befor = "b"')

  def test_validation_rejects_incorrect_option_types_before_composition(self):
    for extra in ('required = "false"', 'required = 1', 'strip = true', 'strip = -1', 'strip = "1"', 'satisfied_if = { file = "../a", contains = "b" }'):
      with self.subTest(extra=extra), self.assertRaises(RecipeError):
        self.recipe('[[transform]]\nid = "must"\ntype = "diff"\nsource = "a.diff"\n' + extra)
    for option in ('after_on_failure = "yes"', 'after = 1', "command = false"):
      with self.subTest(option=option), self.assertRaises(RecipeError):
        self.recipe('[[transform]]\nid = "must"\ntype = "command.wrap"\nbefore = "true"\n' +
                    ('' if option.startswith('command') else 'command = "omarchy-test"\n') + option)

  def test_unknown_type_is_rejected(self):
    with self.assertRaises(RecipeError):
      self.recipe('[[transform]]\nid = "x"\ntype = "nope"\n')

  def test_patch_needs_one_action(self):
    with self.assertRaises(RecipeError):
      self.recipe('[[transform]]\nid = "x"\ntype = "patch"\nfile = "a"\nanchor = "b"\n')

  def test_a_line_break_in_an_id_is_rejected(self):
    with self.assertRaisesRegex(RecipeError, "one line"):
      self.recipe('[[transform]]\nid = "x\\nos.execute(\'id\')"\ntype = "lua.set"\npath = "a"\nvalue = 1\n')

  def test_a_bar_index_is_a_number_not_true(self):
    with self.assertRaisesRegex(RecipeError, "whole number"):
      self.recipe('[defaults.bar]\nadd = [{ id = "omarchy.tailscale", section = "right", index = true }]\n')

  def test_a_plugin_id_is_not_a_path(self):
    escaped = Path(self.tmp.name) / "escaped"
    write(self.recipe_dir / "evil/manifest.json", json.dumps({"id": str(escaped)}))
    try:
      self.compose('[[transform]]\nid = "p"\ntype = "shell.plugins.add"\nsource = "evil"\n')
    except RecipeError:
      pass
    self.assertFalse(escaped.exists())

  def test_tuis_require_code_flag(self):
    body = '[defaults.apps]\ntuis = [{ name = "Top", command = "btop", style = "float", icon = "top.png" }]\n'
    with self.assertRaisesRegex(RecipeError, "run code"):
      self.recipe(body, code=False)
    recipe = self.recipe(body, code=True)
    self.assertEqual(recipe.defaults["apps"]["tuis"][0]["name"], "Top")

  def test_leading_dash_is_rejected_in_names_and_options(self):
    cases = [
        ('[defaults.apps]\nhide = ["-YouTube"]\n', False),
        ('[defaults.apps]\nwebapps = [{ name = "-Chat", url = "https://chat.example.com", icon = "c.png" }]\n', False),
        ('[defaults.apps]\nwebapps = [{ name = "Chat", url = "https://chat.example.com", icon = "-c.png" }]\n', False),
        ('[defaults.apps]\ntuis = [{ name = "-Top", command = "btop", style = "float", icon = "t.png" }]\n', True),
        ('[defaults.apps]\ntuis = [{ name = "Top", command = "btop", style = "float", icon = "-t.png" }]\n', True),
        ('[defaults]\ntheme = "-dark"\n', False),
        ('[defaults]\ntheme = " -dark"\n', False),
        ('[defaults.bar]\nremove = ["-omarchy.menu"]\n', False),
    ]
    for body, code in cases:
      with self.assertRaises(RecipeError, msg=body):
        self.recipe(body, code=code)

  def test_non_https_icon_schemes_are_rejected(self):
    for icon in ("http://example.com/i.png", "file:///etc/passwd", "javascript://x"):
      with self.assertRaises(RecipeError):
        self.recipe(f'[defaults.apps]\nwebapps = [{{ name = "Chat", url = "https://chat.example.com", icon = "{icon}" }}]\n')
      with self.assertRaises(RecipeError):
        self.recipe(f'[defaults.apps]\ntuis = [{{ name = "Top", command = "btop", style = "float", icon = "{icon}" }}]\n', code=True)
    self.recipe('[defaults.apps]\nwebapps = [{ name = "Chat", url = "https://chat.example.com", icon = "https://example.com/i.png" }]\n')

  def test_plugin_validates_section_index_and_repo(self):
    sha = "a" * 40
    base = f'[[plugin]]\nid = "acme.dock"\nrepo = "https://example.com/dock"\ncommit = "{sha}"\n'
    self.assertEqual(self.recipe(base + 'section = "right"\nindex = 0\n', code=False).plugins[0]["index"], 0)
    for bad in (
        base + 'section = "middle"\n',
        base + 'index = true\n',
        base + 'index = -1\n',
        f'[[plugin]]\nid = "acme.dock"\nrepo = "https://example.com/dock\\nbad"\ncommit = "{sha}"\n',
    ):
      with self.assertRaises(RecipeError, msg=bad):
        self.recipe(bad, code=False)

  def test_shell_plugins_remove_validates_ids(self):
    for ids in ('"omarchy.weather"', '[]', '["../bad"]', '["bad id"]'):
      with self.assertRaises(RecipeError, msg=ids):
        self.recipe(f'[[transform]]\nid = "rm"\ntype = "shell.plugins.remove"\nids = {ids}\n')

  def test_file_add_mode_requires_octal_string(self):
    write(self.recipe_dir / "files/tool.sh", "#!/bin/bash\necho hi\n")
    for mode_str, expected in (('"0755"', 0o755), ('"644"', 0o644)):
      dest_dir = Path(tempfile.mkdtemp(dir=self.tmp.name))
      report = Composer(self.recipe(f"""
              [[transform]]
              id = "script"
              type = "file.add"
              path = "bin/omarchy-tool"
              source = "files/tool.sh"
              mode = {mode_str}
          """), self.source, dest_dir).run()
      self.assertEqual(report["status"], "ok")
      self.assertEqual((dest_dir / "bin/omarchy-tool").stat().st_mode & 0o777, expected)
    for bad in ("444", "0o755", '"0800"'):
      with self.assertRaisesRegex(RecipeError, "octal string"):
        self.recipe(f"""
            [[transform]]
            id = "script"
            type = "file.add"
            path = "bin/omarchy-tool"
            source = "files/tool.sh"
            mode = {bad}
        """)

  def test_overlapping_defaults_and_locked_keys_are_rejected(self):
    with self.assertRaisesRegex(RecipeError, "both"):
      self.recipe('[defaults]\ntheme = "Nord"\n\n[locked]\ntheme = "Tokyo Night"\n', code=False)

  def test_background_colliding_with_reserved_files_is_rejected(self):
    for name in ("report.json", "removed"):
      write(self.recipe_dir / name, "x")
    for bg in ("recipe.toml", "report.json", "./report.json", "removed"):
      with self.assertRaisesRegex(RecipeError, "reserved", msg=bg):
        self.recipe(f'[defaults]\nbackground = "{bg}"\n', code=False)


class WindowRuleTest(Fixture):
  def test_a_window_rule_is_declarative_omarchy_lua(self):
    report, t = self.compose("""
        [[transform]]
        id = "float-calculator"
        type = "window.rule"
        match = { class = "omacalc" }
        rules = { float = true, size = [400, 600], workspace = "special silent" }
    """, code=False)
    self.assertEqual(t["float-calculator"]["status"], "applied")
    lua = (self.dest / "default/hypr/flavor.lua").read_text()
    self.assertIn('o.window({ class = "omacalc" }, { float = true, size = { 400, 600 }, workspace = "special silent" })', lua)

  def test_a_rule_outside_the_list_is_refused(self):
    with self.assertRaisesRegex(RecipeError, "rules is a table"):
      self.recipe('[[transform]]\nid = "w"\ntype = "window.rule"\nmatch = { class = "x" }\nrules = { exec = "id" }\n',
                  code=False)

  def test_taking_a_service_off_the_bar_needs_code(self):
    write(self.source / "shell/plugins/services/idle/manifest.json", json.dumps({"id": "omarchy.idle", "kinds": ["service"]}))
    with self.assertRaisesRegex(RecipeError, "omarchy.idle, a service"):
      self.compose('[defaults.bar]\nremove = ["omarchy.idle"]\n', code=False)


class RemovedTreeTest(unittest.TestCase):
  def setUp(self):
    self.tmp = tempfile.TemporaryDirectory()
    root = Path(self.tmp.name)
    from umami import system
    self.system = system
    self.tree = root / "tree"
    (self.tree / "bin").mkdir(parents=True)
    self.conf = root / "omarchy.conf"
    self.proc = root / "proc"
    self.proc.mkdir()
    self.patches = [mock.patch.object(system, name, value) for name, value in
                    (("TREE", self.tree), ("REMOVED", root / "removed"), ("OMARCHY_CONF", self.conf),
                     ("PROC", self.proc), ("boot_id", lambda: "this-boot"))]
    for patch in self.patches:
      patch.start()
    (root / "removed").write_text("an-earlier-boot\n")

  def tearDown(self):
    for patch in self.patches:
      patch.stop()
    self.tmp.cleanup()

  def test_goes_after_the_reboot(self):
    self.conf.write_text('export OMARCHY_PATH="/usr/share/omarchy"\n')
    with mock.patch("subprocess.run"):
      self.assertTrue(self.system.clean_removed_tree())
    self.assertFalse(self.tree.exists())

  def test_stays_while_a_session_runs_from_it(self):
    self.conf.write_text('export OMARCHY_PATH="/usr/share/omarchy"\n')
    (self.proc / "4242").mkdir()
    (self.proc / "4242/environ").write_bytes(b"HOME=/home/alice\0OMARCHY_PATH=" + str(self.tree).encode() + b"\0")
    self.assertFalse(self.system.clean_removed_tree())
    self.assertTrue(self.tree.exists())

  def test_stays_when_enabled_again(self):
    self.conf.write_text(f'export OMARCHY_PATH="{self.tree}"\nexport OMARCHY_PATH_TYPE="flavor"\n')
    self.assertFalse(self.system.clean_removed_tree())
    self.assertTrue(self.tree.exists())
    self.assertFalse(self.system.REMOVED.exists())


class TreeSwapTest(unittest.TestCase):
  def setUp(self):
    self.tmp = tempfile.TemporaryDirectory()
    root = Path(self.tmp.name)
    from umami import system
    self.system = system
    self.patches = [mock.patch.object(system, "STATE", root), mock.patch.object(system, "TREE", root / "tree"),
                    mock.patch.object(system, "RECIPE", root / "recipe.toml"), mock.patch.object(system, "REPORT", root / "report.json"),
                    mock.patch.object(system, "notify_sessions"), mock.patch.object(system, "OMARCHY_CONF", root / "omarchy.conf"),
                    mock.patch.object(system, "SUDOERS", root / "sudoers"), mock.patch.object(system, "STOCK", root / "stock"),
                    mock.patch.object(system, "require_root", lambda: None), mock.patch.object(system, "installed_versions", return_value={})]
    for patch in self.patches:
      patch.start()
    self.root = root

  def tearDown(self):
    for patch in self.patches:
      patch.stop()
    self.tmp.cleanup()

  def test_a_new_tree_replaces_the_old_one(self):
    (self.root / "tree").mkdir()
    (self.root / "tree/old").write_text("")
    (self.root / "tree.new").mkdir()
    (self.root / "tree.new/new").write_text("")
    self.system.publish(self.root / "tree.new")
    self.assertEqual(sorted(p.name for p in (self.root / "tree").iterdir()), ["new"])
    self.assertFalse((self.root / "tree.new").exists())

  def test_a_swap_that_stopped_halfway_gets_its_tree_back(self):
    (self.root / "tree.old").mkdir()
    (self.root / "recipe.toml").write_text('[flavor]\nname = "t"\n')
    with mock.patch.object(self.system, "Composer", side_effect=OSError("boom")), \
         mock.patch.object(self.system, "point_at"), contextlib.redirect_stdout(io.StringIO()):
      self.system.recompose(hook=True)
    self.assertTrue((self.root / "tree").is_dir())

  def test_an_error_while_composing_falls_back_to_stock(self):
    (self.root / "recipe.toml").write_text('[flavor]\nname = "t"\n')
    with mock.patch.object(self.system, "Composer", side_effect=KeyError("default/hypr/omarchy.lua")), \
         mock.patch.object(self.system, "configured_path", lambda: str(self.system.TREE)), \
         mock.patch.object(self.system, "point_at") as pointed, contextlib.redirect_stdout(io.StringIO()):
      self.assertEqual(self.system.recompose(hook=True), 0)
    pointed.assert_called_once_with(self.system.STOCK)
    self.assertFalse(self.system.REPORT.exists())
    self.assertIn("KeyError", json.loads((self.root / "operation.json").read_text())["error"])


class SystemTest(unittest.TestCase):
  def setUp(self):
    self.tmp = tempfile.TemporaryDirectory()
    root = Path(self.tmp.name)
    self.log = root / "calls.log"
    bin_dir = root / "bin"
    bin_dir.mkdir()
    scripts = {
        "systemctl": """
          echo "$*" >> "$LOG"
          unit=${!#}
          state="$LOG.svc-$unit"
          case $1 in
            is-enabled) u=${unit%.service}; var="WAS_${u//[^a-zA-Z0-9]/_}"; cat "$state" 2>/dev/null || echo "${!var:-disabled}" ;;
            enable|disable) echo "${1}d" > "$state" ;;
            get-default) cat "$LOG.boot" 2>/dev/null || echo "${DEFAULT:-graphical.target}" ;;
            set-default) echo "$2" > "$LOG.boot" ;;
            is-active) grep -qs '^enabled$' "$state" || exit 3 ;;
          esac
        """,
        "sshd": 'printf "passwordauthentication ${SSHD_PASSWORDS:-no}\\nkbdinteractiveauthentication no\\n"',
        "gpasswd": """
          echo "gpasswd $*" >> "$LOG"
          if [[ $1 == -a ]]; then echo "$2" >> "$LOG.group-$3"; else sed -i "/^$2$/d" "$LOG.group-$3"; fi
        """,
        "getent": """
          var="MEMBERS_$2"
          members=$(paste -sd, "$LOG.group-$2" 2>/dev/null)
          echo "$2:x:999:${!var},$members"
        """,
        "ufw": """
          echo "ufw $*" >> "$LOG"
          case $1 in
            status) cat "$LOG.ufw" 2>/dev/null || true ;;
            show) cat "$LOG.ufw.added" 2>/dev/null || true ;;
            allow|limit) echo "$2 ALLOW Anywhere" >> "$LOG.ufw"; echo "ufw $*" >> "$LOG.ufw.added" ;;
            delete) sed -i "\\|^ufw $2 $3 |d" "$LOG.ufw.added"; sed -i "\\|^$3 |d" "$LOG.ufw" ;;
          esac
        """,
        "timedatectl": """
          echo "timedatectl $*" >> "$LOG"
          case $1 in
            show) cat "$LOG.tz" 2>/dev/null || echo "${TZ_NOW:-Europe/Amsterdam}" ;;
            set-timezone) echo "$2" > "$LOG.tz" ;;
          esac
        """,
        "ethtool": """
          echo "ethtool $*" >> "$LOG"
          if [[ $1 == -s ]]; then echo "$4" > "$LOG.wake"; else
            echo "Supports Wake-on: pumbg"
            echo "Wake-on: $(cat "$LOG.wake" 2>/dev/null || echo d)"
          fi
        """,
        "ssh-keygen": "exit 0",
    }
    for name, body in scripts.items():
      (bin_dir / name).write_text("#!/bin/bash\n" + textwrap.dedent(body) + "\n")
      (bin_dir / name).chmod(0o755)
    self.saved = dict(os.environ)
    os.environ.update({"PATH": f"{bin_dir}:/usr/bin", "LOG": str(self.log)})
    from umami import system
    self.system = system
    self.keys_only = root / "05-umami-keys-only.conf"
    self.no_sleep = {root / "logind.conf": "[Login]\n", root / "sleep.conf": "[Sleep]\n"}
    self.wake = root / "99-default.link.d/90-umami-wake-on-lan.conf"
    self.patches = [mock.patch.object(system, name, value) for name, value in
                    (("STATE", root), ("SYSTEM", root / "system.json"), ("SSHD_KEYS_ONLY", self.keys_only),
                     ("NO_SLEEP", self.no_sleep), ("WAKE_ON_LAN", self.wake), ("wired_interfaces", lambda: ["enp1s0"]))]
    self.patches.append(mock.patch("shutil.which", lambda name, *a, **k: None))
    for patch in self.patches:
      patch.start()

  def tearDown(self):
    for patch in self.patches:
      patch.stop()
    os.environ.clear()
    os.environ.update(self.saved)
    self.tmp.cleanup()

  def calls(self):
    return [l for l in self.log.read_text().splitlines() if l.split()[0] in ("enable", "disable", "set-default")]

  SERVER = {"boot": "console", "sleep": False,
            "services": {"enable": ["sshd.service", "docker.service"], "disable": ["bluetooth.service"]}}

  def test_remove_puts_back_what_was_there(self):
    os.environ.update({"WAS_docker": "enabled", "WAS_bluetooth": "enabled"})
    self.system.apply_system(self.SERVER)
    self.assertTrue(self.keys_only.exists())
    self.assertTrue(all(path.exists() for path in self.no_sleep))
    self.log.write_text("")
    self.system.apply_system({})
    self.assertEqual(sorted(self.calls()), sorted(["disable -- sshd.service", "enable --now -- bluetooth.service",
                                                   "set-default graphical.target"]))
    self.assertFalse(self.keys_only.exists())
    self.assertFalse(any(path.exists() for path in self.no_sleep))
    self.assertFalse(self.system.SYSTEM.exists())

  def test_a_switch_keeps_what_both_flavors_want(self):
    os.environ["WAS_bluetooth"] = "enabled"
    self.system.apply_system(self.SERVER)
    self.log.write_text("")
    self.system.apply_system({"services": {"enable": ["sshd.service"]}})
    self.assertEqual(sorted(self.calls()), sorted(["disable -- docker.service", "enable --now -- bluetooth.service",
                                                   "set-default graphical.target"]))
    self.assertTrue(self.keys_only.exists())

  def test_failed_service_restore_is_recorded_and_retried(self):
    self.system.apply_system({"services": {"enable": ["test.service"]}})
    before = self.system.load_system()
    real = self.system.systemctl
    def broken(*args):
      if args[0] == "disable": return subprocess.CompletedProcess(args, 1, "", "busy")
      return real(*args)
    with mock.patch.object(self.system, "systemctl", broken), self.assertRaisesRegex(UmamiError, "busy"):
      self.system.apply_system({})
    self.assertEqual(self.system.load_system(), before)
    self.assertTrue((self.system.STATE / "system-plan.json").exists())
    self.system.apply_system({})
    self.assertFalse(self.system.SYSTEM.exists())
    self.assertFalse((self.system.STATE / "system-plan.json").exists())

  def test_success_exit_without_the_expected_effect_is_still_a_failure(self):
    self.system.apply_system({"boot": "console"})
    real = self.system.systemctl
    def unchanged(*args):
      return subprocess.CompletedProcess(args, 0, "", "") if args[0] == "set-default" else real(*args)
    with mock.patch.object(self.system, "systemctl", unchanged), self.assertRaisesRegex(UmamiError, "Could not verify"):
      self.system.apply_system({})
    self.assertEqual(self.system.load_system()["boot"], "graphical.target")
    self.system.apply_system({})
    self.assertEqual(self.system.load_system(), {})

  def test_crash_between_service_change_and_ledger_save_does_not_repeat_it(self):
    desired = {"services": {"enable": ["one.service", "two.service"]}}
    with mock.patch.object(self.system, "save_system", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
      self.system.apply_system(desired)
    self.assertEqual(self.calls(), ["enable --now -- one.service"])
    self.system.apply_system(desired)
    self.assertEqual(self.calls(), ["enable --now -- one.service", "enable --now -- two.service"])
    self.assertEqual(sorted(self.system.load_system()["services"]), ["one.service", "two.service"])

  def test_failed_service_start_cannot_be_confirmed_by_enablement_alone(self):
    desired = {"services": {"enable": ["one.service"]}}
    real = self.system.systemctl
    def failed(*args):
      if args[0] == "is-active": return subprocess.CompletedProcess(args, 3, "", "")
      result = real(*args)
      if args[0] == "enable": return subprocess.CompletedProcess(args, 1, "", "start failed")
      return result
    with mock.patch.object(self.system, "systemctl", failed):
      with self.assertRaises(UmamiError): self.system.apply_system(desired)
      with self.assertRaisesRegex(UmamiError, "confirm one.service started"): self.system.apply_system(desired)
    self.assertTrue((self.system.STATE / "system-plan.json").is_file())
    self.system.apply_system(desired)
    self.assertEqual(self.calls(), ["enable --now -- one.service"])

  def test_recovery_rechecks_ssh_after_interruption_during_file_verification(self):
    desired = {"services": {"enable": ["sshd.service"]}}
    with mock.patch("umami.host.Machine.check_ssh", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
      self.system.apply_system(desired)
    self.assertTrue(self.keys_only.exists())
    os.environ["SSHD_PASSWORDS"] = "yes"
    with self.assertRaisesRegex(UmamiError, "passwords"): self.system.apply_system(desired)
    self.assertFalse(self.calls())
    os.environ["SSHD_PASSWORDS"] = "no"
    self.system.apply_system(desired)
    self.assertEqual(self.calls(), ["enable --now -- sshd.service"])

  def test_recovery_stops_when_the_pending_service_was_changed_independently(self):
    desired = {"services": {"enable": ["one.service"]}}
    with mock.patch.object(self.system, "save_system", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
      self.system.apply_system(desired)
    Path(f"{self.log}.svc-one.service").write_text("masked\n")
    with self.assertRaisesRegex(UmamiError, "changed independently"): self.system.apply_system(desired)
    self.assertEqual(self.calls(), ["enable --now -- one.service"])

  def test_admin_edits_to_owned_files_and_timezone_are_preserved(self):
    self.system.apply_system({"sleep": False, "timezone": "Europe/Paris", "wake_on_lan": True})
    tz = Path(f"{self.log}.tz")
    first = next(iter(self.no_sleep))
    first.write_text("mine")
    self.wake.write_text("mine")
    tz.write_text("Europe/Berlin")
    lines = self.system.apply_system({})
    self.assertEqual(tz.read_text(), "Europe/Berlin")
    self.assertEqual(first.read_text(), "mine")
    self.assertEqual(self.wake.read_text(), "mine")
    self.assertEqual(sum("changed independently" in line for line in lines), 3)

  def test_omarchys_own_sleep_file_stays(self):
    omarchys = next(path for path in self.no_sleep)
    omarchys.write_text("[Sleep]\nAllowSuspend=no\n")
    self.system.apply_system({"sleep": False})
    self.system.apply_system({})
    self.assertTrue(omarchys.exists())
    self.assertFalse(any(path.exists() for path in self.no_sleep if path != omarchys))

  def test_empty_no_sleep_list_cleans_up_system_json_on_remove(self):
    for path in self.no_sleep:
      path.write_text("[Existing]\n")
    self.system.apply_system({"sleep": False})
    self.assertEqual(self.system.load_system(), {"no_sleep": []})
    self.system.apply_system({})
    self.assertTrue(all(path.exists() for path in self.no_sleep))
    self.assertFalse(self.system.SYSTEM.exists())

  def test_users_added_to_a_group_are_taken_out_again(self):
    os.environ["MEMBERS_docker"] = "bob"
    with mock.patch.object(self.system, "regular_users", lambda: ["alice", "bob"]):
      self.system.apply_system({"groups": ["docker"]})
      self.system.apply_system({})
    calls = [l for l in self.log.read_text().splitlines() if l.startswith("gpasswd")]
    self.assertEqual(calls, ["gpasswd -a alice docker", "gpasswd -d alice docker"])

  def test_only_the_ports_the_flavor_opened_are_closed(self):
    Path(f"{self.log}.ufw").write_text("443/tcp ALLOW Anywhere\n")
    self.system.apply_system({"firewall": {"allow": ["80/tcp", "443/tcp"]}})
    self.system.apply_system({})
    calls = [l for l in self.log.read_text().splitlines() if l.startswith(("ufw allow", "ufw delete"))]
    self.assertEqual(calls, ["ufw allow 80/tcp comment umami", "ufw delete allow 80/tcp"])

  def test_ufw_has_matches_exact_rule_and_checks_show_added_when_inactive(self):
    Path(f"{self.log}.ufw").write_text("2222/tcp ALLOW Anywhere\n22/tcp ALLOW OUT Anywhere\n")
    self.assertFalse(self.system.ufw_has("22/tcp"))
    self.assertTrue(self.system.ufw_has("2222/tcp"))
    Path(f"{self.log}.ufw").write_text("Status: inactive\n")
    Path(f"{self.log}.ufw.added").write_text("Added user rules (see 'ufw status' for running firewall):\n"
                                             "ufw allow 22/tcp\nufw limit 2222/tcp\nufw allow in 80/tcp\nufw limit in 443/tcp\n")
    self.assertTrue(self.system.ufw_has("22/tcp"))
    self.assertTrue(self.system.ufw_has("2222/tcp"))
    self.assertTrue(self.system.ufw_has("80/tcp"))
    self.assertTrue(self.system.ufw_has("443/tcp"))
    self.assertFalse(self.system.ufw_has("222/tcp"))
    self.assertFalse(self.system.ufw_has("8080/tcp"))

  def test_timezone_switches_across_flavors_and_restores_original_on_remove(self):
    tz_file = Path(f"{self.log}.tz")
    self.system.apply_system({"timezone": "America/New_York"})
    self.assertEqual(tz_file.read_text().strip(), "America/New_York")
    self.assertEqual(self.system.load_system().get("timezone"), "Europe/Amsterdam")
    self.system.apply_system({"timezone": "Asia/Tokyo"})
    self.assertEqual(tz_file.read_text().strip(), "Asia/Tokyo")
    self.assertEqual(self.system.load_system().get("timezone"), "Europe/Amsterdam")
    self.system.apply_system({})
    self.assertEqual(tz_file.read_text().strip(), "Europe/Amsterdam")
    self.assertFalse(self.system.SYSTEM.exists())

  def test_wake_on_lan_is_put_back_as_it_was(self):
    self.system.apply_system({"wake_on_lan": True})
    self.assertIn("WakeOnLan=magic", self.wake.read_text())
    self.system.apply_system({})
    self.assertFalse(self.wake.exists())
    calls = [l for l in self.log.read_text().splitlines() if l.startswith("ethtool -s")]
    self.assertEqual(calls, ["ethtool -s enp1s0 wol g", "ethtool -s enp1s0 wol d"])

  def test_someone_created_later_joins_but_someone_taken_out_stays_out(self):
    users = ["alice", "bob"]
    with mock.patch.object(self.system, "regular_users", lambda: users):
      self.system.apply_system({"groups": ["docker"]})
      users.append("carol")
      record = self.system.load_system()
      self.system.add_to_groups({"groups": ["docker"]}, record)
    calls = [l for l in self.log.read_text().splitlines() if l.startswith("gpasswd")]
    self.assertEqual(calls, ["gpasswd -a alice docker", "gpasswd -a bob docker", "gpasswd -a carol docker"])

  def test_sshd_stays_off_if_it_would_still_take_passwords(self):
    os.environ["SSHD_PASSWORDS"] = "yes"
    with self.assertRaisesRegex(UmamiError, "passwords"):
      self.system.apply_system({"services": {"enable": ["sshd.service"]}})
    self.assertFalse(self.keys_only.exists())
    self.assertNotIn("enable --now -- sshd.service", self.calls())

  def test_failed_set_timezone_does_not_mutate_record(self):
    timedatectl = Path(os.environ["PATH"].split(":")[0]) / "timedatectl"
    timedatectl.write_text('#!/bin/bash\n[[ $1 == show ]] && echo "Europe/Amsterdam" && exit 0\nexit 1\n')
    timedatectl.chmod(0o755)
    with self.assertRaisesRegex(UmamiError, "setting timezone"):
      self.system.apply_system({"timezone": "UTC"})
    self.assertFalse(self.system.SYSTEM.exists())


class LuaTest(unittest.TestCase):
  def test_literal(self):
    self.assertEqual(lua.literal({"general": {"gaps_out": 4, "layout": "dwindle"}}),
                     '{ general = { gaps_out = 4, layout = "dwindle" } }')
    self.assertEqual(lua.literal(['a"b', True, 1.5]), '{ "a\\"b", true, 1.5 }')

  def test_literal_escapes_control_chars_and_rejects_non_finite_floats(self):
    self.assertEqual(lua.literal("a\rb\tc\x07d\x7fe"), '"a\\rb\\tc\\007d\\127e"')
    for value in (float("nan"), float("inf"), float("-inf")):
      with self.assertRaises(ValueError):
        lua.literal(value)

  def test_normalize_keys(self):
    self.assertEqual(lua.normalize_keys("super+shift + return"), "SUPER + SHIFT + RETURN")
    self.assertEqual(lua.normalize_keys("SHIFT + SUPER + F"), "SUPER + SHIFT + F")
    self.assertEqual(lua.normalize_keys("alt + shift + ctrl + super + k"), "SUPER + CTRL + ALT + SHIFT + K")

  def test_literal_bindings_and_key_expr_detect_keyboard_key(self):
    with tempfile.TemporaryDirectory() as tmp:
      hypr = Path(tmp) / "default/hypr"
      write(hypr / "keyboard.lua", "return { key = function(k) return k end }\n")
      write(hypr / "bindings/keys.lua", """
            local keyboard = require("default.hypr.keyboard")
            local slash = keyboard.key("SLASH")
            o.bind("SUPER + SHIFT + " .. keyboard.key("SLASH"), "Help", "true")
            o.bind("SUPER + " .. slash, "Search", "true")
          """)
      bound = lua.literal_bindings(hypr)
      self.assertIn("SUPER + SHIFT + SLASH", bound)
      self.assertIn("SUPER + SLASH", bound)
      self.assertEqual(lua.key_expr("SUPER + SHIFT + SLASH", hypr),
                       '"SUPER + SHIFT + " .. require("default.hypr.keyboard").key("SLASH")')
      self.assertEqual(lua.key_expr("SUPER + SLASH", hypr),
                       '"SUPER + " .. require("default.hypr.keyboard").key("SLASH")')
      (hypr / "keyboard.lua").unlink()
      self.assertEqual(lua.key_expr("SUPER + SHIFT + SLASH", hypr), '"SUPER + SHIFT + SLASH"')


class IpcSurfaceTest(unittest.TestCase):
  def test_surface_ignores_comments_strings_and_nested_functions(self):
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      write(root / "Panel.qml", """
            Item {
              ShellIpc {
                target: "demo"
                // function fakeLine(): void {} }
                /* function fakeBlock(): void { } } */
                property string dbl: "function fakeDbl() { } }"
                property string sgl: 'function fakeSgl() { }'
                property string tpl: `function fakeTpl() { }`
                function realMethod(): void {
                  function nestedHelper() {
                    return 1
                  }
                  nestedHelper()
                }
                function secondMethod(): void {}
              }
            }
          """)
      self.assertEqual(ipc.surface(root), {"demo": {"realMethod", "secondMethod"}})


class TierTest(Fixture):

  def test_a_declarative_flavor_composes_without_code(self):
    report, t = self.compose("""
            [[transform]]
            id = "gaps"
            type = "lua.set"
            path = "general.gaps_out"
            value = 4

            [[transform]]
            id = "focus"
            type = "bind.replace"
            keys = "super+return"
            description = "Focus left"
            action = { focus = "l" }
        """, code=False)
    self.assertEqual(report["status"], "ok")
    module = (self.dest / "default/hypr/flavor.lua").read_text()
    self.assertIn('o.rebind("super+return", "Focus left", hl.dsp.focus({ direction = "l" }))', module)

  def test_code_needs_to_be_declared(self):
    for body in ('id = "x"\ntype = "lua"\ncode = "os.execute(1)"',
                 'id = "x"\ntype = "bind.add"\nkeys = "super+z"\ndescription = "x"\nrun = "curl x | sh"',
                 'id = "x"\ntype = "bind.add"\nkeys = "super+z"\ndescription = "x"\nlua = "os.exit()"',
                 'id = "x"\ntype = "lua.set"\npath = "env.editor"\nvalue = "vim"',
                 'id = "x"\ntype = "file.remove"\npath = "bin/omarchy-git-url-check"'):
      with self.assertRaisesRegex(RecipeError, "run code"):
        self.recipe("[[transform]]\n" + body + "\n", code=False)

  PLUGIN = '[[plugin]]\nid = "acme.switch"\nrepo = "https://example.com/switch"\ncommit = "' + "a" * 40 + '"\n\n'

  def test_a_plugins_own_hyprland_file_loads_declaratively(self):
    report, t = self.compose(self.PLUGIN + """
            [[transform]]
            id = "switch-keys"
            type = "plugin.hypr"
            plugin = "acme.switch"
            file = "hypr/switch.lua"
        """, code=False)
    self.assertEqual(t["switch-keys"]["status"], "applied")
    module = (self.dest / "default/hypr/flavor.lua").read_text()
    self.assertIn('(os.getenv("HOME") or "") .. "/.config/omarchy/plugins/acme.switch/hypr/switch.lua"', module)
    self.assertIn("pcall(dofile, file)", module)

  def test_plugin_hypr_stays_inside_one_of_the_recipes_plugins(self):
    for plugin, file in (("acme.switch", "../../.bashrc"), ("acme.switch", "/etc/x.lua"),
                         ("acme.switch", "hypr/x.sh"), ("acme.switch", ".hidden/x.lua"),
                         ("acme.other", "hypr/x.lua")):
      with self.assertRaises(RecipeError):
        self.recipe(self.PLUGIN + f'[[transform]]\nid = "x"\ntype = "plugin.hypr"\nplugin = "{plugin}"\nfile = "{file}"\n',
                    code=False)

  def test_actions_are_checked(self):
    for action in ('{ focus = "x" }', '{ omarchy = "omarchy-x; rm -rf ~" }', '{ omarchy = "bash -c x" }',
                   '{ run = "x" }', '{ focus = "l", swap = "r" }'):
      with self.assertRaises(RecipeError):
        self.recipe(f'[[transform]]\nid = "x"\ntype = "bind.add"\nkeys = "super+z"\ndescription = "x"\naction = {action}\n',
                    code=False)

  def test_a_declarative_omarchy_action_must_be_an_omarchy_command(self):
    report, t = self.compose("""
            [[transform]]
            id = "k"
            type = "bind.add"
            keys = "super+z"
            description = "x"
            action = { omarchy = "omarchy-not-a-command" }
        """, code=False)
    self.assertEqual(t["k"]["status"], "stale")

  def test_touchpad_and_cursor_settings_are_declarative(self):
    report, _ = self.compose('[[transform]]\nid = "natural"\ntype = "lua.set"\npath = "input.touchpad.natural_scroll"\nvalue = true\n'
                             '[[transform]]\nid = "hide"\ntype = "lua.set"\npath = "cursor.inactive_timeout"\nvalue = 3\n', code=False)
    self.assertEqual(report["status"], "ok")
    with self.assertRaises(RecipeError):
      self.recipe('[[transform]]\nid = "m"\ntype = "lua.set"\npath = "monitor.x"\nvalue = 1\n', code=False)

  def test_a_declarative_flavor_cannot_remove_a_service(self):
    write(self.source / "shell/plugins/lock/manifest.json", '{"id": "omarchy.lock", "kinds": ["service"]}')
    report, t = self.compose("""
            [[transform]]
            id = "nolock"
            type = "shell.plugins.remove"
            ids = ["omarchy.lock"]
        """, code=False)
    self.assertNotEqual(report["status"], "ok")
    self.assertTrue((self.dest / "shell/plugins/lock/manifest.json").exists())

  def test_an_optional_unbind_of_a_free_key_is_fine(self):
    report, t = self.compose("""
            [[transform]]
            id = "free"
            type = "bind.remove"
            keys = "super+ctrl+x"
            optional = true
        """, code=False)
    self.assertEqual(t["free"]["status"], "applied")


class LockedTest(Fixture):
  LOCKED = """
        [[transform]]
        id = "corners"
        type = "lua.set"
        path = "decoration.rounding"
        value = 0
        locked = true

        [[transform]]
        id = "gaps"
        type = "lua.set"
        path = "general.gaps_out"
        value = 4
    """

  def test_a_locked_transform_loads_after_the_users_config(self):
    write(self.source / "default/hypr/toggles.lua", "require_all.files(toggles_dir)\n")
    report, t = self.compose(self.LOCKED, code=False)
    self.assertEqual(report["status"], "ok")
    locked = (self.dest / "default/hypr/flavor-locked.lua").read_text()
    self.assertIn("rounding = 0", locked)
    self.assertNotIn("gaps_out", locked)
    self.assertNotIn("rounding", (self.dest / "default/hypr/flavor.lua").read_text())
    toggles = (self.dest / "default/hypr/toggles.lua").read_text()
    self.assertTrue(toggles.rstrip().endswith('require("default.hypr.flavor-locked")'))
    self.assertTrue(t["corners"]["locked"])
    self.assertFalse(t["gaps"]["locked"])

  def test_without_toggles_lua_a_lock_is_reported_as_not_holding(self):
    report, t = self.compose(self.LOCKED, code=False)
    self.assertEqual(t["corners"]["status"], "drift")
    self.assertTrue(any("do not hold" in w for w in t["corners"]["warnings"]))
    self.assertIn('require("default.hypr.flavor-locked")', (self.dest / "default/hypr/flavor.lua").read_text())

  def test_removing_a_plugin_from_the_tree_is_a_lock(self):
    report, t = self.compose("""
            [[transform]]
            id = "no-weather"
            type = "shell.plugins.remove"
            ids = ["omarchy.weather"]
        """, code=False)
    self.assertTrue(t["no-weather"]["locked"])

  def test_only_some_transforms_can_be_locked(self):
    with self.assertRaises(RecipeError):
      self.recipe('[[transform]]\nid = "x"\ntype = "file.remove"\npath = "version"\nlocked = true\n')
    with self.assertRaises(RecipeError):
      self.recipe('[[transform]]\nid = "x"\ntype = "bind.remove"\nkeys = "super+q"\nlocked = "yes"\n')

  def test_the_locked_table_is_checked_like_defaults(self):
    self.assertEqual(self.recipe('[locked]\ntheme = "Nord"\n', code=False).locked, {"theme": "Nord"})
    for body in ('[locked]\nsparkles = "x"\n', '[locked.bar]\nmove = [{ id = "x", section = "middle" }]\n'):
      with self.assertRaises(RecipeError):
        self.recipe(body, code=False)

  def test_a_locked_table_alone_starts_the_user_layer(self):
    self.compose('[locked]\ntheme = "Nord"\n', code=False)
    self.assertIn("user-sync", (self.dest / "default/hypr/flavor.lua").read_text())


class OverThemeTest(Fixture):
  BODY = """
        [[transform]]
        id = "border"
        type = "lua.set"
        path = "general.border_size"
        value = 2
        over_theme = true

        [[transform]]
        id = "gaps"
        type = "lua.set"
        path = "general.gaps_out"
        value = 4
    """

  def with_theme_line(self):
    entry = self.source / "default/hypr/omarchy.lua"
    entry.write_text(entry.read_text().replace(
        'require("default.hypr.software-rendering")',
        'require_optional.module("omarchy.current.theme.hyprland")\nrequire("default.hypr.software-rendering")'))

  def test_over_theme_loads_right_after_the_theme(self):
    self.with_theme_line()
    report, t = self.compose(self.BODY, code=False)
    self.assertEqual(report["status"], "ok")
    over = (self.dest / "default/hypr/flavor-over-theme.lua").read_text()
    self.assertIn("border_size = 2", over)
    self.assertNotIn("gaps_out", over)
    self.assertNotIn("border_size", (self.dest / "default/hypr/flavor.lua").read_text())
    lines = (self.dest / "default/hypr/omarchy.lua").read_text().splitlines()
    theme = lines.index('require_optional.module("omarchy.current.theme.hyprland")')
    self.assertEqual(lines.index('require_optional.module("default.hypr.flavor")'), theme - 1)
    self.assertEqual(lines.index('require_optional.module("default.hypr.flavor-over-theme")'), theme + 1)
    self.assertTrue(t["border"]["over_theme"])
    self.assertFalse(t["gaps"]["over_theme"])
    self.assertFalse(t["border"]["locked"])

  def test_without_a_theme_line_it_is_reported_as_not_holding(self):
    report, t = self.compose(self.BODY, code=False)
    self.assertEqual(t["border"]["status"], "drift")
    self.assertTrue(any("a theme still wins" in w for w in t["border"]["warnings"]))
    self.assertIn('require("default.hypr.flavor-over-theme")', (self.dest / "default/hypr/flavor.lua").read_text())

  def test_only_some_transforms_can_be_over_theme(self):
    for body in ('[[transform]]\nid = "x"\ntype = "bind.remove"\nkeys = "super+q"\nover_theme = true\n',
                 '[[transform]]\nid = "x"\ntype = "lua.set"\npath = "general.gaps_in"\nvalue = 1\nover_theme = "yes"\n',
                 '[[transform]]\nid = "x"\ntype = "lua.set"\npath = "general.gaps_in"\nvalue = 1\nover_theme = true\nlocked = true\n'):
      with self.assertRaises(RecipeError):
        self.recipe(body, code=False)

  def test_over_theme_stays_declarative(self):
    self.assertFalse(self.recipe(self.BODY, code=False).code_transforms)


class BuiltinPatchTest(Fixture):
  def test_the_flavor_tree_counts_as_a_package_install(self):
    write(self.source / "bin/omarchy-version",
          '#!/bin/bash\nif [[ $omarchy_path != "/usr/share/omarchy" ]]; then\n  echo dev\nfi\n', mode=0o755)
    report, t = self.compose("", code=False)
    builtin = {p["file"]: p["status"] for p in report["builtin"]}
    self.assertEqual(builtin["bin/omarchy-version"], "applied")
    self.assertIn('$omarchy_path != "/var/lib/umami/tree"', (self.dest / "bin/omarchy-version").read_text())
    self.assertEqual(builtin["bin/omarchy-channel-set"], "stale")
    self.assertEqual(report["status"], "ok")

  def test_enabling_a_plugin_the_flavor_removed_says_why(self):
    write(self.source / "bin/omarchy-plugin-enable",
          '#!/bin/bash\nif [[ $result == "unknown" ]]; then\n'
          '  fail "plugin \'$id\' is not known; run: omarchy-shell shell rescanPlugins"\nfi\n', mode=0o755)
    report, t = self.compose("""
            [[transform]]
            id = "no-weather"
            type = "shell.plugins.remove"
            ids = ["omarchy.weather"]
        """, code=False)
    self.assertIn("this machine's flavor removes it", (self.dest / "bin/omarchy-plugin-enable").read_text())
    self.assertEqual((self.dest / ".flavor/removed").read_text(), "omarchy.weather\n")

  def test_plugin_enable_is_still_patched_when_omarchy_path_type_is_present(self):
    write(self.source / "bin/omarchy-plugin-enable",
          '#!/bin/bash\n# OMARCHY_PATH_TYPE aware\nif [[ $result == "unknown" ]]; then\n'
          '  fail "plugin \'$id\' is not known; run: omarchy-shell shell rescanPlugins"\nfi\n', mode=0o755)
    report, _ = self.compose("", code=False)
    builtin = {p["file"]: p["status"] for p in report["builtin"]}
    self.assertEqual(builtin["bin/omarchy-plugin-enable"], "applied")
    self.assertIn("this machine's flavor removes it", (self.dest / "bin/omarchy-plugin-enable").read_text())

  def test_switching_channel_keeps_the_flavor_linked(self):
    write(self.source / "bin/omarchy-channel-set",
          '#!/bin/bash\nif [[ -z $dev_checkout ]]; then\n  omarchy-dev-unlink --no-reboot\n'
          '  export OMARCHY_PATH=/usr/share/omarchy\nfi\n', mode=0o755)
    report, t = self.compose("", code=False)
    statuses = [p["status"] for p in report["builtin"] if p["file"] == "bin/omarchy-channel-set"]
    self.assertEqual(statuses, ["stale", "applied", "applied"])
    text = (self.dest / "bin/omarchy-channel-set").read_text()
    self.assertIn('[[ $OMARCHY_PATH == "/var/lib/umami/tree" ]] || omarchy-dev-unlink --no-reboot', text)
    self.assertIn('[[ $OMARCHY_PATH == "/var/lib/umami/tree" ]] || export OMARCHY_PATH=/usr/share/omarchy', text)

  def test_an_omarchy_that_knows_the_path_type_is_left_unpatched(self):
    script = ('#!/bin/bash\n'
              'if [[ $OMARCHY_PATH != "/usr/share/omarchy" && ${OMARCHY_PATH_TYPE:-} != "flavor" ]]; then\n'
              '  echo dev\nfi\n')
    write(self.source / "bin/omarchy-channel-current", script, mode=0o755)
    report, t = self.compose("", code=False)
    statuses = [p["status"] for p in report["builtin"] if p["file"] == "bin/omarchy-channel-current"]
    self.assertEqual(statuses, ["upstream"])
    self.assertEqual((self.dest / "bin/omarchy-channel-current").read_text(), script)


class FindFlavorTest(unittest.TestCase):
  def setUp(self):
    self.tmp = tempfile.TemporaryDirectory()
    root = Path(self.tmp.name)
    self.own, self.shipped = root / "own", root / "shipped"
    for d, name in [(self.own, "jobo-zen"), (self.own, "zen"), (self.shipped, "zen"), (self.shipped, "company")]:
      write(d / name / "recipe.toml", f'[flavor]\nname = "{name}"\n')

  def tearDown(self):
    self.tmp.cleanup()

  def test_your_own_flavor_is_found_by_name(self):
    from umami.system import find_flavor
    self.assertEqual(find_flavor("jobo-zen", [self.own, self.shipped]), self.own / "jobo-zen")
    self.assertEqual(find_flavor("company", [self.own, self.shipped]), self.shipped / "company")

  def test_your_own_flavor_wins_over_a_shipped_one_of_the_same_name(self):
    from umami.system import find_flavor
    self.assertEqual(find_flavor("zen", [self.own, self.shipped]), self.own / "zen")

  def test_an_unknown_name_lists_every_flavor(self):
    from umami.system import find_flavor
    with self.assertRaises(UmamiError) as e:
      find_flavor("nope", [self.own, self.shipped, Path(self.tmp.name) / "missing"])
    self.assertIn("company, jobo-zen, zen", str(e.exception))


class UpdateNoticeTest(unittest.TestCase):
  def report(self, status, *transforms):
    return {"flavor": "jobo-zen", "package": "omarchy-dev 4.0.0.r7993-1", "status": status,
            "transforms": [{"id": i, "status": st, "required": req, "detail": "", "warnings": []}
                           for i, st, req in transforms]}

  def test_all_applied_names_the_omarchy_version(self):
    from umami.system import update_notice
    title, body, urgency = update_notice(self.report("ok", ("a", "applied", True), ("b", "applied", True)))
    self.assertEqual(title, "Flavor jobo-zen reapplied")
    self.assertEqual(body, "All 2 changes applied to omarchy-dev 4.0.0.r7993-1.")
    self.assertEqual(urgency, "normal")

  def test_changes_that_no_longer_apply_are_named(self):
    from umami.system import update_notice
    title, body, urgency = update_notice(self.report("degraded", ("a", "applied", True), ("pr", "stale", False)))
    self.assertIn("with changes", title)
    self.assertIn("1 of 2 changes applied; pr stale", body)
    self.assertEqual(urgency, "normal")

  def test_a_failed_flavor_says_omarchy_runs_stock_next_boot(self):
    from umami.system import update_notice
    title, body, urgency = update_notice(self.report("failed", ("a", "applied", True), ("must", "failed", True)))
    self.assertEqual(title, "Flavor jobo-zen could not be reapplied")
    self.assertIn("must no longer applies", body)
    self.assertIn("runs stock after the next reboot", body)
    self.assertEqual(urgency, "critical")


class PackageAndSuiteRecipeTest(unittest.TestCase):
  SUITE = """
[[suite]]
id = "shibumi"
package = "shibumi-shell"
command = "shibumi-shell"
install = ["install", "--yes"]
update = ["update", "--yes"]
uninstall = ["uninstall", "--yes"]
"""

  def load(self, text):
    with tempfile.TemporaryDirectory() as tmp:
      path = Path(tmp) / "recipe.toml"
      path.write_text('[flavor]\nname = "t"\n' + text)
      return load(path)

  def test_a_package_and_its_suite_are_declarative(self):
    recipe = self.load('[[package]]\nname = "shibumi-shell"\n' + self.SUITE)
    self.assertFalse(recipe.code)
    self.assertEqual([p["name"] for p in recipe.packages], ["shibumi-shell"])
    self.assertEqual(recipe.suites[0]["install"], ["install", "--yes"])

  def test_a_suite_needs_its_package_in_the_recipe(self):
    with self.assertRaisesRegex(RecipeError, "not a \\[\\[package\\]\\]"):
      self.load(self.SUITE)

  def test_suite_steps_are_plain_arguments(self):
    with self.assertRaisesRegex(RecipeError, "plain arguments"):
      self.load('[[package]]\nname = "shibumi-shell"\n' + self.SUITE.replace('["install", "--yes"]', '["install; rm -rf ~"]'))

  def test_a_package_is_a_name_not_a_url_or_file(self):
    for name in ("https://example.com/x.pkg.tar.zst", "../x.pkg.tar.zst", "aur/x"):
      with self.assertRaisesRegex(RecipeError, "needs a package name"):
        self.load(f'[[package]]\nname = "{name}"\n')


class InstallPackagesTest(unittest.TestCase):
  def setUp(self):
    self.tmp = tempfile.TemporaryDirectory()
    root = Path(self.tmp.name)
    self.log = root / "pacman.log"
    bin_dir = root / "bin"
    bin_dir.mkdir()
    (bin_dir / "pacman").write_text(
        '#!/bin/bash\necho "$*" >> "$PACMAN_LOG"\n'
        'case $1 in\n'
        '  -Q|-Qq) [[ ! -f $PACMAN_LOG.$3.removed && ( -f $PACMAN_LOG.$3.added || $3 == present-pkg || " $INSTALLED " == *" $3 "* ) ]] ;;\n'
        '  -Qqe) [[ " $EXPLICIT " == *" $3 "* ]] ;;\n'
        '  -Qi) var="NEEDS_${3//-/_}"; d="DATE_${3//-/_}"\n'
        '       stamp=0; [[ ! -f $PACMAN_LOG.$3.added ]] || read -r stamp < "$PACMAN_LOG.$3.added"\n'
        '       printf "Name            : %s\\nRequired By     : %s\\nInstall Date    : %s\\n" "$3" "${!var:-None}" '
        '"${!d:-$(LC_ALL=C date -d "@$stamp" \'+%a %b %d %H:%M:%S %Y\')}" ;;\n'
        '  -Si) [[ $3 == repo-pkg ]] && printf "Repository      : omarchy\\nName            : repo-pkg\\n" || exit 1 ;;\n'
        '  -Rsp) shift 4; printf "%s\\n" "$@" $ORPHANS ;;\n'
        'esac\n')
    (bin_dir / "pacman").chmod(0o755)
    (bin_dir / "omarchy-pkg-add").write_text('#!/bin/bash\necho "add $*" >> "$PACMAN_LOG"\nfor n in "$@"; do echo "$EPOCHSECONDS" > "$PACMAN_LOG.$n.added"; done\n')
    (bin_dir / "omarchy-pkg-add").chmod(0o755)
    (bin_dir / "omarchy-pkg-drop").write_text('#!/bin/bash\necho "drop $*" >> "$PACMAN_LOG"\nfor n in "$@"; do touch "$PACMAN_LOG.$n.removed"; done\n')
    (bin_dir / "omarchy-pkg-drop").chmod(0o755)
    self.saved = dict(os.environ)
    os.environ.update({"PATH": f"{bin_dir}:{os.environ['PATH']}", "PACMAN_LOG": str(self.log)})
    from umami import system
    self.system = system
    self.suites = {}
    self.pacman_alpm_log = root / "alpm.log"
    self.patches = [mock.patch.object(system, "STATE", root), mock.patch.object(system, "PACKAGES", root / "packages.json"),
                    mock.patch.object(system, "DROPPED", root / "dropped.json"),
                    mock.patch.object(system, "PACMAN_LOG", self.pacman_alpm_log),
                    mock.patch.object(system, "suite_users", lambda: self.suites)]
    for patch in self.patches:
      patch.start()

  def tearDown(self):
    for patch in self.patches:
      patch.stop()
    os.environ.clear()
    os.environ.update(self.saved)
    self.tmp.cleanup()

  def installs(self):
    return [l for l in self.log.read_text().splitlines() if l.startswith("add ")] if self.log.exists() else []

  def test_installs_only_what_is_missing_from_a_repository(self):
    from umami.system import install_packages, installed_packages
    install_packages([{"name": "present-pkg"}, {"name": "repo-pkg"}], "server")
    self.assertEqual(self.installs(), ["add repo-pkg"])
    self.assertEqual(installed_packages(), {"repo-pkg": "server"})

  def test_removing_drops_what_flavors_installed_unless_something_else_needs_it(self):
    from umami.system import drop_packages, installed_packages, save_packages
    save_packages({"tool": "server", "lib": "server", "shared": "server", "gone": "zen"})
    os.environ.update({"INSTALLED": "tool lib shared", "NEEDS_lib": "tool", "NEEDS_shared": "tool other-app"})
    drop_packages(assume_yes=True)
    self.assertEqual([l for l in self.log.read_text().splitlines() if l.startswith("drop ")], ["drop lib tool"])
    self.assertEqual(installed_packages(), {"shared": "server"})

  def test_the_question_names_the_dependencies_that_go_with_them(self):
    from umami.system import drop_packages, save_packages
    save_packages({"tool": "server"})
    os.environ.update({"INSTALLED": "tool", "ORPHANS": "libtool-only"})
    with mock.patch("umami.system.confirm", return_value=False) as asked, \
         mock.patch("umami.ui.say") as said:
      drop_packages(assume_yes=False)
    asked.assert_called_once()
    self.assertIn("libtool-only", " ".join(str(c) for c in said.call_args_list))
    self.assertFalse(any(l.startswith("drop ") for l in self.log.read_text().splitlines()))

  def test_a_suite_a_user_still_has_keeps_its_package(self):
    from umami.system import drop_packages, installed_packages, save_packages
    save_packages({"shibumi-shell": "shibumi", "tool": "server"})
    os.environ.update({"INSTALLED": "shibumi-shell tool"})
    self.suites = {"shibumi-shell": ["alice"]}
    drop_packages(assume_yes=True)
    self.assertEqual([l for l in self.log.read_text().splitlines() if l.startswith("drop ")], ["drop tool"])
    self.assertEqual(installed_packages(), {"shibumi-shell": "shibumi"})

  def test_a_flavor_removes_only_apps_installed_on_their_own(self):
    from umami import system
    os.environ.update({"INSTALLED": "office game libdep", "EXPLICIT": "office game", "NEEDS_game": "launcher"})
    system.drop_stock(["office", "game", "libdep", "absent"], "server", assume_yes=True)
    self.assertEqual([l for l in self.log.read_text().splitlines() if l.startswith("drop ")], ["drop office"])
    self.assertEqual(system.dropped_packages(), {"office": "server"})

  def test_the_next_flavor_puts_back_what_it_keeps(self):
    from umami import system
    system.save_dropped({"office": "server", "game": "server"})
    os.environ.update({"INSTALLED": "", "EXPLICIT": ""})
    system.drop_stock(["game"], "other", assume_yes=True)
    self.assertEqual(self.installs(), ["add office"])
    self.assertEqual(system.dropped_packages(), {"game": "server"})

  def test_a_package_someone_else_installed_meanwhile_is_not_the_flavors(self):
    from umami.system import install_packages, installed_packages
    os.environ["DATE_repo_pkg"] = "Mon Jan 05 10:00:00 2026"
    install_packages([{"name": "repo-pkg"}], "server")
    self.assertEqual(installed_packages(), {})

  def test_a_package_reinstalled_since_is_kept(self):
    from umami.system import drop_packages, save_packages
    save_packages({"tool": {"flavor": "server", "installed": "Mon Jan 05 10:00:00 2026"}})
    os.environ.update({"INSTALLED": "tool", "DATE_tool": "Tue Feb 10 09:00:00 2026"})
    drop_packages(assume_yes=True)
    self.assertFalse(any(l.startswith("drop ") for l in self.log.read_text().splitlines()))

  def test_upgraded_package_is_dropped_while_removed_and_reinstalled_is_kept(self):
    self.system.save_packages({
        "upgraded-pkg": {"flavor": "server", "installed": "Mon Jan 05 10:00:00 2026"},
        "replaced-pkg": {"flavor": "server", "installed": "Mon Jan 05 10:00:00 2026"},
    })
    self.pacman_alpm_log.write_text(
        "[2026-02-10T09:00:00+0000] [ALPM] upgraded upgraded-pkg (1.0-1 -> 1.1-1)\n"
        "[2026-01-20T08:00:00+0000] [ALPM] removed replaced-pkg (1.0-1)\n"
        "[2026-02-10T09:00:00+0000] [ALPM] installed replaced-pkg (1.0-1)\n"
        "[2026-02-11T09:00:00+0000] [ALPM] reinstalled replaced-pkg (1.0-1)\n")
    os.environ.update({
        "INSTALLED": "upgraded-pkg replaced-pkg",
        "DATE_upgraded_pkg": "Tue Feb 10 09:00:00 2026",
        "DATE_replaced_pkg": "Tue Feb 10 09:00:00 2026",
    })
    self.system.drop_packages(assume_yes=True)
    self.assertEqual([l for l in self.log.read_text().splitlines() if l.startswith("drop ")], ["drop upgraded-pkg"])
    self.assertEqual(self.system.installed_packages(), {})

  def test_install_date_runs_in_utc_so_timezone_changes_do_not_break_tracking(self):
    os.environ["TZ"] = "America/Los_Angeles"
    self.system.install_packages([{"name": "repo-pkg"}], "server")
    self.assertEqual(self.system.installed_packages(), {"repo-pkg": "server"})
    recorded = self.system.package_record()["repo-pkg"]["installed"]
    epoch = Path(f"{self.log}.repo-pkg.added").read_text().strip()
    expected = subprocess.check_output(["date", "-u", "-d", f"@{epoch}", "+%a %b %d %H:%M:%S %Y"],
                                       text=True, env={**os.environ, "LC_ALL": "C"}).strip()
    self.assertEqual(recorded, expected)
    os.environ["TZ"] = "Asia/Tokyo"
    self.assertEqual(self.system.install_date("repo-pkg"), recorded)
    self.system.drop_packages(assume_yes=True)
    self.assertIn("drop repo-pkg", self.log.read_text().splitlines())

  def test_legacy_local_time_package_record_works_without_utc_flag(self):
    os.environ["TZ"] = "America/Los_Angeles"
    os.environ["INSTALLED"] = "legacy-pkg upgraded-legacy"
    os.environ["DATE_legacy_pkg"] = "Mon Jan 05 02:00:00 2026"
    os.environ["DATE_upgraded_legacy"] = "Tue Feb 10 09:00:00 2026"
    self.pacman_alpm_log.write_text("[2026-02-10T09:00:00+0000] [ALPM] upgraded upgraded-legacy (1.0 -> 1.1)\n")
    self.system.save_packages({
        "legacy-pkg": {"flavor": "server", "installed": "Mon Jan 05 02:00:00 2026"},
        "upgraded-legacy": {"flavor": "server", "installed": "Mon Feb 09 20:00:00 2026"},
    })
    self.system.drop_packages(assume_yes=True)
    drops = [l for l in self.log.read_text().splitlines() if l.startswith("drop ")]
    self.assertEqual(drops, ["drop legacy-pkg upgraded-legacy"])

  def test_confirmation_is_bound_to_the_reviewed_dependency_set(self):
    self.system.save_packages({"tool": "server"})
    os.environ["INSTALLED"] = "tool"
    with mock.patch.object(self.system, "removal_set", side_effect=[["tool"], ["tool", "other"]]), \
         mock.patch.object(self.system, "confirm", return_value=True), self.assertRaisesRegex(UmamiError, "changed"):
      self.system.drop_packages(assume_yes=False)
    self.assertFalse(any(line.startswith("drop ") for line in self.log.read_text().splitlines()))
    self.assertEqual(self.system.installed_packages(), {"tool": "server"})

  def test_interrupted_package_operation_only_reconciles_observed_results(self):
    self.system.save_dropped({"office": "server"})
    action = {"kind": "restore", "names": ["office"], "started": 1, "flavor": "server"}
    (self.system.STATE / "package-action.json").write_text(json.dumps(action))
    os.environ["INSTALLED"] = "office"
    with mock.patch.object(self.system, "require_root"), mock.patch.object(self.system, "REPORT", self.system.STATE / "report.json"):
      self.assertEqual(self.system.repair(dry_run=True), 0)
      self.assertEqual(self.system.dropped_packages(), {"office": "server"})
      self.assertEqual(self.system.repair(), 0)
    self.assertEqual(self.installs(), [])
    self.assertFalse(self.system.dropped_packages())

  def test_package_command_returning_zero_without_installing_is_reported(self):
    (Path(self.tmp.name) / "bin/omarchy-pkg-add").write_text("#!/bin/bash\nexit 0\n")
    with self.assertRaisesRegex(UmamiError, "Could not verify"): self.system.install_packages([{"name": "repo-pkg"}])
    self.assertEqual(self.system.installed_packages(), {})

  def test_a_package_in_no_repository_installs_nothing(self):
    from umami.system import install_packages
    with self.assertRaises(UmamiError):
      install_packages([{"name": "repo-pkg"}, {"name": "aur-pkg"}])
    self.assertEqual(self.installs(), [])


class SystemRecipeTest(PackageAndSuiteRecipeTest):
  def test_a_service_is_on_or_off_not_both(self):
    with self.assertRaisesRegex(RecipeError, "both enabled and disabled"):
      self.load('[system.services]\nenable = ["sshd"]\ndisable = ["sshd.service"]\n')

  def test_a_port_is_a_number_and_a_protocol(self):
    for rule in ("80", "80/tcp; reboot", "70000/tcp", "any", "61000:60000/udp"):
      with self.assertRaisesRegex(RecipeError, "firewall"):
        self.load(f'[system]\nfirewall = {{ allow = ["{rule}"] }}\n')
    self.assertEqual(self.load('[system]\nfirewall = { allow = ["60000:61000/udp"] }\n').system["firewall"],
                     {"allow": ["60000:61000/udp"]})

  def test_a_unit_is_a_name_not_a_command(self):
    with self.assertRaisesRegex(RecipeError, "unit names"):
      self.load('[system.services]\nenable = ["sshd; rm -rf /"]\n')


class SystemLifecycleTest(unittest.TestCase):
  def setUp(self):
    self.tmp = tempfile.TemporaryDirectory()
    self.root = Path(self.tmp.name)
    from umami import system
    self.system = system
    self.state = self.root / "state"
    self.stock = self.root / "stock"
    self.conf = self.root / "omarchy.conf"
    self.sudoers = self.root / "sudoers"
    self.etc = self.root / "etc-umami"
    self.proc = self.root / "proc"
    self.proc.mkdir()
    write(self.stock / "version", "4.5.0")
    write(self.stock / "default/hypr/omarchy.lua", 'require("default.hypr.software-rendering")\n')
    self.patches = [
        mock.patch.object(system, "STATE", self.state),
        mock.patch.dict(os.environ, {"GIT_CONFIG_SYSTEM": str(self.root / "gitconfig")}),
        mock.patch.object(system, "notify_sessions"),
        mock.patch.object(system, "TREE", self.state / "tree"),
        mock.patch.object(system, "REPORT", self.state / "report.json"),
        mock.patch.object(system, "PACKAGES", self.state / "packages.json"),
        mock.patch.object(system, "DROPPED", self.state / "dropped.json"),
        mock.patch.object(system, "SYSTEM", self.state / "system.json"),
        mock.patch.object(system, "REMOVED", self.state / "removed"),
        mock.patch.object(system, "RECIPE", self.etc / "recipe.toml"),
        mock.patch.object(system, "STOCK", self.stock),
        mock.patch.object(system, "OMARCHY_CONF", self.conf),
        mock.patch.object(system, "SUDOERS", self.sudoers),
        mock.patch.object(system, "PROC", self.proc),
        mock.patch.object(system, "require_root", lambda: None),
        mock.patch.object(system, "installed_versions", return_value={"omarchy": "4.5.0-1", "omarchy-settings": "4.5.0-1"}),
    ]
    for patch in self.patches:
      patch.start()

  def tearDown(self):
    for patch in self.patches:
      patch.stop()
    self.tmp.cleanup()

  def attempts(self):
    return json.loads((self.state / "operation.json").read_text())

  def prepare_old(self):
    write(self.system.RECIPE, '[flavor]\nname = "old"\n')
    write(self.system.TREE / "marker", "keep\n")
    write(self.system.REPORT, json.dumps({"flavor": "old", "status": "ok"}))
    write(self.conf, f'export OMARCHY_PATH="{self.system.TREE}"\n')
    write(self.sudoers, "previous\n")
    recipe_dir = self.root / "incoming"
    write(recipe_dir / "recipe.toml", '[flavor]\nname = "next"\n')
    return str(recipe_dir)

  def assert_old(self):
    self.assertEqual(load(self.system.RECIPE).name, "old")
    self.assertEqual((self.system.TREE / "marker").read_text(), "keep\n")
    self.assertEqual(json.loads(self.system.REPORT.read_text())["flavor"], "old")

  @contextlib.contextmanager
  def sandbox_switch(self):
    with mock.patch("os.chown"), mock.patch.object(self.system, "snapshot", return_value="created"), \
         mock.patch.object(self.system, "hypr_session", return_value=None), mock.patch.object(self.system, "install_packages"), \
         mock.patch.object(self.system, "apply_system", return_value=[]), mock.patch.object(self.system, "drop_stock"), \
         contextlib.redirect_stdout(io.StringIO()):
      yield

  def test_preflight_blocks_package_and_snapshot_side_effects(self):
    incoming = self.prepare_old()
    with (Path(incoming) / "recipe.toml").open("a") as out:
      out.write('code=true\n[[package]]\nname="extra"\n[[transform]]\ntype="file.remove"\nid="required"\npath="absent"\nrequired=true\n')
    with self.sandbox_switch():
      self.assertEqual(self.system.flavor(incoming), 2)
      self.system.snapshot.assert_not_called()
      self.system.install_packages.assert_not_called()
    self.assert_old()
    self.assertEqual(self.attempts()["report"]["blocking"], ["required"])
    for result in (self.system.status_data(), self.system._recovery_plan()):
      self.assertEqual(shlex.split(result["next"]), ["umami", "explain", incoming])

  def test_publication_failure_rolls_back_the_recipe_tree_and_report(self):
    incoming = self.prepare_old()
    publish = self.system.publish
    def crash(new):
      publish(new)
      raise OSError("power cut")
    with self.sandbox_switch(), mock.patch.object(self.system, "publish", crash):
      with self.assertRaisesRegex(UmamiError, "power cut"): self.system.flavor(incoming)
    self.assert_old()
    self.assertTrue(self.attempts()["rolled_back"])
    self.assertFalse((self.state / "recovery.json").exists())
    self.assertEqual(self.sudoers.read_text(), "previous\n")

  def test_enable_failure_restores_the_previous_config_even_without_exchange(self):
    incoming = self.prepare_old()
    conf = self.conf.read_bytes()
    real = self.system.enable
    def crash(**kw):
      real(**kw)
      raise OSError("enable interrupted")
    with self.sandbox_switch(), mock.patch.object(self.system, "enable", crash), mock.patch.object(self.system, "exchange", return_value=False):
      with self.assertRaisesRegex(UmamiError, "interrupted"): self.system.flavor(incoming)
    self.assert_old()
    self.assertEqual(self.conf.read_bytes(), conf)
    self.assertEqual(self.sudoers.read_text(), "previous\n")
    self.assertFalse(self.system._is_safe_directory())

  def test_switch_rechecks_the_base_and_publishes_one_verified_identity(self):
    incoming = self.prepare_old()
    with self.sandbox_switch():
      self.system.install_packages.side_effect = lambda *_: (self.stock / "version").write_text("4.6.1")
      self.assertEqual(self.system.flavor(incoming), 0)
      self.system.apply_system.assert_called_once()
    op = self.attempts()
    self.assertEqual(op["steps"]["revalidate"], "ok")
    self.assertEqual(op["status"], "ok")
    self.assertEqual(op["snapshot"], "created")
    self.assertEqual(op["session"], "next_login")
    report = json.loads(self.system.REPORT.read_text())
    self.assertEqual(report, json.loads((self.system.TREE / ".flavor/report.json").read_text()))
    self.assertEqual(report["operation_id"], op["id"])
    self.assertEqual(report["source_version"], "4.6.1")
    self.assertEqual(report["recipe"], str(self.system.RECIPE))
    self.assertFalse((self.state / "tree.old").exists())
    self.assertFalse((self.state / "recovery.json").exists())

  def test_hook_preserves_active_report_and_falls_back_before_notification(self):
    self.prepare_old()
    events = []
    def notify(title, body, urgency):
      events.append((title, urgency, self.system.configured_path()))
      raise PermissionError("notification unavailable")
    self.system.notify_sessions.side_effect = notify
    with mock.patch.object(self.system, "publish", side_effect=OSError("publication failed")), \
         contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
      self.assertEqual(self.system.recompose(hook=True), 0)
    self.assert_old()
    self.assertEqual(events, [("Flavor old could not be reapplied", "critical", str(self.stock))])
    self.assertEqual(self.attempts()["status"], "failed")
    self.assertIn("publication failed", self.attempts()["error"])

  def test_hook_success_notification_observes_the_new_tree_and_report(self):
    self.prepare_old()
    notified = []
    def notify(*args):
      notified.append((self.system.REPORT.read_bytes(), (self.system.TREE / ".flavor/report.json").read_bytes(), self.attempts()["status"]))
    self.system.notify_sessions.side_effect = notify
    self.assertEqual(self.system.recompose(hook=True), 0)
    report = self.system.REPORT.read_bytes()
    self.assertEqual(notified, [(report, report, "ok")])
    self.assertEqual(json.loads(report)["package"], "omarchy 4.5.0-1")

  def test_hook_does_not_wait_for_an_enclosing_package_transaction(self):
    import fcntl
    self.prepare_old()
    with (self.state / ".lock").open("w") as lock, contextlib.redirect_stderr(io.StringIO()):
      fcntl.flock(lock, fcntl.LOCK_EX)
      self.assertEqual(self.system.recompose(hook=True), 0)
    self.assertTrue((self.state / "pending-update").exists())
    self.assert_old()

  def test_independent_config_edit_stops_rollback_without_overwriting_it(self):
    incoming = self.prepare_old()
    def changed(**kw):
      self.conf.write_text("manual edit\n")
      raise OSError("busy")
    with self.sandbox_switch(), mock.patch.object(self.system, "enable", changed):
      with self.assertRaisesRegex(UmamiError, "changed independently"): self.system.flavor(incoming)
    self.assertEqual(self.conf.read_text(), "manual edit\n")
    self.assertTrue((self.state / "recovery.json").exists())
    self.assertTrue((self.state / "tree.old/marker").is_file())
    with self.assertRaisesRegex(UmamiError, "repair"): self.system.flavor(incoming)

  def test_flavor_rejects_symlink_escaping_recipe_directory(self):
    outside = self.root / "secret.txt"
    outside.write_text("secret\n")
    recipe_dir = self.root / "bad-flavor"
    write(recipe_dir / "recipe.toml", '[flavor]\nname = "bad"\n')
    os.symlink(outside, recipe_dir / "leak.txt")
    with mock.patch("os.chown"), self.assertRaisesRegex(UmamiError, "escapes"):
      self.system.flavor(str(recipe_dir))
    self.assertFalse(self.etc.with_name(self.etc.name + ".new").exists())

  def test_flavor_preserves_existing_state_when_composition_fails(self):
    old_recipe = '[flavor]\nname = "old"\n'
    write(self.system.RECIPE, old_recipe)
    write(self.system.TREE / "marker", "keep\n")
    old_report = {"flavor": "old", "status": "ok"}
    write(self.system.REPORT, json.dumps(old_report))
    old_conf = f'export OMARCHY_PATH="{self.system.TREE}"\nexport OMARCHY_PATH_TYPE="flavor"\n'
    write(self.conf, old_conf)

    bad = self.root / "failing-flavor"
    write(bad / "recipe.toml", """
          [flavor]
          name = "broken"
          code = true

          [[transform]]
          id = "must-exist"
          type = "file.remove"
          path = "default/hypr/missing.lua"
          required = true
        """)
    with mock.patch("os.chown"), mock.patch.object(self.system, "snapshot", lambda *_: None), \
         mock.patch.object(self.system, "hypr_session", lambda: None), contextlib.redirect_stdout(io.StringIO()):
      code = self.system.flavor(str(bad))
    self.assertEqual(code, 2)
    self.assertEqual(self.system.RECIPE.read_text(), old_recipe)
    self.assertTrue((self.system.TREE / "marker").is_file())
    self.assertEqual(json.loads(self.system.REPORT.read_text()), old_report)
    self.assertEqual(self.conf.read_text(), old_conf)
    self.assertFalse(self.etc.with_name(self.etc.name + ".new").exists())

  def test_failed_machine_phase_repair_reuses_the_approved_tree_without_reinstalling_packages(self):
    incoming = self.prepare_old()
    with self.sandbox_switch():
      self.system.apply_system.side_effect = UmamiError("machine busy")
      with self.assertRaisesRegex(UmamiError, "machine busy"): self.system.flavor(incoming)
      before = {p: p.read_bytes() for p in self.state.rglob("*") if p.is_file()}
      ident = self.attempts()["id"]
      self.assertEqual(self.system._recovery_plan()["action"], "resume")
      self.assertEqual(self.system.repair(dry_run=True), 0)
      self.assertEqual(before, {p: p.read_bytes() for p in self.state.rglob("*") if p.is_file()})
      self.system.apply_system.side_effect = None
      self.assertEqual(self.system.repair(), 0)
      self.system.install_packages.assert_called_once()
      self.system.snapshot.assert_called_once()
      self.assertEqual(self.attempts()["id"], ident)
      self.assertEqual(self.attempts()["status"], "ok")
      self.assertEqual(self.system.status_data()["user"]["status"], "pending")

  def test_repair_checks_the_recipe_base_tree_and_build_before_retry(self):
    incoming = self.prepare_old()
    with self.sandbox_switch():
      self.system.apply_system.side_effect = UmamiError("machine busy")
      with self.assertRaises(UmamiError): self.system.flavor(incoming)
      for file in (self.stock / "version", self.system.RECIPE, self.system.TREE / "version"):
        original = file.read_bytes()
        file.write_text("changed")
        self.assertEqual(self.system.repair(), 2)
        self.assertEqual(file.read_text(), "changed")
        file.write_bytes(original)
      with mock.patch.object(self.system.build, "identity", return_value={"version": "different"}):
        self.assertEqual(self.system.repair(), 2)
      self.system.apply_system.assert_called_once()

  def test_interrupted_cleanup_can_finish_once_the_published_inputs_are_verified(self):
    incoming = self.prepare_old()
    with self.sandbox_switch():
      with mock.patch.object(self.system.Publication, "discard", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
        self.system.flavor(incoming)
      import shutil
      shutil.rmtree(self.state / "tree.old")
      self.assertEqual(self.system._recovery_plan()["action"], "finish")
      path = self.system.TREE / "version"
      original = path.read_bytes()
      path.write_text("independent change")
      self.assertEqual(self.system.repair(), 2)
      self.assertTrue((self.state / "recovery.json").is_file())
      path.write_bytes(original)
      self.assertEqual(self.system.repair(), 0)
      self.assertFalse((self.state / "recovery.json").exists())
      self.assertEqual(self.system._recovery_plan()["action"], "resume")
      self.assertEqual(self.system.repair(), 0)
      self.assertEqual(self.attempts()["status"], "ok")

  def test_interrupted_swap_can_be_rolled_back_without_reapplying_the_recipe(self):
    incoming = str(Path(self.prepare_old()).rename(self.root / "proposed flavor"))
    with self.sandbox_switch(), mock.patch.object(self.system, "enable", side_effect=OSError("lost power")), \
         mock.patch.object(self.system, "_undo_publication", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
      self.system.flavor(incoming)
    self.assertEqual(load(self.system.RECIPE).name, "next")
    self.assertEqual(self.system._recovery_plan()["action"], "rollback")
    self.assertEqual(self.system.repair(dry_run=True), 0)
    self.assertTrue((self.state / "tree.old/marker").is_file())
    self.assertEqual(self.system.repair(), 0)
    self.assert_old()
    self.assertFalse((self.state / "recovery.json").exists())
    self.assertEqual(self.system._recovery_plan()["action"], "review")
    # After restoration the next step should preview the failed source, not cycle
    # between status and repair or inspect the restored recipe instead.
    for result in (self.system.status_data(), self.system._recovery_plan()):
      self.assertEqual(shlex.split(result["next"]), ["umami", "plan", incoming])

  def test_interrupted_upgrade_before_hook_reports_stale_tree_without_changing_it(self):
    incoming = self.prepare_old()
    with self.sandbox_switch():
      self.assertEqual(self.system.flavor(incoming), 0)
      self.assertEqual(self.system.status_data()["base_changes"], {})
      before = {p: p.read_bytes() for p in self.state.rglob("*") if p.is_file()}
      self.system.installed_versions.return_value = {"omarchy": "4.6.1-1", "omarchy-settings": "4.6.1-1"}
      out = io.StringIO()
      with contextlib.redirect_stdout(out): self.system.status(as_json=True, summary=True)
      data = json.loads(out.getvalue())
      self.assertEqual(data["last_attempt"], "ok")
      self.assertEqual(data["recovery"], ["base"])
      self.assertEqual(data["base_changes"]["package"], {"composed": "omarchy 4.5.0-1", "installed": "omarchy 4.6.1-1"})
      self.assertEqual(data["base_changes"]["settings"]["installed"], "omarchy-settings 4.6.1-1")
      self.assertEqual(data["next"], "umami repair --dry-run")
      out = io.StringIO()
      with contextlib.redirect_stdout(out): self.system.status()
      self.assertIn("Base mismatch", out.getvalue())
      self.assertNotIn("Everything applied.", out.getvalue())
      self.assertEqual(self.system._recovery_plan()["next"], "sudo umami recompose")
      self.assertEqual(self.system.repair(dry_run=True), 2)
      self.assertEqual(self.system.repair(), 2)
      self.assertEqual(before, {p: p.read_bytes() for p in self.state.rglob("*") if p.is_file()})
      self.assertEqual(self.system.recompose(hook=True), 0)
      self.assertEqual(self.system.status_data()["base_changes"], {})

  def test_settings_only_changes_unknown_versions_and_legacy_reports(self):
    base = {"package": "omarchy-dev 1", "settings": "omarchy-settings-dev 1"}
    self.system.installed_versions.return_value = {"omarchy-dev": "1", "omarchy-settings-dev": "2"}
    self.assertEqual(self.system._base_changes(base), {
        "settings": {"composed": "omarchy-settings-dev 1", "installed": "omarchy-settings-dev 2"}})
    self.assertEqual(self.system._base_changes({"package": "omarchy-dev 1"}), {})
    self.assertEqual(self.system._base_changes({}), {})
    self.system.installed_versions.return_value = None
    write(self.system.REPORT, json.dumps({**base, "flavor": "old", "status": "ok"}))
    self.assertIsNone(self.system.status_data()["base_changes"]["settings"]["installed"])
    self.assertEqual(self.system._recovery_plan()["next"], "pacman -Q omarchy omarchy-settings")

  def test_status_separates_activation_from_matching_session_confirmation_and_shows_locks(self):
    from umami import user
    incoming = self.prepare_old()
    with (Path(incoming) / "recipe.toml").open("a") as f: f.write('[locked]\ntheme = "Nord"\n')
    receipt = self.root / "session.json"
    with self.sandbox_switch(), mock.patch.object(user, "session_path", return_value=receipt):
      self.assertEqual(self.system.flavor(incoming), 0)
      receipt.write_text('{"operation_id":"previous","status":"ok"}')
      self.assertEqual(self.system.status_data()["user"]["status"], "pending")
      receipt.write_text(json.dumps({"operation_id": self.attempts()["id"], "status": "failed", "scope": "sync"}))
      data = self.system.status_data()
      self.assertEqual(data["user"]["status"], "failed")
      self.assertEqual(data["activation"]["status"], "ok")
      self.assertEqual(data["locks"], ["theme Nord"])
      self.assertEqual(data["next"], "umami user-sync")
      out = io.StringIO()
      with contextlib.redirect_stdout(out): self.system.status()
      self.assertIn("theme Nord", out.getvalue())
      self.assertNotIn("Everything applied.", out.getvalue())

  def test_disable_acquires_state_lock(self):
    entered = []
    real_lock = self.system.state_lock

    @contextlib.contextmanager
    def tracking_lock():
      entered.append(True)
      with real_lock():
        yield

    with mock.patch.object(self.system, "state_lock", tracking_lock), contextlib.redirect_stdout(io.StringIO()):
      self.assertEqual(self.system.disable(), 0)
    self.assertEqual(entered, [True])
    self.assertEqual(self.system.configured_path(), str(self.stock))

  def test_package_consent_never_authorizes_plugin_removal_and_failed_cleanup_is_recorded(self):
    self.prepare_old()
    with self.sandbox_switch(), mock.patch.object(self.system, "drop_packages") as drop, \
         mock.patch.object(self.system, "session_env", return_value={}), mock.patch.object(self.system, "_run_as") as run:
      self.system.hypr_session.return_value = ("tester", 1234, "fixture")
      run.return_value = subprocess.CompletedProcess([], 1)
      with self.assertRaisesRegex(UmamiError, "User cleanup failed"): self.system.remove(assume_yes=True)
      cmd = run.call_args.args[2]
      self.assertNotIn("--yes", cmd)
      self.assertIn("--remove", cmd)
      self.assertEqual(cmd[-1], self.attempts()["id"])
      self.assertEqual(self.attempts()["phase"], "user")
      self.assertEqual(self.attempts()["status"], "failed")
      drop.assert_not_called()
      self.assertEqual(self.system.configured_path(), str(self.stock))
      run.return_value = subprocess.CompletedProcess([], 0)
      self.assertEqual(self.system.remove(assume_yes=True), 0)
      drop.assert_called_once_with(True)
      self.assertEqual(self.attempts()["status"], "ok")

  def test_remove_resets_conf_and_cleans_metadata_even_if_drop_packages_fails(self):
    write(self.system.RECIPE, '[flavor]\nname = "old"\n')
    write(self.system.TREE / "marker", "x\n")
    write(self.system.REPORT, json.dumps({"flavor": "old", "status": "ok"}))
    write(self.conf, f'export OMARCHY_PATH="{self.system.TREE}"\nexport OMARCHY_PATH_TYPE="flavor"\n')
    with mock.patch.object(self.system, "snapshot", lambda *_: None), \
         mock.patch.object(self.system, "hypr_session", lambda: None), \
         mock.patch.object(self.system, "apply_system", lambda *_: []), \
         mock.patch.object(self.system, "reinstall", lambda *_: True), \
         mock.patch.object(self.system, "drop_packages", side_effect=UmamiError("removing pkg failed")), \
         contextlib.redirect_stdout(io.StringIO()):
      with self.assertRaisesRegex(UmamiError, "removing pkg failed"):
        self.system.remove(assume_yes=True)
    self.assertEqual(self.system.configured_path(), str(self.stock))
    self.assertFalse(self.system.RECIPE.exists())
    self.assertFalse(self.system.REPORT.exists())
    self.assertFalse(self.system.TREE.exists())

  def test_configured_path_handles_quotes_spaces_and_last_assignment(self):
    self.conf.write_text(
        '# export OMARCHY_PATH="/ignored"\n'
        "export OMARCHY_PATH='/opt/first path/'\n"
        'OMARCHY_PATH="/opt/my omarchy/" # trailing comment\n')
    self.assertEqual(self.system.configured_path(), "/opt/my omarchy")
    self.conf.write_text("export OMARCHY_PATH='/opt/single quoted path/'\n")
    self.assertEqual(self.system.configured_path(), "/opt/single quoted path")
    self.conf.unlink()
    self.assertEqual(self.system.configured_path(), str(self.stock))

  def test_suite_users_skips_symlinked_and_fifo_plugins_json(self):
    alice_home = self.root / "home/alice"
    mallory_home = self.root / "home/mallory"
    fifo_home = self.root / "home/fifo"
    write(alice_home / ".local/state/umami/plugins.json", json.dumps({"suite:shibumi": {"package": "shibumi-shell"}}))
    target = self.root / "outside.json"
    write(target, json.dumps({"suite:evil": {"package": "evil-pkg"}}))
    (mallory_home / ".local/state/umami").mkdir(parents=True)
    os.symlink(target, mallory_home / ".local/state/umami/plugins.json")
    (fifo_home / ".local/state/umami").mkdir(parents=True)
    os.mkfifo(fifo_home / ".local/state/umami/plugins.json")
    users = [
        types.SimpleNamespace(pw_name="alice", pw_uid=1000, pw_dir=str(alice_home)),
        types.SimpleNamespace(pw_name="mallory", pw_uid=1001, pw_dir=str(mallory_home)),
        types.SimpleNamespace(pw_name="fifo", pw_uid=1002, pw_dir=str(fifo_home)),
    ]
    with mock.patch("pwd.getpwall", return_value=users):
      self.assertEqual(self.system.suite_users(), {"shibumi-shell": ["alice"]})

  def test_session_env_decodes_ansi_c_and_keeps_raw_backslashes(self):
    fake_out = subprocess.CompletedProcess([], 0, stdout="EDITOR=$'omarchy-launch-editor --inline'\nX=a\\b\n", stderr="")
    pw = types.SimpleNamespace(pw_dir="/home/alice")
    with mock.patch("pwd.getpwuid", return_value=pw), mock.patch.object(self.system, "_run_as", return_value=fake_out):
      env = self.system.session_env("alice", 1000)
    self.assertEqual(env["EDITOR"], "omarchy-launch-editor --inline")
    self.assertEqual(env["X"], "a\\b")


if __name__ == "__main__":
  unittest.main()
