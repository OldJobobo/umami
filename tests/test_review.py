import contextlib
import io
import json
from unittest import mock

from tests.test_compose import Fixture, write
from umami import cli, review, system, ui
from umami.compose import Composer


class ReviewTest(Fixture):
  STALE = '[[transform]]\nid="old"\ntype="patch"\nfile="bin/omarchy-script"\nanchor="missing"\nreplace_with="other"\n'
  DIFF = '[[transform]]\nid="feature"\ntype="diff"\nsource="feature.diff"\n'
  PATCH = """\
    diff --git a/bin/omarchy-script b/bin/omarchy-script
    --- a/bin/omarchy-script
    +++ b/bin/omarchy-script
    @@ -1,2 +1,2 @@
     pids=()
    -wait
    +pause
  """
  def setUp(self):
    super().setUp()
    self.collection = self.dest.with_name("collection")
    self.recipe_dir = self.collection / "home"
    self.base = self.dest.with_name("baseline.json")

  def invoke(self, *args, text=False):
    buf = io.StringIO()
    flags = () if text else ("--json",)
    with contextlib.redirect_stdout(buf):
      code = cli.main([*args, "--source", str(self.source), *flags])
    return code, buf.getvalue() if text else json.loads(buf.getvalue())

  def check(self, *args, **kw):
    return self.invoke("check", "--all", "--collection", str(self.collection), *args, **kw)

  def explain(self, *args):
    return self.invoke("explain", "home", "--collection", str(self.collection), *args)[1]["explanations"][0]

  def test_stale_compatibility_fails_strict_even_with_no_transforms(self):
    self.recipe("")
    code, data = self.check("--strict", "--summary")
    self.assertEqual(code, 2)
    self.assertEqual(data["results"][0]["status"], "ok")
    self.assertIn({"id": "channel-unlink", "state": "stale", "kind": "builtin"}, data["results"][0]["issues"])
    code, full = self.check()
    self.assertEqual(code, 0)
    row = full["results"][0]
    self.assertIn("compatibility", system.update_notice(row)[1])
    self.assertIn("compatibility", ui.one_line(row))
    self.assertIn("compatibility", ui.verdict(row))
    self.assertEqual(self.invoke("compose", str(self.recipe_dir), "--out", str(self.dest), "--strict", "--summary")[0], 2)

  def test_reviewed_compact_baseline_does_not_hide_new_regressions(self):
    self.recipe("")
    _, data = self.check("--summary")
    write(self.base, json.dumps(data))
    args = ("--baseline", str(self.base), "--strict")
    self.assertEqual(self.check(*args)[0], 0)
    self.recipe(self.STALE)
    code, updated = self.check(*args)
    self.assertEqual(code, 2)
    self.assertEqual(updated["results"][0]["new"], [{"id": "old", "state": "stale", "required": False}])
    write(self.base, json.dumps(updated))
    self.assertEqual(self.check(*args)[0], 0)
    self.recipe("")
    code, next_check = self.check(*args, "--summary")
    self.assertEqual(code, 0)
    self.assertEqual(next_check["results"][0]["resolved"][0]["id"], "old")
    self.assertIn("cleared old", self.check(*args, text=True)[1])

  def test_required_failures_are_never_waived_by_baseline(self):
    self.recipe(self.STALE + "required=true\n")
    code, data = self.check()
    self.assertEqual(code, 2)
    write(self.base, json.dumps(data))
    self.assertEqual(self.check("--baseline", str(self.base), "--strict")[0], 2)

  def test_removed_flavor_fails_strict_and_broken_recipe_does_not_stop_collection(self):
    self.recipe("")
    other = self.collection / "another/recipe.toml"
    write(other, '[flavor]\nname="another"\n')
    _, data = self.check()
    write(self.base, json.dumps(data))
    other.unlink()
    self.assertEqual(self.check("--strict", "--baseline", str(self.base))[0], 2)
    write(other, '[flavor]\nname="another"\nrequried=true\n')
    code, data = self.check("--summary")
    self.assertEqual(code, 1)
    self.assertIn("requried", data["results"][0]["error"])
    self.assertEqual(data["results"][1]["status"], "ok")
    write(self.base, json.dumps(data))
    self.assertEqual(self.check("--baseline", str(self.base))[0], 1)

  def test_one_index_and_one_inventory_for_batch_without_shared_writes(self):
    self.recipe(self.STALE.replace("missing", "wait"))
    write(self.collection / "two/recipe.toml", (self.recipe_dir / "recipe.toml").read_text())
    with mock.patch.object(review, "SourceIndex", wraps=review.SourceIndex) as index, mock.patch.object(review, "inventory", return_value=None) as inv:
      code, data = self.check()
    self.assertEqual(code, 0)
    index.assert_called_once()
    inv.assert_called_once()
    self.assertEqual(data["results"][0]["files"], data["results"][1]["files"])
    self.assertIn("wait", (self.source / "bin/omarchy-script").read_text())

  def test_full_and_summary_distinguish_present_missing_and_unverified_removals(self):
    self.recipe('[[package]]\nname="a"\n[[package]]\nname="b"\n[[package]]\nname="d"\nremove=true\n')
    args = ("plan", str(self.recipe_dir))
    _, remote = self.invoke(*args, "--summary")
    self.assertNotIn("missing", remote)
    self.assertIn("installed_packages", remote["unverified"])
    with mock.patch.object(review, "inventory", return_value={"a": "1", "d": "1"}):
      _, full = self.invoke(*args)
      _, brief = self.invoke(*args, "--summary")
      _, text = self.invoke(*args, text=True)
    self.assertEqual(full["package_plan"]["present"], ["a"])
    self.assertEqual(full["package_plan"]["missing"], ["b"])
    self.assertIn("missing (1)", text)
    self.assertEqual(brief["declared"]["packages"], 2)
    self.assertEqual(brief["missing"], 1)
    self.assertEqual(brief["drop_candidates"], 1)
    self.assertIn("removal_dependencies", brief["unverified"])
    self.assertIn("removal_consent", brief["unverified"])

  def test_exact_reverse_patch_is_only_evidence_and_never_applied(self):
    self.recipe(self.DIFF)
    write(self.recipe_dir / "feature.diff", self.PATCH)
    write(self.source / "bin/omarchy-script", "pids=()\npause\n")
    detail = self.explain("feature")
    self.assertEqual(detail["evidence"]["kind"], "reverse_patch")
    self.assertEqual(detail["status"], "stale")
    self.assertEqual((self.source / "bin/omarchy-script").read_text(), "pids=()\npause\n")
    write(self.source / "bin/omarchy-script", "pids=()\nother\n")
    self.assertNotIn("evidence", self.explain())

  def test_author_literal_check_requires_real_evidence(self):
    self.recipe(self.STALE + 'satisfied_if={file="bin/omarchy-script",contains="pids=()"}\n')
    proof = self.explain()["evidence"]
    self.assertEqual(proof, {"kind": "literal", "file": "bin/omarchy-script", "contains": "pids=()"})
    write(self.source / "bin/omarchy-script", "elsewhere")
    self.assertNotIn("evidence", self.explain())

  def test_trial_must_preserve_other_changes_in_target_recipe(self):
    self.recipe(self.DIFF)
    write(self.recipe_dir / "feature.diff", self.PATCH.replace("wait", "missing"))
    other = self.collection / "other"
    write(other / "recipe.toml", '[flavor]\nname="other"\ncode=true\n' + self.DIFF)
    write(other / "feature.diff", self.PATCH)
    self.assertEqual(self.explain()["candidate"]["flavor"], "other")
    self.recipe(self.DIFF + self.STALE.replace("missing", "wait"))
    self.assertNotIn("candidate", self.explain("feature"))
    self.assertIn("missing", (self.recipe_dir / "feature.diff").read_text())

  def test_fallback_selection_changes_are_visible(self):
    self.recipe(self.DIFF.replace('source="feature.diff"', 'sources=["first.diff", "second.diff"]'))
    write(self.recipe_dir / "first.diff", self.PATCH)
    write(self.recipe_dir / "second.diff", self.PATCH.replace("wait", "wait2"))
    _, data = self.check("--summary")
    write(self.base, json.dumps(data))
    write(self.source / "bin/omarchy-script", "pids=()\nwait2\n")
    row = self.check("--baseline", str(self.base))[1]["results"][0]
    self.assertEqual(row["match_changes"]["feature"], {"before": "first.diff", "after": "second.diff"})

  def test_active_comparison_includes_changes_to_keys_and_plugin_pins(self):
    before = {"flavor": "one", "pins": {"a": "1"}, "system": {"boot": "console"}, "defaults": {"theme": "old"}, "plugins": ["a"]}
    after = {"pins": {"a": "2"}, "system": {}, "defaults": {"theme": "new"}, "plugins": ["a", "b"]}
    diff = review.active_changes(after, before)
    self.assertEqual(diff["plugins"]["added"], ["b"])
    self.assertEqual(diff["pins"]["a"]["before"], "1")
    self.assertEqual(diff["defaults"]["theme"]["after"], "new")
    self.assertIsNone(diff["system"]["boot"]["after"])

  def test_unverified_runtime_check_is_independent_of_strict_issues(self):
    self.recipe('[[transform]]\nid="dim"\ntype="lua.set"\npath="general.dim_unfocused"\nvalue=true\n')
    with mock.patch.object(Composer, "BUILTIN_PATCHES", []):
      code, data = self.check("--strict", "--summary")
    self.assertEqual(code, 0)
    self.assertEqual(data["results"][0]["runtime"], ["dim"])
    self.assertIn("hyprland", data["results"][0]["unverified"])
