import contextlib
import io
import shutil
from unittest import mock

from tests.test_compose import Fixture, write
from umami import cli, preview, system
from umami.compose import Composer
from umami.recipe import RecipeError, UmamiError, load


class SharedTest(Fixture):
  ADD = '[[transform]]\nid="readme"\ntype="file.add"\nsource="text"\npath="notes/readme"\n'
  SET = '[[transform]]\nid="animation"\ntype="lua.set"\npath="animations.enabled"\nvalue=false\n'
  BIND = '[[transform]]\nid="unbind"\ntype="bind.remove"\nkeys="SUPER+ALT+X"\n'
  PIN = '[[plugin]]\nid="acme.test"\nrepo="org/test"\ncommit="' + "a" * 40 + '"\n'

  def setUp(self):
    super().setUp()
    self.group = self.recipe_dir.parent / "shared" / "workspace"
    self.manifest = self.group / "recipe.toml"
    self.include = 'include=["workspace"]\n'
    write(self.manifest, self.ADD)
    write(self.group / "text", "from group\n")
    write(self.recipe_dir / "text", "local\n")

  def test_consumer_controls_code_including_when_shared(self):
    with self.assertRaisesRegex(RecipeError, "code = true"):
      self.recipe(self.include, code=False)
    with self.assertRaisesRegex(RecipeError, "unknown field 'flavor'"):
      write(self.manifest, '[flavor]\ncode=true\n' + self.ADD)
      self.recipe(self.include, code=False)

  def test_uses_group_sources_before_local_edits_in_both_paths(self):
    recipe = self.recipe(self.include + '[[transform]]\nid="extra"\ntype="patch"\nfile="notes/readme"\nanchor="group"\nreplace_with="group and local"')
    index = preview.SourceIndex(self.source)
    fast = preview.plan_tree(recipe, index, self.dest, diff=True)
    full = preview.plan_tree(recipe, index, self.dest.with_name("full"), full=True, diff=True)
    for report in (fast, full): report.pop("composed_at")
    self.assertEqual(fast, full)
    self.assertEqual([t["origin"] for t in fast["transforms"]], ["shared/workspace/recipe.toml", "recipe.toml"])
    self.assertIn("from group and local", fast["diff"])
    self.assertEqual(load(self.dest / ".flavor/recipe.toml", collection=False).transforms, recipe.transforms)

  def test_multiple_groups_preserve_order_and_relative_names(self):
    write(self.group.with_name("other") / "recipe.toml", self.ADD.replace("readme", "other"))
    write(self.group.with_name("other") / "text", "different\n")
    report, _ = self.compose('include=["workspace","other"]')
    self.assertEqual(report["status"], "ok")
    self.assertEqual([r["id"] for r in report["transforms"]], ["readme", "other"])
    self.assertEqual((self.dest / "notes/other").read_text(), "different\n")
    self.assertEqual((self.dest / "notes/readme").read_text(), "from group\n")

  def test_conflicts_must_be_resolved(self):
    for original, consumer, error in [
        (self.ADD, self.ADD, "duplicate id"),
        (self.SET, self.SET.replace("animation\"", "second\""), "conflicts"),
        (self.BIND, self.BIND.replace("unbind", "un").replace("SUPER+ALT", "alt + super"), "conflicts"),
        (self.PIN, self.PIN.replace("a" * 40, "b" * 40), "already pinned"),
    ]:
      with self.subTest(error=error), self.assertRaisesRegex(RecipeError, error):
        write(self.manifest, original)
        self.recipe(self.include + consumer)

  def test_explicit_exclusion_keeps_only_selected_changes_and_pin(self):
    write(self.manifest, self.SET + self.PIN + self.ADD)
    recipe = self.recipe(self.include + 'exclude=["workspace:animation", "workspace:plugin:acme.test", "workspace:readme"]\n'
                         + self.SET.replace("false", "true") + self.PIN.replace("a" * 40, "b" * 40), code=False)
    self.assertEqual(len(recipe.transforms), 1)
    self.assertEqual(recipe.transforms[0].origin, "recipe.toml")
    self.assertIs(recipe.transforms[0].get("value"), True)
    self.assertEqual(recipe.plugins[0]["commit"], "b" * 40)
    self.assertEqual(recipe.plugin_origins, {"acme.test": "recipe.toml"})

  def test_bad_groups_fail_at_load(self):
    for body in ['include=["../workspace"]', 'include=true', 'include=["workspace","workspace"]',
                 'include=["other"]', self.include + 'exclude=["workspace:typo"]']:
      with self.subTest(body=body), self.assertRaises(RecipeError): self.recipe(body)
    self.group.rename(self.group.with_name("renamed"))
    self.group.symlink_to("renamed")
    with self.assertRaisesRegex(RecipeError, "linked group"): self.recipe(self.include)

  def test_group_links_cannot_reach_the_flavor(self):
    (self.group / "text").unlink()
    (self.group / "text").symlink_to(self.recipe_dir / "text")
    report, _ = self.compose(self.include)
    self.assertEqual(report["transforms"][0]["status"], "failed")
    with self.assertRaisesRegex(UmamiError, "escapes"):
      system.export(str(self.recipe_dir), self.dest.with_name("exported"))

  def test_export_and_machine_staging_survive_collection_removal(self):
    self.recipe(self.include)
    write(self.group.with_name("other") / "recipe.toml", self.SET)
    write(self.group / ".git/config", "unrelated")
    staged, exported = self.dest.with_name("config"), self.dest.with_name("exported")
    with mock.patch("os.chown"): system._stage_recipe_dir(self.recipe_dir, staged)
    with contextlib.redirect_stdout(io.StringIO()):
      self.assertEqual(cli.main(["export", str(self.recipe_dir), "--out", str(exported)]), 0)
    shutil.rmtree(self.group.parent)
    shutil.rmtree(self.recipe_dir)
    for folder in (staged, exported):
      recipe = load(folder / "recipe.toml", collection=False)
      self.assertFalse((folder / "shared/other").exists())
      self.assertFalse((folder / "shared/workspace/.git").exists())
      target = folder.with_name(folder.name + "-tree")
      self.assertEqual(Composer(recipe, self.source, target).run()["status"], "ok")
      self.assertEqual((target / "notes/readme").read_text(), "from group\n")

  def test_incomplete_export_never_replaces_or_leaves_a_target(self):
    self.recipe(self.include)
    (self.group / "text").unlink()
    for target in (self.dest, self.recipe_dir / "output", self.group / "output", self.source):
      with self.subTest(target=target), self.assertRaises(UmamiError): system.export(str(self.recipe_dir), target)
    self.assertFalse(self.dest.exists())
    self.assertEqual((self.source / "version").read_text(), "4.5.0")
