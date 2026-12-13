import contextlib
import hashlib
import io
import json
import stat
import unittest
from unittest import mock

from tests.test_compose import Fixture, write
from umami import cli, preview, system
from umami.compose import Composer
from umami.recipe import RecipeError


def inventory(root):
  def identity(path): return (stat.S_IMODE(path.stat().st_mode), hashlib.sha256(path.read_bytes()).hexdigest())
  return {name: identity(root / name) for name in preview.files(root)}


class PreviewTest(Fixture):
  def compare(self, body, fast=True, code=True):
    recipe = self.recipe(body, code)
    original = inventory(self.source)
    index = preview.SourceIndex(self.source)
    selection = index.select(recipe)
    self.assertEqual(bool(selection), fast)
    full = self.dest.with_name("full")
    expected = Composer(recipe, self.source, full).run()
    actual = Composer(recipe, self.source, self.dest, selection=selection).run()
    for report in (expected, actual): report.pop("composed_at")
    self.assertEqual(expected, actual)
    baseline, selected = preview.changed_files(self.source, full), preview.changed_files(self.source, self.dest, selection)
    self.assertEqual(selected, baseline)
    diff = preview.unified(self.source, self.dest, selected)
    self.assertEqual(diff, preview.unified(self.source, full, baseline))
    projected = {k: v for k, v in original.items() if selection and k not in selection.selected}
    projected.update(inventory(self.dest))
    self.assertEqual(projected, inventory(full))
    self.assertEqual(original, inventory(self.source))
    index.verify()
    return selected, diff

  def test_mode_only_and_new_binary_files_are_reported(self):
    write(self.recipe_dir / "same", (self.source / "bin/omarchy-script").read_text())
    (self.recipe_dir / "icon").write_bytes(b"\x00\x01")
    files, diff = self.compare("""
      [[transform]]
      id = "mode"
      type = "file.add"
      source = "same"
      path = "bin/omarchy-script"
      mode = "0644"
      [[transform]]
      id = "image"
      type = "file.add"
      source = "icon"
      path = "icons/new"
    """)
    self.assertIn("bin/omarchy-script", files["changed"])
    self.assertIn("old mode 100755\nnew mode 100644", diff)
    self.assertIn("Binary files", diff)

  def test_cancelled_changes_are_absent_and_deletions_show_content(self):
    files, diff = self.compare("""
      [[transform]]
      id="first"
      type="patch"
      file="bin/omarchy-script"
      anchor="wait"
      replace_with="pause"
      [[transform]]
      id="second"
      type="patch"
      file="bin/omarchy-script"
      anchor="pause"
      replace_with="wait"
      [[transform]]
      id="remove"
      type="file.remove"
      path="bin/omarchy-hello"
    """)
    self.assertNotIn("bin/omarchy-script", files["changed"])
    self.assertIn("bin/omarchy-hello", files["removed"])
    self.assertIn("+++ /dev/null", diff)
    self.assertIn('-echo "hello $*"', diff)
    self.assertTrue((self.source / "bin/omarchy-hello").is_symlink())

  def test_diff_fallback_and_hypr_scan_are_identical(self):
    write(self.recipe_dir / "first.diff", """
      diff --git a/version b/version
      --- a/version
      +++ b/version
      @@ -1 +1 @@
      -elsewhere
      +new
    """)
    write(self.recipe_dir / "second.diff", """
      diff --git a/default/hypr/bindings/applications.lua b/default/hypr/bindings/applications.lua
      --- a/default/hypr/bindings/applications.lua
      +++ b/default/hypr/bindings/applications.lua
      @@ -1 +1 @@
      -o.bind("SUPER + RETURN", "Terminal", o.launch_terminal())
      +o.bind("SUPER + X", "Terminal", o.launch_terminal())
    """)
    self.compare("""
      [[transform]]
      id="before"
      type="lua.set"
      path="general.gaps_out"
      value=1
      [[transform]]
      id="patch"
      type="diff"
      sources=["first.diff","second.diff"]
      [[transform]]
      id="after"
      type="bind.remove"
      keys="SUPER + X"
      required=true
    """)

  def test_directory_removal_falls_back_and_lists_descendants(self):
    files, _ = self.compare('[[transform]]\nid="dir"\ntype="file.remove"\npath="shell/plugins"', fast=False)
    self.assertEqual(len(files["removed"]), 2)

  def test_rename_falls_back_and_captures_both_paths(self):
    write(self.recipe_dir / "rename.diff", """
      diff --git a/bin/omarchy-script b/bin/omarchy-other
      similarity index 100%
      rename from bin/omarchy-script
      rename to bin/omarchy-other
    """)
    files, _ = self.compare('[[transform]]\nid="rename"\ntype="diff"\nsource="rename.diff"', fast=False)
    self.assertIn("bin/omarchy-script", files["removed"])
    self.assertIn("bin/omarchy-other", files["added"])

  def test_plugin_reference_scan_uses_the_full_tree(self):
    self.compare('[[transform]]\nid="rm"\ntype="shell.plugins.remove"\nids=["omarchy.weather"]', fast=False)

  def test_wrapping_a_symlink_uses_a_private_copy(self):
    original = (self.outside / "omarchy-hello").read_bytes()
    files, _ = self.compare('[[transform]]\nid="wrap"\ntype="command.wrap"\ncommand="omarchy-hello"\nafter="true"')
    self.assertIn("bin/.flavor/omarchy-hello", files["added"])
    self.assertEqual((self.outside / "omarchy-hello").read_bytes(), original)

  def test_direct_read_indexes_are_reused_without_mutating_or_copying_defaults(self):
    recipe = self.recipe('[[transform]]\nid="gaps"\ntype="lua.set"\npath="general.gaps_out"\nvalue=4')
    index = preview.SourceIndex(self.source)
    with mock.patch.object(preview.lua, "scan_hypr", wraps=preview.lua.scan_hypr) as scan:
      for name in ("first", "second"):
        dest = self.dest / name
        report = preview.plan_tree(recipe, index, dest)
        self.assertFalse((dest / "default/hypr/looknfeel.lua").exists())
        self.assertEqual(report["transforms"][0]["warnings"], [])
      scan.assert_called_once()

  def test_active_comparison_uses_stock_for_the_input_and_active_for_the_diff(self):
    recipe = self.recipe("")
    active = self.dest.with_name("active")
    Composer(recipe, self.source, active).run()
    (active / "bin/omarchy-script").write_text("my old setting\n")
    write(active / ".git/config", "local")
    report = preview.plan_tree(recipe, preview.SourceIndex(self.source), self.dest, against=active, diff=True)
    self.assertEqual(report["files"], {"added": [], "removed": [], "changed": ["bin/omarchy-script"]})
    self.assertIn("--- active/bin/omarchy-script", report["diff"])
    self.assertIn("-my old setting", report["diff"])
    self.assertIn("+pids=()", report["diff"])

  def test_cached_reads_are_invalidated_if_the_stock_tree_changes(self):
    index = preview.SourceIndex(self.source)
    recipe = self.recipe('[[transform]]\nid="gaps"\ntype="lua.set"\npath="general.gaps_out"\nvalue=4')
    selection = index.select(recipe)
    self.assertNotIn("bin/omarchy-hello", selection.selected)
    selection.stage(self.source, self.dest)
    write(self.source / "default/hypr/later.lua", "changed")
    with self.assertRaisesRegex(RecipeError, "changed"): index.verify()

  def test_each_consumer_has_isolated_writable_inputs(self):
    index = preview.SourceIndex(self.source)
    recipe = self.recipe('[[transform]]\nid="rm"\ntype="file.remove"\npath="version"')
    selection = index.select(recipe)
    Composer(recipe, self.source, self.dest, selection=selection).run()
    self.assertFalse((self.dest / "version").exists())
    other = self.dest.with_name("other")
    index.select(self.recipe("")).stage(self.source, other)
    self.assertEqual((other / "version").read_text(), "4.5.0")

  def test_keep_always_contains_the_unrelated_files_and_name_lookup_ignores_cwd(self):
    path = self.recipe("", code=False).path
    unrelated = self.source / "unrelated"
    write(unrelated, "not part of the preview")
    decoy = self.dest / self.recipe_dir.name / "recipe.toml"
    write(decoy, '[flavor]\nname="decoy"')
    with contextlib.chdir(self.dest), mock.patch.object(system, "flavor_dirs", return_value=[self.recipe_dir.parent]):
      self.assertEqual(system.find_flavor(self.recipe_dir.name), self.recipe_dir)
      self.assertEqual(system.find_flavor("./recipe"), decoy.parent)
      out = io.StringIO()
      with contextlib.redirect_stdout(out):
        self.assertEqual(cli.main(["plan", self.recipe_dir.name, "--source", str(self.source), "--json", "--keep", "keep"]), 0)
      self.assertEqual(json.loads(out.getvalue())["recipe"], str(path))
      self.assertEqual((self.dest / "keep/unrelated").read_text(), unrelated.read_text())


if __name__ == "__main__":
  unittest.main()
