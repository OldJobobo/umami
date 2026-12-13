import json
from tests.test_compose import Fixture, write
from umami import jsonedit, preview
from umami.recipe import RecipeError


class EntryTest(Fixture):
  MENU = '''{
    // preserve the URL and condition
    "setup": {"label":"Setup", "when":"echo /* keep */",},
    "setup.default": {"label":"Defaults", "action":"open https://example.org/a,}"},
    /* don't remove */
  }
  '''
  ENTRY = '''type = "menu.add"
before = "setup.default"
entries = { "setup.tools" = { label="Tools", action="run-tool" } }
'''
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
    write(self.source / jsonedit.MENU, self.MENU)
    write(self.recipe_dir / "works.diff", self.PATCH)
    write(self.source / "names.json", '{"other": 1}\n')

  def test_declarative_flavors_cannot_change_actions(self):
    for edit in [self.ENTRY, 'type="json.add"\nfile="names.json"\nentries={ test=true }']:
      with self.subTest(edit=edit), self.assertRaisesRegex(RecipeError, "code = true"):
        self.recipe('[[transform]]\nid="entry"\n' + edit, code=False)

  def test_insert_preserves_comments_strings_trailing_commas_and_key_order(self):
    report, _ = self.compose('[[transform]]\nid="entry"\n' + self.ENTRY)
    self.assertEqual(report["status"], "ok")
    text = (self.dest / jsonedit.MENU).read_text()
    for s in ["// preserve", "/* don't remove */", "echo /* keep */", "https://example.org/a,}"]: self.assertIn(s, text)
    self.assertEqual(list(jsonedit._parse(text, True)[0]), ["setup", "setup.tools", "setup.default"])

  def test_empty_objects_after_keys_and_literal_dots(self):
    data = {"type": "json.add", "file": "names.json", "entries": {"feature.on": {"label": "On"}}}
    self.assertEqual(json.loads(jsonedit.insert("{}", data)), data["entries"])
    obj = json.loads(jsonedit.insert('{"a":1,"b":2}', {**data, "after": "a"}))
    self.assertEqual(list(obj), ["a", "feature.on", "b"])
    self.assertEqual(obj["feature.on"]["label"], "On")
    self.assertRaises(ValueError, jsonedit.insert, '{"a":1,"a":2}', data)
    self.assertRaises(ValueError, jsonedit.insert, '{"a":1,}', data)

  def test_missing_parent_or_anchor_and_duplicate_key_do_not_overwrite_upstream(self):
    original = (self.source / jsonedit.MENU).read_text()
    for entry in (self.ENTRY.replace("setup.tools", "unknown.tools"), self.ENTRY.replace("setup.default", "gone"),
                  self.ENTRY.replace("setup.tools", "setup.default")):
      with self.subTest(entry=entry):
        with self.assertRaises(jsonedit.Outdated):
          jsonedit.insert(original, self.recipe('[[transform]]\nid="entry"\n' + entry).transforms[0].options | {"type": "menu.add"})

  def test_combined_change_is_skipped_if_an_entry_conflicts(self):
    report, _ = self.compose('[[transform]]\nid="test"\ntype="diff"\nsource="works.diff"\n[[transform.edits]]\n' + self.ENTRY +
                             '[[transform.edits]]\ntype="json.add"\nfile="names.json"\nentries={other="new"}\n')
    self.assertEqual(report["transforms"][0]["status"], "stale")
    for name in ("bin/omarchy-script", "names.json", jsonedit.MENU):
      self.assertEqual((self.source / name).read_bytes(), (self.dest / name).read_bytes())

  def test_variant_edits_and_fallback_match_in_full_and_selective_plans(self):
    write(self.recipe_dir / "old.diff", self.PATCH)
    recipe = self.recipe('[[transform]]\nid="test"\ntype="diff"\nsources=["old.diff","works.diff"]\n'
                         '[[transform.edits]]\nfor_source="old.diff"\n' + self.ENTRY.replace("setup.default", "missing") +
                         '[[transform.edits]]\nfor_source="works.diff"\n' + self.ENTRY +
                         '[[transform.edits]]\ntype="json.add"\nfile="names.json"\nentries={ label="new" }\n')
    index = preview.SourceIndex(self.source)
    self.assertIsNotNone(index.select(recipe))
    a = preview.plan_tree(recipe, index, self.dest, diff=True)
    b = preview.plan_tree(recipe, index, self.dest.with_name("full"), full=True, diff=True)
    for r in (a, b): r.pop("composed_at")
    self.assertEqual(a, b)
    self.assertEqual(a["transforms"][0]["matched"], "works.diff")
    self.assertEqual(set(a["transforms"][0]["changed"]), {jsonedit.MENU, "names.json", "bin/omarchy-script"})

  def test_typos_bad_entries_and_unmatched_variant_are_rejected(self):
    for opts in [self.ENTRY.replace("action", "actoin"), self.ENTRY.replace("label", "name"),
                 self.ENTRY + 'after="x"\n', self.ENTRY + 'for_source="wrong"\n',
                 'type="json.add"\nfile="../x.json"\nentries={label="x"}\n', 'type="json.add"\nfile="names.json"\nentries={k=inf}\n']:
      with self.subTest(opts=opts), self.assertRaises(RecipeError):
        self.recipe('[[transform]]\nid="test"\ntype="diff"\nsource="works.diff"\n[[transform.edits]]\n' + opts)

  def test_structured_key_conflicts_across_groups(self):
    write(self.recipe_dir.parent / "shared/tools/recipe.toml", '[[transform]]\nid="shared"\n' + self.ENTRY)
    with self.assertRaisesRegex(RecipeError, "conflicts"):
      self.recipe('include=["tools"]\n[[transform]]\nid="local"\n' + self.ENTRY)
