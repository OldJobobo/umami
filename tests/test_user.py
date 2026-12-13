import contextlib
import errno
import io
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

if __package__ in (None, ""):
  sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from umami import user
from umami.recipe import RecipeError, load

FAKES = {
    "omarchy-plugin-validate": 'echo "validate $*" >> "$FAKE_LOG"; ! grep -q invalid "$1/manifest.json"',
    "omarchy-plugin-enable": 'echo "enable $*" >> "$FAKE_LOG"',
    "omarchy-plugin-list": 'echo "[{\\"id\\": \\"acme.dock\\"}]"',
    "omarchy-shell": 'echo "shell $*" >> "$FAKE_LOG"',
    "omarchy-notification-send": 'echo "notify $*" >> "$FAKE_LOG"',
    "omarchy-theme-set": 'echo "theme $*" >> "$FAKE_LOG"; echo "$*" > "$FAKE_LOG.theme"',
    "omarchy-theme-current": 'cat "$FAKE_LOG.theme" 2>/dev/null || echo Unknown',
    "omarchy-theme-bg-set": 'echo "bg $*" >> "$FAKE_LOG"; echo "$1" > "$FAKE_LOG.bg"',
    "omarchy-theme-bg-current": 'cat "$FAKE_LOG.bg" 2>/dev/null || echo "/orig/wall.jpg"',
    "omarchy-shell-config": (
        'commit() {\n'
        f'  "{sys.executable}" -c \'import json, os, sys; from pathlib import Path; '
        'p = Path(os.environ["HOME"]) / ".config/omarchy/shell.json"; '
        'p.parent.mkdir(parents=True, exist_ok=True); '
        'd = json.loads(p.read_text()) if p.is_file() else {}; '
        'd["idle"] = {**d.get("idle", {}), **json.loads(sys.argv[1])}; '
        'p.write_text(json.dumps(d))\' "$4"\n'
        '}'
    ),
    "omarchy-bar": 'echo "bar $*" >> "$FAKE_LOG"; [[ $2 != *gone* ]] || { echo "omarchy-bar: could not find widget $2" >&2; exit 1; }',
    "omarchy-plugin-remove": 'echo "remove $*" >> "$FAKE_LOG"; rm -rf "$HOME/.config/omarchy/plugins/$1"',
    "omarchy-plugin-disable": 'echo "disable $*" >> "$FAKE_LOG"; [[ $1 != *missing* ]] || { echo "plugin \'$1\' is not known" >&2; exit 1; }',
    "omarchy-git-url-check": 'echo "urlcheck $*" >> "$FAKE_LOG"; [[ $1 != *evil* ]]',
    "omarchy-launch-floating-terminal-with-presentation": 'echo "review $*" >> "$FAKE_LOG"',
    "omarchy-powerprofiles-list": 'printf "power-saver\\nbalanced\\n"',
    "omarchy-powerprofiles-set": 'echo "profile $*" >> "$FAKE_LOG"',
    "omarchy-font-set": 'echo "font $*" >> "$FAKE_LOG"; echo "$*" > "$FAKE_LOG.font"',
    "omarchy-font-current": 'cat "$FAKE_LOG.font" 2>/dev/null || echo "JetBrainsMono Nerd Font"',
    "omarchy-webapp-install": 'echo "webapp $*" >> "$FAKE_LOG"; mkdir -p "$HOME/.local/share/applications"; '
                              'printf "[Desktop Entry]\\nName=%s\\n" "$1" > "$HOME/.local/share/applications/$1.desktop"',
    "omarchy-webapp-remove": 'echo "webapp-remove $*" >> "$FAKE_LOG"; rm -f "$HOME/.local/share/applications/$1.desktop"',
    "xdg-mime": 'd="$FAKE_LOG.mime"; mkdir -p "$d"; '
                'if [[ $1 == query ]]; then cat "$d/${3//\\//_}" 2>/dev/null; else echo "$2" > "$d/${3//\\//_}"; fi',
}

_module = {}


def review_log(path):
  # The terminal is launched asynchronously. Wait for the fake launcher to log its command.
  deadline = time.monotonic() + 5
  while "review " not in (log := path.read_text()) and time.monotonic() < deadline:
    time.sleep(0.02)
  return log


def setUpModule():
  _module["home"] = tempfile.TemporaryDirectory()
  _module["env"] = dict(os.environ)
  os.environ["HOME"] = _module["home"].name
  for key in [k for k in os.environ if k.startswith("XDG_")]:
    os.environ.pop(key)
  _module["patch"] = mock.patch.object(user, "INSTALLED_RECIPE", Path(_module["home"].name) / "no-flavor.toml")
  _module["patch"].start()
  _module["tree"] = mock.patch.object(user, "TREE_RECIPE", Path(_module["home"].name) / "no-tree.toml")
  _module["tree"].start()
  _module["state"] = mock.patch.object(user, "TREE", Path(_module["home"].name) / "tree")
  _module["state"].start()


def tearDownModule():
  _module["state"].stop()
  _module["tree"].stop()
  _module["patch"].stop()
  os.environ.clear()
  os.environ.update(_module["env"])
  _module["home"].cleanup()


def git(repo, *args):
  return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


class UserLayerTest(unittest.TestCase):
  def setUp(self):
    self.tmp = tempfile.TemporaryDirectory()
    root = Path(self.tmp.name)
    self.home = root / "home"
    self.home.mkdir()
    self.log = root / "calls.log"
    self.log.touch()
    fakes = root / "bin"
    fakes.mkdir()
    for name, body in FAKES.items():
      (fakes / name).write_text("#!/bin/bash\n" + body + "\n")
      (fakes / name).chmod(0o755)
    self.saved_env = dict(os.environ)
    os.environ.update({"HOME": str(self.home), "PATH": f"{fakes}:{os.environ['PATH']}", "FAKE_LOG": str(self.log),
                       "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"})
    for key in [k for k in os.environ if k.startswith("XDG_")]:
      os.environ.pop(key, None)

    self.repo = root / "acme-dock"
    self.repo.mkdir()
    git(self.repo, "init", "-q", "-b", "main")
    git(self.repo, "config", "user.email", "t@example.invalid")
    git(self.repo, "config", "user.name", "t")
    self.write_manifest("acme.dock", "1")
    self.first = git(self.repo, "rev-parse", "HEAD")
    self.write_manifest("acme.dock", "2")
    self.second = git(self.repo, "rev-parse", "HEAD")
    self.recipe_dir = root / "recipe"

  def tearDown(self):
    os.environ.clear()
    os.environ.update(self.saved_env)
    self.tmp.cleanup()

  def write_manifest(self, pid, version, extra=""):
    (self.repo / "manifest.json").write_text(json.dumps({"id": pid, "version": version, "note": extra}))
    git(self.repo, "add", "-A")
    git(self.repo, "commit", "-q", "-m", f"v{version}")

  def recipe(self, commit, section='section = "right"'):
    self.recipe_dir.mkdir(exist_ok=True)
    path = self.recipe_dir / "recipe.toml"
    path.write_text(textwrap.dedent(f"""
            [flavor]
            name = "test"

            [[plugin]]
            id = "acme.dock"
            repo = "{self.repo}"
            commit = "{commit}"
            {section}
        """))
    return path

  def sync(self, commit, **kwargs):
    kwargs.setdefault("assume_yes", True)
    return user.sync(self.recipe(commit), shell_timeout=1, **kwargs)

  @property
  def installed(self):
    return self.home / ".config/omarchy/plugins/acme.dock"

  def test_installs_the_pinned_commit_and_enables_it_once(self):
    self.assertEqual(self.sync(self.first), 0)
    self.assertEqual(json.loads((self.installed / "manifest.json").read_text())["version"], "1")
    self.assertEqual(git(self.installed, "rev-parse", "HEAD"), self.first)
    calls = self.log.read_text()
    self.assertIn("validate", calls)
    self.assertIn("enable acme.dock --section right", calls)
    self.log.write_text("")
    self.assertEqual(self.sync(self.first), 0)
    self.assertNotIn("enable", self.log.read_text())

  def test_a_plugins_setup_runs_once_and_its_teardown_before_removal(self):
    scripts = self.repo / "scripts"
    scripts.mkdir()
    for name in ("enable", "disable"):
      (scripts / name).write_text(f'#!/bin/bash\necho "{name} ran" >> "$FAKE_LOG"\n')
      (scripts / name).chmod(0o755)
    git(self.repo, "add", "-A")
    git(self.repo, "commit", "-q", "-m", "scripts")
    commit = git(self.repo, "rev-parse", "HEAD")
    recipe = self.recipe(commit, 'section = "right"\nsetup = "scripts/enable"\nteardown = "scripts/disable"')
    self.assertEqual(user.sync(recipe, shell_timeout=1, assume_yes=True), 0)
    self.assertEqual(self.log.read_text().count("enable ran"), 1)
    user.sync(recipe, shell_timeout=1, assume_yes=True)
    self.assertEqual(self.log.read_text().count("enable ran"), 1)
    with contextlib.redirect_stdout(io.StringIO()):
      user.remove(assume_yes=True)
    calls = self.log.read_text()
    self.assertLess(calls.index("disable ran"), calls.index("remove acme.dock"))

  def test_a_new_pin_updates_without_re_enabling(self):
    self.sync(self.first)
    self.log.write_text("")
    self.assertEqual(self.sync(self.second), 0)
    self.assertEqual(json.loads((self.installed / "manifest.json").read_text())["version"], "2")
    self.assertNotIn("enable", self.log.read_text())

  def test_unfinished_enable_retries_without_refetch_or_later_reenable(self):
    with mock.patch.object(user, "wait_for_shell", return_value=False):
      self.assertEqual(self.sync(self.first), 1)
    self.assertEqual(user.load_state()["acme.dock"]["pending_shell"], "enable")
    self.log.write_text("")
    with mock.patch.object(user, "fetch", side_effect=AssertionError):
      self.assertEqual(self.sync(self.first, assume_yes=False), 0)
      self.assertEqual(self.sync(self.first, assume_yes=False), 0)
    self.assertEqual(self.log.read_text().count("enable acme.dock"), 1)
    self.assertNotIn("pending_shell", user.load_state()["acme.dock"])

  def test_update_retries_a_failed_rescan_without_replacing_or_enabling(self):
    self.assertEqual(self.sync(self.first), 0)
    real = user.run_shell_call
    def broken(cmd):
      return subprocess.CompletedProcess(cmd, 1, "", "busy") if "rescanPlugins" in cmd else real(cmd)
    with mock.patch.object(user, "run_shell_call", broken):
      self.assertEqual(self.sync(self.second), 1)
    self.assertEqual(user.load_state()["acme.dock"]["pending_shell"], "rescan")
    self.log.write_text("")
    with mock.patch.object(user, "fetch", side_effect=AssertionError): self.assertEqual(self.sync(self.second), 0)
    self.assertIn("rescanPlugins", self.log.read_text())
    self.assertNotIn("enable", self.log.read_text())

  def test_missing_setup_fails_and_is_pending_until_it_succeeds(self):
    path = self.recipe(self.first, 'setup = "setup"')
    self.assertEqual(user.sync(path, assume_yes=True), 1)
    self.assertEqual(user.load_state()["acme.dock"]["pending_setup"], "setup")
    with mock.patch.object(user, "_plugin_script", return_value=Path("/usr/bin/true")):
      self.assertEqual(user.sync(path), 0)
    self.assertNotIn("pending_setup", user.load_state()["acme.dock"])
    self.assertTrue(user.load_state()["acme.dock"]["setup_done"])
    self.assertEqual(self.log.read_text().count("enable acme.dock"), 1)

  def test_install_interrupted_before_final_record_is_reconciled_by_identity(self):
    original = user.save_state
    def crash(state):
      if "checkout" in state["acme.dock"]: raise KeyboardInterrupt()
      original(state)
    with mock.patch.object(user, "save_state", crash), self.assertRaises(KeyboardInterrupt):
      self.sync(self.first)
    self.assertIn("installing", user.load_state()["acme.dock"])
    with mock.patch.object(user, "fetch", side_effect=AssertionError): self.assertEqual(self.sync(self.first), 0)
    self.assertNotIn("installing", user.load_state()["acme.dock"])
    self.assertEqual(self.log.read_text().count("enable acme.dock"), 1)

  def test_managed_with_local_edits_is_never_overwritten_or_removed(self):
    self.sync(self.first)
    personal = self.installed / "mine"
    personal.write_text("my notes")
    (self.installed / ".git/info/exclude").write_text("mine\n")
    self.log.write_text("")
    self.assertEqual(self.sync(self.second), 0)
    self.assertEqual(user.remove(assume_yes=True), 0)
    self.assertEqual(personal.read_text(), "my notes")
    self.assertEqual(self.log.read_text(), "")

  def test_changes_during_download_and_replaced_directories_are_preserved(self):
    self.sync(self.first)
    original = user.fetch
    def edited(plugin):
      (self.installed / "manifest.json").write_text("personal")
      return original(plugin)
    with mock.patch.object(user, "fetch", edited):
      self.assertEqual(self.sync(self.second), 1)
    self.assertEqual((self.installed / "manifest.json").read_text(), "personal")
    other = self.installed.with_name("other")
    self.installed.rename(other)
    self.installed.symlink_to(other)
    self.assertEqual(self.sync(self.second), 0)
    self.assertEqual(user.remove(assume_yes=True), 0)
    self.assertTrue(self.installed.is_symlink())

  def test_updating_cannot_silently_change_the_repository(self):
    self.sync(self.first)
    path = self.recipe(self.second)
    path.write_text(path.read_text().replace(str(self.repo), str(self.repo) + "-different"))
    with mock.patch.object(user, "fetch", side_effect=AssertionError):
      self.assertEqual(user.sync(path, assume_yes=True), 1)
    self.assertEqual(git(self.installed, "rev-parse", "HEAD"), self.first)

  def test_missing_teardown_preserves_plugin_and_reports_failure(self):
    self.sync(self.first)
    state = user.load_state()
    state["acme.dock"]["teardown"] = "does-not-exist"
    user.save_state(state)
    self.assertEqual(user.remove(assume_yes=True), 1)
    self.assertTrue(self.installed.exists())
    self.assertEqual(user.load_state(), state)

  def test_dry_run_legacy_state_does_not_even_create_a_lock_or_migrate_files(self):
    directory = user.defaults_file().parent
    directory.mkdir(parents=True)
    before = b'{"test":{"theme":"Osaka","before_theme":"Nord"}}'
    user.defaults_file().write_bytes(before)
    Path(str(self.log) + ".theme").write_text("Osaka")
    self.assertEqual(user.sync(self.theme_recipe("New"), dry_run=True), 0)
    out = io.StringIO()
    with contextlib.redirect_stdout(out): self.assertEqual(user.remove(dry_run=True), 0)
    self.assertIn("would restore theme Nord", out.getvalue())
    self.assertEqual(list(directory.iterdir()), [user.defaults_file()])
    self.assertEqual(user.defaults_file().read_bytes(), before)

  def test_partial_bar_apply_and_retry_preserve_exact_undo(self):
    path = self.write_recipe(self.BAR)
    fake = Path(self.tmp.name) / "bin/omarchy-bar"
    fake.write_text("#!/bin/bash\nexit 1\n")
    self.assertEqual(user.sync(path), 1)
    first = ["omarchy-plugin-disable", "omarchy.menu"]
    self.assertEqual([entry["commands"] for entry in user.load_undo()], [[first]])
    self.assertEqual(user.load_applied()["test"]["bar_done"], [user.command_key(first)])
    fake.write_text("#!/bin/bash\n" + FAKES["omarchy-bar"] + "\n")
    self.assertEqual(user.sync(path), 0)
    self.assertEqual(len(user.load_undo()), 4)
    self.assertEqual(self.log.read_text().count("disable omarchy.menu"), 1)

  def test_skipped_bar_entries_have_no_undo(self):
    path = self.write_recipe('[flavor]\nname = "test"\n[defaults.bar]\nremove = ["omarchy.missing"]\n')
    self.assertEqual(user.sync(path), 0)
    self.assertEqual(user.load_undo(), [])

  def test_failed_settings_and_restores_are_reflected_in_exit_codes(self):
    path = self.settings_recipe('[defaults]\nfont = "Custom"\n')
    with mock.patch.object(user, "set_setting", side_effect=user.PluginError("busy")):
      self.assertEqual(user.sync(path), 1)
    self.assertEqual(user.sync(path), 0)
    with mock.patch.object(user, "set_setting", side_effect=user.PluginError("busy")):
      self.assertEqual(user.remove(), 1)
      self.assertTrue(user.load_undo())
    self.assertEqual(user.remove(), 0)
    self.assertEqual(user.load_undo(), [])

  def test_refresh_does_not_claim_success_for_an_unfinished_switch(self):
    with mock.patch.object(user, "run", return_value=subprocess.CompletedProcess([], 0, "", "")), \
         mock.patch.object(user, "_notify") as notify, mock.patch.object(user, "wait_for_shell", return_value=False), \
         mock.patch.object(user, "sync") as sync:
      self.assertEqual(user.refresh(), 1)
      sync.assert_not_called()
      self.assertIn("unavailable", notify.call_args.args[0])
      with mock.patch.object(user, "wait_for_shell", return_value=True):
        sync.return_value = 1
        self.assertEqual(user.refresh(), 1)
        self.assertIn("incomplete", notify.call_args.args[0])

  def test_session_records_pending_then_confirmed_and_rejects_a_late_refresh(self):
    recipe = self.recipe(self.first)
    report = recipe.with_name("report.json")
    report.write_text('{"operation_id":"a"}')
    with mock.patch.object(user, "TREE_RECIPE", recipe), mock.patch.object(user, "open_review") as review:
      out = io.StringIO()
      with contextlib.redirect_stdout(out): self.assertEqual(user.sync(as_json=True), 0)
      review.assert_not_called()
      self.assertEqual(json.loads(out.getvalue())["status"], "pending")
      self.assertEqual(json.loads(user.session_path().read_text())["status"], "pending")
      self.assertEqual(user.sync(assume_yes=True), 0)
      receipt = json.loads(user.session_path().read_text())
      self.assertEqual((receipt["status"], receipt["operation_id"]), ("ok", "a"))
      self.assertEqual(user.session_path().stat().st_mode & 0o777, 0o600)
      report.write_text('{"operation_id":"b"}')
      with mock.patch.object(user, "run") as run, self.assertRaisesRegex(user.UmamiError, "changed"):
        user.refresh(operation="a")
      run.assert_not_called()
      self.assertEqual(json.loads(user.session_path().read_text()), receipt)

  def test_refresh_failure_survives_an_unrelated_successful_user_sync(self):
    recipe = self.settings_recipe("")
    recipe.with_name("report.json").write_text('{"operation_id":"same"}')
    with mock.patch.object(user, "TREE_RECIPE", recipe), mock.patch.object(user, "_notify"):
      with mock.patch.object(user, "run", return_value=subprocess.CompletedProcess([], 1, "", "busy")):
        self.assertEqual(user.refresh(), 1)
      self.assertEqual(user.sync(), 0)
      self.assertEqual(json.loads(user.session_path().read_text())["refresh"], "failed")
      with mock.patch.object(user, "run", return_value=subprocess.CompletedProcess([], 0, "", "")), mock.patch.object(user, "wait_for_shell", return_value=True):
        self.assertEqual(user.refresh(), 0)
      self.assertEqual(json.loads(user.session_path().read_text())["refresh"], "ok")

  def test_removal_stops_a_late_refresh_and_is_confirmed_on_stock_login(self):
    recipe = self.settings_recipe("")
    recipe.with_name("report.json").write_text('{"operation_id":"before"}')
    machine = recipe.parent / "machine"
    machine.mkdir()
    (machine / "activation.json").write_text('{"id":"after","action":"remove","steps":{"stock":"ok"}}')
    with mock.patch.object(user, "TREE_RECIPE", recipe), mock.patch.object(user, "TREE", machine / "tree"), \
         mock.patch.dict(os.environ, {"OMARCHY_PATH": "/usr/share/omarchy"}):
      with self.assertRaisesRegex(user.UmamiError, "changed"): user.refresh(operation="before")
      self.assertEqual(user.login(), 0)
      receipt = json.loads(user.session_path().read_text())
      self.assertEqual((receipt["operation_id"], receipt["status"]), ("after", "ok"))
      with self.assertRaisesRegex(user.UmamiError, "out of date"): user.remove(everything=True, operation="before")

  def test_json_failure_comes_from_setup_outcome_and_a_preview_never_confirms_it(self):
    recipe = self.recipe(self.first, 'setup = "missing"')
    recipe.with_name("report.json").write_text('{"operation_id":"broken"}')
    with mock.patch.object(user, "TREE_RECIPE", recipe):
      out = io.StringIO()
      with contextlib.redirect_stdout(out): self.assertEqual(user.sync(assume_yes=True, as_json=True), 1)
      self.assertEqual(json.loads(out.getvalue())["issues"][0]["action"], "acme.dock")
      receipt = user.session_path().read_bytes()
      self.assertEqual(json.loads(receipt)["status"], "failed")
      self.assertEqual(user.sync(dry_run=True), 0)
      self.assertEqual(user.session_path().read_bytes(), receipt)

  def test_a_plugin_the_user_removed_stays_removed(self):
    self.sync(self.first)
    subprocess.run(["rm", "-rf", str(self.installed)], check=True)
    self.assertEqual(self.sync(self.second), 0)
    self.assertFalse(self.installed.exists())

  def test_a_plugin_the_user_installed_is_left_alone(self):
    self.installed.mkdir(parents=True)
    (self.installed / "manifest.json").write_text('{"id": "acme.dock", "version": "mine"}')
    self.assertEqual(self.sync(self.first), 0)
    self.assertEqual(json.loads((self.installed / "manifest.json").read_text())["version"], "mine")

  def test_a_manifest_with_another_id_is_refused(self):
    self.write_manifest("evil.dock", "3")
    self.assertEqual(self.sync(git(self.repo, "rev-parse", "HEAD")), 1)
    self.assertFalse(self.installed.exists())

  def test_a_plugin_omarchy_will_not_validate_is_refused(self):
    self.write_manifest("acme.dock", "4", extra="invalid")
    self.assertEqual(self.sync(git(self.repo, "rev-parse", "HEAD")), 1)
    self.assertFalse(self.installed.exists())

  def test_a_commit_not_in_the_repository_is_refused(self):
    self.assertEqual(self.sync("0" * 40), 1)
    self.assertFalse(self.installed.exists())
    self.assertEqual(list((self.home / ".cache/umami").iterdir()), [])

  def test_dry_run_changes_nothing(self):
    self.assertEqual(self.sync(self.first, dry_run=True), 0)
    self.assertFalse(self.installed.exists())
    self.assertFalse(user.state_file().exists())

  def theme_recipe(self, theme):
    self.recipe_dir.mkdir(exist_ok=True)
    path = self.recipe_dir / "recipe.toml"
    path.write_text(f'[flavor]\nname = "test"\n\n[defaults]\ntheme = "{theme}"\n')
    return path

  def test_removing_puts_the_theme_back_unless_you_changed_it(self):
    (Path(str(self.log) + ".theme")).write_text("Nord\n")
    self.assertEqual(user.sync(self.theme_recipe("Vantablack"), shell_timeout=1), 0)
    with contextlib.redirect_stdout(io.StringIO()):
      user.remove()
    self.assertEqual(Path(str(self.log) + ".theme").read_text().strip(), "Nord")

    self.assertEqual(user.sync(self.theme_recipe("Vantablack"), shell_timeout=1), 0)
    (Path(str(self.log) + ".theme")).write_text("Gruvbox\n")
    with contextlib.redirect_stdout(io.StringIO()):
      user.remove()
    self.assertEqual(Path(str(self.log) + ".theme").read_text().strip(), "Gruvbox")

  def test_a_dry_run_removal_changes_nothing(self):
    (Path(str(self.log) + ".theme")).write_text("Nord\n")
    self.assertEqual(user.sync(self.theme_recipe("Vantablack"), shell_timeout=1), 0)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
      user.remove(dry_run=True)
    self.assertIn("would restore theme Nord", out.getvalue())
    self.assertEqual(Path(str(self.log) + ".theme").read_text().strip(), "Vantablack")
    self.assertTrue(user.defaults_file().exists())

  def settings_recipe(self, body):
    self.recipe_dir.mkdir(exist_ok=True)
    path = self.recipe_dir / "recipe.toml"
    path.write_text('[flavor]\nname = "test"\n\n' + body)
    return path

  def font(self):
    return Path(str(self.log) + ".font").read_text().strip()

  def test_a_default_font_is_set_once_and_put_back_unless_you_changed_it(self):
    recipe = self.settings_recipe('[defaults]\nfont = "Iosevka"\n')
    user.sync(recipe, shell_timeout=1)
    self.assertEqual(self.font(), "Iosevka")
    Path(str(self.log) + ".font").write_text("Hack\n")
    user.sync(recipe, shell_timeout=1)
    self.assertEqual(self.font(), "Hack")
    with contextlib.redirect_stdout(io.StringIO()):
      user.remove()
    self.assertEqual(self.font(), "Hack")

    Path(str(self.log) + ".font").write_text("Hack\n")
    user.sync(self.settings_recipe('[defaults]\nfont = "Iosevka"\n'), shell_timeout=1)
    with contextlib.redirect_stdout(io.StringIO()):
      user.remove()
    self.assertEqual(self.font(), "Hack")

  def test_a_profile_the_machine_lacks_is_skipped_once(self):
    recipe = self.settings_recipe('[defaults]\npower_profile = "performance"\n')
    self.assertEqual(user.sync(recipe, shell_timeout=1), 0)
    user.sync(recipe, shell_timeout=1)
    self.assertNotIn("profile", self.log.read_text())

  def test_a_locked_font_comes_back_at_every_login(self):
    recipe = self.settings_recipe('[locked]\nfont = "Iosevka"\n')
    user.sync(recipe, shell_timeout=1)
    Path(str(self.log) + ".font").write_text("Hack\n")
    user.sync(recipe, shell_timeout=1)
    self.assertEqual(self.font(), "Iosevka")

  def test_each_change_is_undone_in_turn_across_flavors(self):
    theme = Path(str(self.log) + ".theme")
    theme.write_text("Nord\n")
    user.sync(self.theme_recipe("Vantablack"), shell_timeout=1)
    user.sync(self.write_recipe('[flavor]\nname = "b"\n\n[defaults]\ntheme = "Gruvbox"\n'), shell_timeout=1)
    user.sync(self.write_recipe('[flavor]\nname = "test"\n\n[defaults]\ntheme = "Vantablack"\n\n'
                                '[defaults.bar]\nset = [{ id = "omarchy.clock", key = "format", value = "HH:mm" }]\n'),
              shell_timeout=1)
    with contextlib.redirect_stdout(io.StringIO()):
      user.remove()
    self.assertEqual(theme.read_text().strip(), "Nord")

  def test_a_locked_theme_is_put_back_on_removal(self):
    theme = Path(str(self.log) + ".theme")
    theme.write_text("Nord\n")
    user.sync(self.write_recipe('[flavor]\nname = "company"\n\n[locked]\ntheme = "Tokyo Night"\n'))
    user.sync(self.write_recipe('[flavor]\nname = "company"\n\n[locked]\ntheme = "Tokyo Night"\n'))
    with contextlib.redirect_stdout(io.StringIO()):
      user.remove()
    self.assertEqual(theme.read_text().strip(), "Nord")

  def test_a_failed_theme_restore_preserves_the_whole_chain_for_retry(self):
    theme = Path(str(self.log) + ".theme")
    theme.write_text("Nord")
    self.assertEqual(user.sync(self.theme_recipe("A")), 0)
    self.assertEqual(user.sync(self.write_recipe('[flavor]\nname = "b"\n[defaults]\ntheme = "B"')), 0)
    with mock.patch.object(user, "_set_theme", side_effect=user.PluginError("busy")):
      self.assertEqual(user.remove(), 1)
    self.assertEqual(len(user.load_undo()), 2)
    self.assertEqual(user.remove(), 0)
    self.assertEqual(theme.read_text().strip(), "Nord")

  def test_removing_a_flavor_preserves_a_user_edited_launcher(self):
    path = self.settings_recipe('[defaults.apps]\nwebapps = [{ name = "Chat", url = "https://example.test", icon = "test.png" }]')
    self.assertEqual(user.sync(path), 0)
    launcher = self.home / ".local/share/applications/Chat.desktop"
    launcher.write_text("my own launcher")
    self.assertEqual(user.remove(), 0)
    self.assertEqual(launcher.read_text(), "my own launcher")

  def test_an_unreadable_ownership_file_cannot_be_silently_overwritten(self):
    user.state_file().parent.mkdir(parents=True)
    user.state_file().write_text("{")
    with self.assertRaises(user.UmamiError): self.sync(self.first)
    self.assertEqual(user.state_file().read_text(), "{")
    self.assertFalse(self.installed.exists())

  def test_what_opens_a_file_type_is_set_and_put_back(self):
    share = Path(self.tmp.name) / "share"
    (share / "applications").mkdir(parents=True)
    (share / "applications/org.gnome.Papers.desktop").write_text("[Desktop Entry]\nName=Papers\n")
    os.environ["XDG_DATA_DIRS"] = str(share)
    mime = Path(str(self.log) + ".mime")
    mime.mkdir()
    (mime / "application_pdf").write_text("firefox.desktop\n")
    user.sync(self.settings_recipe('[defaults.apps.open]\n"application/pdf" = "org.gnome.Papers.desktop"\n'
                                   '"image/png" = "not-installed.desktop"\n'), shell_timeout=1)
    self.assertEqual((mime / "application_pdf").read_text().strip(), "org.gnome.Papers.desktop")
    self.assertFalse((mime / "image_png").exists())
    with contextlib.redirect_stdout(io.StringIO()):
      user.remove()
    self.assertEqual((mime / "application_pdf").read_text().strip(), "firefox.desktop")

  def test_login_puts_things_back_only_once_the_flavor_is_gone(self):
    os.environ.pop("OMARCHY_PATH", None)
    theme = Path(str(self.log) + ".theme")
    theme.write_text("Nord\n")
    user.sync(self.theme_recipe("Vantablack"), shell_timeout=1)
    installed = Path(self.tmp.name) / "etc-umami/recipe.toml"
    installed.parent.mkdir()
    installed.write_text('[flavor]\nname = "test"\n')
    with mock.patch.object(user, "INSTALLED_RECIPE", installed), contextlib.redirect_stdout(io.StringIO()):
      user.login()
      self.assertEqual(theme.read_text().strip(), "Vantablack")
      installed.unlink()
      user.login()
    self.assertEqual(theme.read_text().strip(), "Nord")
    self.log.write_text("")
    with contextlib.redirect_stdout(io.StringIO()):
      user.login()
    self.assertNotIn("theme", self.log.read_text())

  def test_a_late_review_leaves_a_flavor_installed_since_alone(self):
    self.sync(self.first)
    (Path(str(self.log) + ".theme")).write_text("Nord\n")
    installed = self.write_recipe(self.recipe(self.first).read_text().replace('name = "test"', 'name = "next"'))
    user.sync(installed, shell_timeout=1, assume_yes=True)
    with mock.patch.object(user, "INSTALLED_RECIPE", installed), contextlib.redirect_stdout(io.StringIO()):
      user.remove(assume_yes=True)
    self.assertTrue(self.installed.exists())

  def test_hidden_launchers_come_back_on_removal(self):
    share = Path(self.tmp.name) / "share"
    (share / "applications").mkdir(parents=True)
    (share / "applications/Office.desktop").write_text("[Desktop Entry]\nName=Office\nExec=office\n")
    os.environ["XDG_DATA_DIRS"] = str(share)
    apps = self.home / ".local/share/applications"
    apps.mkdir(parents=True)
    (apps / "YouTube.desktop").write_text("[Desktop Entry]\nName=YouTube\nNoDisplay=false\n[Desktop Action x]\nNoDisplay=x\n")
    user.sync(self.settings_recipe('[defaults.apps]\nhide = ["YouTube", "Office", "NotHere"]\n'), shell_timeout=1)
    self.assertIn("NoDisplay=true", (apps / "YouTube.desktop").read_text())
    self.assertNotIn("NoDisplay=false", (apps / "YouTube.desktop").read_text())
    self.assertIn("NoDisplay=x", (apps / "YouTube.desktop").read_text())
    self.assertIn("NoDisplay=true", (apps / "Office.desktop").read_text())
    with contextlib.redirect_stdout(io.StringIO()):
      user.remove()
    self.assertIn("NoDisplay=false", (apps / "YouTube.desktop").read_text())
    self.assertFalse((apps / "Office.desktop").exists())

  def test_web_apps_are_added_and_removed_but_yours_are_left(self):
    apps = self.home / ".local/share/applications"
    apps.mkdir(parents=True)
    (apps / "Wiki.desktop").write_text("[Desktop Entry]\nName=Mine\n")
    user.sync(self.settings_recipe(
        '[defaults.apps]\nwebapps = [\n'
        '  { name = "Wiki", url = "https://wiki.example.com", icon = "wiki.png" },\n'
        '  { name = "Chat", url = "https://chat.example.com", icon = "chat.png" },\n]\n'), shell_timeout=1)
    self.assertTrue((apps / "Chat.desktop").exists())
    self.assertNotIn("webapp Wiki", self.log.read_text())
    with contextlib.redirect_stdout(io.StringIO()):
      user.remove()
    self.assertFalse((apps / "Chat.desktop").exists())
    self.assertEqual((apps / "Wiki.desktop").read_text(), "[Desktop Entry]\nName=Mine\n")

  def test_the_default_theme_is_set_once(self):
    self.assertEqual(user.sync(self.theme_recipe("Vantablack")), 0)
    self.assertEqual(self.log.read_text().count("theme Vantablack"), 1)
    self.assertEqual(user.sync(self.theme_recipe("Vantablack")), 0)
    self.assertEqual(self.log.read_text().count("theme Vantablack"), 1)

  def test_a_new_default_theme_from_the_flavor_is_set(self):
    user.sync(self.theme_recipe("Vantablack"))
    user.sync(self.theme_recipe("Nord"))
    self.assertIn("theme Nord", self.log.read_text())

  def test_dry_run_sets_no_theme(self):
    self.assertEqual(user.sync(self.theme_recipe("Vantablack"), dry_run=True), 0)
    self.assertNotIn("theme", self.log.read_text())

  BAR = textwrap.dedent("""
        [flavor]
        name = "test"

        [defaults.bar]
        remove = ["omarchy.menu"]
        add = [{ id = "omarchy.tailscale", section = "right", index = 0 }]
        move = [{ id = "omarchy.clock", section = "left", index = 0 }]
        set = [{ id = "omarchy.clock", key = "format", value = "HH:mm" }]
    """)

  def test_the_bar_layout_is_set_once_with_omarchys_commands(self):
    self.recipe_dir.mkdir(exist_ok=True)
    path = self.recipe_dir / "recipe.toml"
    path.write_text(self.BAR)
    self.assertEqual(user.sync(path, shell_timeout=1), 0)
    calls = self.log.read_text().splitlines()
    bar = [c for c in calls if c.startswith(("disable", "bar"))]
    self.assertEqual(bar, ["disable omarchy.menu", "bar put omarchy.tailscale --section right --index 0",
                           "bar move omarchy.clock --section left --index 0", "bar set omarchy.clock format HH:mm"])
    self.log.write_text("")
    self.assertEqual(user.sync(path, shell_timeout=1), 0)
    self.assertNotIn("bar", self.log.read_text())

  def test_shell_calls_wait_longer_than_omarchy_shells_default(self):
    for name in ("omarchy-plugin-disable", "omarchy-bar"):
      fake = Path(self.tmp.name) / "bin" / name
      fake.write_text('#!/bin/bash\n[[ $OMARCHY_SHELL_IPC_TIMEOUT == 30s ]] || '
                      '{ echo "omarchy-shell is not responding" >&2; exit 1; }\n')
    self.recipe_dir.mkdir(exist_ok=True)
    path = self.recipe_dir / "recipe.toml"
    path.write_text(self.BAR)
    self.assertEqual(user.sync(path, shell_timeout=1), 0)

  def test_a_widget_not_on_your_bar_is_skipped_and_the_rest_applies(self):
    self.recipe_dir.mkdir(exist_ok=True)
    path = self.recipe_dir / "recipe.toml"
    path.write_text('''
            [flavor]
            name = "t"
            [defaults.bar]
            move = [
              { id = "acme.gone", section = "center", index = 0 },
              { id = "omarchy.clock", section = "left", index = 0 },
            ]
        '''.replace("\n            ", "\n"))
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
      self.assertEqual(user.sync(path, shell_timeout=1), 0)
    self.assertIn("bar move omarchy.clock --section left --index 0", self.log.read_text())
    self.assertIn("skipped   move acme.gone: not on your bar", out.getvalue())
    self.log.write_text("")
    self.assertEqual(user.sync(path, shell_timeout=1), 0)
    self.assertNotIn("bar", self.log.read_text())

  def test_bar_sections_are_checked(self):
    self.recipe_dir.mkdir(exist_ok=True)
    path = self.recipe_dir / "recipe.toml"
    path.write_text(self.BAR.replace('section = "left"', 'section = "middle"'))
    with self.assertRaises(RecipeError):
      load(path)

  def test_defaults_take_only_known_keys(self):
    self.recipe_dir.mkdir(exist_ok=True)
    path = self.recipe_dir / "recipe.toml"
    path.write_text('[flavor]\nname = "test"\n\n[defaults]\nsparkles = "x"\n')
    with self.assertRaises(RecipeError):
      load(path)

  def write_recipe(self, text):
    self.recipe_dir.mkdir(exist_ok=True)
    path = self.recipe_dir / "recipe.toml"
    path.write_text(text)
    return path

  def bar_calls(self):
    return [c for c in self.log.read_text().splitlines() if c.startswith(("disable", "bar"))]

  def test_a_changed_flavor_reapplies_only_the_bar_entries_it_changed(self):
    path = self.write_recipe(self.BAR)
    user.sync(path, shell_timeout=1)
    self.log.write_text("")
    self.write_recipe(self.BAR.replace(
        'move = [{ id = "omarchy.clock", section = "left", index = 0 }]',
        'move = [{ id = "omarchy.clock", section = "left", index = 0 }, { id = "omarchy.tray", section = "right" }]'
    ).replace('"HH:mm"', '"HH:mm:ss"'))
    self.assertEqual(user.sync(path, shell_timeout=1), 0)
    self.assertEqual(self.bar_calls(), ["bar move omarchy.tray --section right", "bar set omarchy.clock format HH:mm:ss"])

  def test_a_bar_applied_by_an_earlier_version_is_not_applied_again(self):
    path = self.write_recipe(self.BAR)
    bar = load(path).defaults["bar"]
    user.save_defaults({"test": {"bar": bar}})
    self.assertEqual(user.sync(path, shell_timeout=1), 0)
    self.assertEqual(self.bar_calls(), [])

  def test_hiding_a_widget_this_omarchy_lacks_is_not_a_failure(self):
    path = self.write_recipe(self.BAR.replace('remove = ["omarchy.menu"]', 'remove = ["omarchy.missing", "omarchy.menu"]'))
    self.assertEqual(user.sync(path, shell_timeout=1), 0)
    self.assertIn("disable omarchy.menu", self.log.read_text())

  def test_a_locked_theme_comes_back_at_every_login(self):
    path = self.write_recipe('[flavor]\nname = "test"\n\n[locked]\ntheme = "Tokyo Night"\n')
    self.assertEqual(user.sync(path), 0)
    self.assertEqual(self.log.read_text().count("theme Tokyo Night"), 1)
    user.sync(path)
    self.assertEqual(self.log.read_text().count("theme Tokyo Night"), 1)
    Path(f"{self.log}.theme").write_text("nord\n")
    user.sync(path)
    self.assertEqual(self.log.read_text().count("theme Tokyo Night"), 2)

  def test_a_locked_bar_is_applied_at_every_login(self):
    path = self.write_recipe(self.BAR.replace("[defaults.bar]", "[locked.bar]"))
    user.sync(path, shell_timeout=1)
    user.sync(path, shell_timeout=1)
    self.assertEqual(self.bar_calls().count("bar set omarchy.clock format HH:mm"), 2)

  def switch_to_a_flavor_without_the_dock(self):
    self.sync(self.first)
    mine = self.home / ".config/omarchy/plugins/me.mine"
    mine.mkdir(parents=True)
    return self.write_recipe('[flavor]\nname = "other"\n'), mine

  def answering(self, answer, path, **kwargs):
    asked = []
    original = user.ask_leftovers
    user.ask_leftovers = lambda recipe, state, ids: asked.append(ids) or answer
    try:
      self.assertEqual(user.sync(path, shell_timeout=1, **kwargs), 0)
    finally:
      user.ask_leftovers = original
    return asked

  def test_switching_flavors_offers_to_remove_the_old_flavors_plugins(self):
    path, mine = self.switch_to_a_flavor_without_the_dock()
    self.assertEqual(self.answering(True, path, interactive=True), [["acme.dock"]])
    self.assertFalse(self.installed.exists())
    self.assertTrue(mine.exists())
    self.assertIn("remove acme.dock --yes", self.log.read_text())
    self.assertNotIn("acme.dock", user.load_state())

  def test_kept_leftovers_become_yours_and_are_not_asked_about_again(self):
    path, _ = self.switch_to_a_flavor_without_the_dock()
    self.answering(False, path, interactive=True)
    self.assertTrue(self.installed.exists())
    self.assertEqual(self.answering(True, path, interactive=True), [])
    personal = self.installed / "my-settings"
    personal.write_text("keep me")
    self.log.write_text("")
    before = user.load_state()
    self.assertEqual(user.sync(self.recipe(self.second, 'setup = "setup"'), shell_timeout=1), 0)
    self.assertEqual(user.remove(assume_yes=True), 0)
    self.assertEqual(personal.read_text(), "keep me")
    self.assertEqual(git(self.installed, "rev-parse", "HEAD"), self.first)
    self.assertEqual(user.load_state(), before)
    self.assertEqual(self.log.read_text(), "")

  def test_keep_blocks_even_a_matching_pin_with_a_new_setup_script(self):
    path, _ = self.switch_to_a_flavor_without_the_dock()
    self.answering(False, path, interactive=True)
    with mock.patch.object(user, "_plugin_script") as script:
      self.assertEqual(user.sync(self.recipe(self.first, 'setup = "setup"'), assume_yes=True), 0)
      script.assert_not_called()

  def test_at_login_leftovers_open_the_review_and_nothing_is_removed(self):
    path, _ = self.switch_to_a_flavor_without_the_dock()
    self.log.write_text("")
    self.assertEqual(self.answering(True, path), [])
    self.assertTrue(self.installed.exists())
    self.assertIn("user-sync --review", review_log(self.log))

  def test_a_plugin_the_new_flavor_also_has_is_not_a_leftover(self):
    self.sync(self.first)
    state = user.load_state()
    state["acme.dock"]["flavor"] = "earlier"
    user.save_state(state)
    self.assertEqual(self.answering(True, self.recipe(self.first), interactive=True), [])

  def test_at_login_an_undecided_plugin_waits_for_the_users_ok(self):
    self.assertEqual(self.sync(self.first, assume_yes=False), 0)
    self.assertFalse(self.installed.exists())
    self.assertIn("review /usr/lib/umami/bin/umami user-sync --review", review_log(self.log))
    self.assertNotIn("enable", self.log.read_text())

  def test_saying_no_keeps_the_plugin_away(self):
    original = user.ask
    user.ask = lambda recipe, pending, suites=(): False
    try:
      self.assertEqual(self.sync(self.first, assume_yes=False, interactive=True), 0)
    finally:
      user.ask = original
    self.assertFalse(self.installed.exists())
    self.log.write_text("")
    self.assertEqual(self.sync(self.second, assume_yes=False), 0)
    self.assertFalse(self.installed.exists())
    self.assertNotIn("review", self.log.read_text())

  def test_saying_yes_installs_it(self):
    asked = []
    original = user.ask
    user.ask = lambda recipe, pending, suites=(): asked.append([p["id"] for p in pending]) or True
    try:
      self.assertEqual(self.sync(self.first, assume_yes=False, interactive=True), 0)
    finally:
      user.ask = original
    self.assertEqual(asked, [["acme.dock"]])
    self.assertTrue(self.installed.exists())

  def test_the_url_is_checked_before_cloning(self):
    evil = Path(self.tmp.name) / "evil-dock"
    subprocess.run(["cp", "-r", str(self.repo), str(evil)], check=True)
    path = self.recipe(self.first)
    path.write_text(path.read_text().replace(str(self.repo), str(evil)))
    self.assertEqual(user.sync(path, shell_timeout=1, assume_yes=True), 1)
    self.assertFalse(self.installed.exists())
    self.assertIn("urlcheck", self.log.read_text())

  def test_the_bar_layout_waits_for_the_plugins_it_places(self):
    self.recipe_dir.mkdir(exist_ok=True)
    path = self.recipe_dir / "recipe.toml"
    path.write_text(self.recipe(self.first).read_text() + textwrap.dedent("""
            [defaults.bar]
            move = [{ id = "acme.dock", section = "right", index = 99 }]
        """))
    self.assertEqual(user.sync(path, shell_timeout=1), 0)
    self.assertNotIn("bar move", self.log.read_text())
    self.assertEqual(user.sync(path, shell_timeout=1, assume_yes=True), 0)
    self.assertIn("bar move acme.dock --section right --index 99", self.log.read_text())

  def test_the_pin_must_be_a_full_sha(self):
    with self.assertRaises(RecipeError):
      load(self.recipe(self.first[:12]))

  def test_locked_background_reads_from_locked_table_and_skips_unavailable_power_profile(self):
    self.recipe_dir.mkdir(exist_ok=True)
    wall = self.recipe_dir / "wall.png"
    wall.write_bytes(b"png")
    path = self.write_recipe('[flavor]\nname = "corp"\n\n[locked]\nbackground = "wall.png"\npower_profile = "performance"\n')
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
      self.assertEqual(user.sync(path, shell_timeout=1), 0)
    self.assertEqual(Path(f"{self.log}.bg").read_text().strip(), str(wall.resolve()))
    self.assertNotIn("profile", self.log.read_text())
    self.assertIn("skipped   power profile performance", out.getvalue())
    undo = user.load_undo()
    self.assertEqual([entry["key"] for entry in undo], ["background"])
    self.assertEqual(undo[0]["before"], "/orig/wall.jpg")

  def test_locked_unavailable_power_profile_alone_records_no_undo(self):
    path = self.write_recipe('[flavor]\nname = "corp"\n\n[locked]\npower_profile = "performance"\n')
    with contextlib.redirect_stdout(io.StringIO()):
      self.assertEqual(user.sync(path, shell_timeout=1), 0)
    self.assertNotIn("profile", self.log.read_text())
    self.assertEqual(user.load_undo(), [])
    self.assertFalse(user.undo_file().exists())

  def test_failed_setting_webapp_and_theme_roll_back_undo_entries(self):
    fakes = Path(self.tmp.name) / "bin"
    (fakes / "omarchy-font-set").write_text("#!/bin/bash\necho broken >&2; exit 1\n")
    (fakes / "omarchy-font-set").chmod(0o755)
    with contextlib.redirect_stdout(io.StringIO()):
      user.sync(self.settings_recipe('[defaults]\nfont = "Iosevka"\n'), shell_timeout=1)
    self.assertEqual(user.load_undo(), [])
    self.assertFalse(user.undo_file().exists())

    (fakes / "omarchy-webapp-install").write_text("#!/bin/bash\necho broken >&2; exit 1\n")
    (fakes / "omarchy-webapp-install").chmod(0o755)
    with contextlib.redirect_stdout(io.StringIO()):
      user.sync(self.settings_recipe(
          '[defaults.apps]\nwebapps = [{ name = "Broken", url = "https://broken.example.com", icon = "b.png" }]\n'),
          shell_timeout=1)
    self.assertEqual(user.load_undo(), [])
    self.assertFalse(user.undo_file().exists())

    (fakes / "omarchy-theme-set").write_text("#!/bin/bash\necho broken >&2; exit 1\n")
    (fakes / "omarchy-theme-set").chmod(0o755)
    with contextlib.redirect_stdout(io.StringIO()):
      code = user.sync(self.theme_recipe("Broken"), shell_timeout=1)
    self.assertEqual(code, 1)
    self.assertEqual(user.load_undo(), [])
    self.assertFalse(user.undo_file().exists())

  def test_partial_idle_restore_preserves_user_edits_to_untouched_keys(self):
    shell_json = self.home / ".config/omarchy/shell.json"
    shell_json.parent.mkdir(parents=True, exist_ok=True)
    shell_json.write_text(json.dumps({"idle": {"screensaver": 150, "lock": 300}}))
    with contextlib.redirect_stdout(io.StringIO()):
      self.assertEqual(user.sync(self.settings_recipe("[defaults.idle]\nscreensaver = 0\n"), shell_timeout=1), 0)
    self.assertEqual(json.loads(shell_json.read_text())["idle"], {"screensaver": 0, "lock": 300})
    shell_json.write_text(json.dumps({"idle": {"screensaver": 0, "lock": 600}}))
    with contextlib.redirect_stdout(io.StringIO()):
      user.remove()
    self.assertEqual(json.loads(shell_json.read_text())["idle"], {"screensaver": 150, "lock": 600})

  def test_multi_flavor_background_restore_walks_back_to_original(self):
    dir_a = Path(self.tmp.name) / "flavor-a"
    dir_b = Path(self.tmp.name) / "flavor-b"
    dir_a.mkdir()
    dir_b.mkdir()
    (dir_a / "a.png").write_bytes(b"a")
    (dir_b / "b.png").write_bytes(b"b")
    recipe_a = dir_a / "recipe.toml"
    recipe_b = dir_b / "recipe.toml"
    recipe_a.write_text('[flavor]\nname = "a"\n\n[defaults]\nbackground = "a.png"\n')
    recipe_b.write_text('[flavor]\nname = "b"\n\n[defaults]\nbackground = "b.png"\n')
    with contextlib.redirect_stdout(io.StringIO()):
      user.sync(recipe_a, shell_timeout=1)
      user.sync(recipe_b, shell_timeout=1)
    self.assertEqual(Path(f"{self.log}.bg").read_text().strip(), str((dir_b / "b.png").resolve()))
    with mock.patch.object(user, "set_setting", side_effect=user.PluginError("busy")):
      self.assertEqual(user.remove(), 1)
    self.assertEqual(len(user.load_undo()), 2)
    self.log.write_text("")
    with contextlib.redirect_stdout(io.StringIO()):
      user.remove()
    self.assertEqual(Path(f"{self.log}.bg").read_text().strip(), "/orig/wall.jpg")
    self.assertEqual([line for line in self.log.read_text().splitlines() if line.startswith("bg ")],
                     ["bg /orig/wall.jpg"])
    self.assertEqual(user.load_undo(), [])

  def test_cross_filesystem_plugin_install_and_update_succeed_and_failed_update_rolls_back(self):
    real_rename = os.rename

    def exdev_cross_dir(src, dst, *args, **kwargs):
      if os.path.dirname(os.fspath(src)) != os.path.dirname(os.fspath(dst)):
        raise OSError(errno.EXDEV, "Invalid cross-device link", src, dst)
      return real_rename(src, dst, *args, **kwargs)

    with mock.patch("os.rename", side_effect=exdev_cross_dir), contextlib.redirect_stdout(io.StringIO()):
      self.assertEqual(self.sync(self.first), 0)
      self.assertEqual(json.loads((self.installed / "manifest.json").read_text())["version"], "1")
      self.assertEqual(self.sync(self.second), 0)
      self.assertEqual(json.loads((self.installed / "manifest.json").read_text())["version"], "2")

    def partial_move_fail(src, dst):
      Path(dst).mkdir(parents=True, exist_ok=True)
      (Path(dst) / "partial").write_text("x")
      raise OSError("disk full")

    with mock.patch("shutil.move", side_effect=partial_move_fail), contextlib.redirect_stdout(io.StringIO()):
      self.assertEqual(self.sync(self.first), 1)
    self.assertTrue(self.installed.is_dir())
    self.assertEqual(json.loads((self.installed / "manifest.json").read_text())["version"], "2")
    self.assertFalse((self.installed / "partial").exists())
    self.assertFalse((self.installed.parent / ".acme.dock.flavor-old").exists())
    self.assertEqual(list((self.home / ".cache/umami").iterdir()), [])

    real_path_rename = Path.rename

    def busy_target_rename(self_path, dst):
      if self_path == self.installed:
        raise OSError(errno.EBUSY, "Device or resource busy", self_path, dst)
      return real_path_rename(self_path, dst)

    with mock.patch.object(Path, "rename", busy_target_rename), contextlib.redirect_stdout(io.StringIO()):
      self.assertEqual(self.sync(self.first), 1)
    self.assertTrue(self.installed.is_dir())
    self.assertEqual(json.loads((self.installed / "manifest.json").read_text())["version"], "2")
    self.assertFalse((self.installed.parent / ".acme.dock.flavor-old").exists())
    self.assertEqual(list((self.home / ".cache/umami").iterdir()), [])

  def test_updating_plugin_commit_preserves_setup_done_and_teardown(self):
    scripts = self.repo / "scripts"
    scripts.mkdir()
    for name in ("enable", "disable"):
      (scripts / name).write_text(f'#!/bin/bash\necho "{name} ran" >> "$FAKE_LOG"\n')
      (scripts / name).chmod(0o755)
    git(self.repo, "add", "-A")
    git(self.repo, "commit", "-q", "-m", "scripts")
    v1 = git(self.repo, "rev-parse", "HEAD")
    self.write_manifest("acme.dock", "3")
    v2 = git(self.repo, "rev-parse", "HEAD")
    extra = 'section = "right"\nsetup = "scripts/enable"\nteardown = "scripts/disable"'
    with contextlib.redirect_stdout(io.StringIO()):
      self.assertEqual(user.sync(self.recipe(v1, extra), shell_timeout=1, assume_yes=True), 0)
      self.assertEqual(user.sync(self.recipe(v2, extra), shell_timeout=1, assume_yes=True), 0)
    self.assertEqual(json.loads((self.installed / "manifest.json").read_text())["version"], "3")
    self.assertEqual(self.log.read_text().count("enable ran"), 1)
    saved = user.load_state()["acme.dock"]
    self.assertTrue(saved.get("setup_done"))
    self.assertEqual(saved.get("teardown"), "scripts/disable")
    with contextlib.redirect_stdout(io.StringIO()):
      user.remove(assume_yes=True)
    calls = self.log.read_text()
    self.assertLess(calls.index("disable ran"), calls.index("remove acme.dock"))

  def test_load_applied_migrates_safely_with_corrupt_entries(self):
    defaults_path = user.defaults_file()
    defaults_path.parent.mkdir(parents=True, exist_ok=True)
    defaults_path.write_text(json.dumps({
        "broken": "not-a-dict",
        "bad": {"applied_at": "never", "apps": "bad", "settings": [], "before": "bad"},
        "legacy": {"applied_at": 100, "theme": "Catppuccin", "before_theme": "Tokyonight"},
    }))
    loaded = user.load_applied()
    self.assertEqual(loaded["broken"], "not-a-dict")
    self.assertNotIn("before_theme", loaded["legacy"])
    self.assertEqual(user.load_undo()[-1]["before"], "Tokyonight")


class SuiteTest(unittest.TestCase):
  def setUp(self):
    self.tmp = tempfile.TemporaryDirectory()
    root = Path(self.tmp.name)
    self.home = root / "home"
    self.home.mkdir()
    self.log = root / "calls.log"
    self.log.touch()
    self.version = root / "version"
    self.version.write_text("0.2.4-1")
    self.owner = root / "owner"
    self.owner.write_text("shibumi-shell")
    fakes, self.pkgbin = root / "bin", root / "usr-bin"
    fakes.mkdir()
    self.pkgbin.mkdir()
    bodies = dict(FAKES)
    bodies["pacman"] = ('case $1 in -Q) [[ -s "$FAKE_VERSION" ]] && echo "$3 $(cat "$FAKE_VERSION")" || exit 1 ;; '
                        '-Qqo) cat "$FAKE_OWNER" ;; esac')
    for name, body in bodies.items():
      (fakes / name).write_text("#!/bin/bash\n" + body + "\n")
      (fakes / name).chmod(0o755)
    suite = self.pkgbin / "shibumi-shell"
    suite.write_text('#!/bin/bash\necho "suite $* timeout=$OMARCHY_SHELL_IPC_TIMEOUT" >> "$FAKE_LOG"\n')
    suite.chmod(0o755)
    self.saved_env, self.saved_path = dict(os.environ), user.SUITE_PATH
    user.SUITE_PATH = str(self.pkgbin)
    os.environ.update({"HOME": str(self.home), "PATH": f"{fakes}:{os.environ['PATH']}", "FAKE_LOG": str(self.log),
                       "FAKE_VERSION": str(self.version), "FAKE_OWNER": str(self.owner)})
    for key in [k for k in os.environ if k.startswith("XDG_")]:
      os.environ.pop(key, None)

  def tearDown(self):
    os.environ.clear()
    os.environ.update(self.saved_env)
    user.SUITE_PATH = self.saved_path
    self.tmp.cleanup()

  def recipe(self, name="shibumi", suite=True):
    path = Path(self.tmp.name) / name / "recipe.toml"
    path.parent.mkdir(exist_ok=True)
    path.write_text(f'''
[flavor]
name = "{name}"
''' + ('''
[[package]]
name = "shibumi-shell"

[[suite]]
id = "shibumi"
package = "shibumi-shell"
command = "shibumi-shell"
install = ["install", "--yes"]
update = ["update", "--yes"]
uninstall = ["uninstall", "--yes"]
''' if suite else '''
[defaults]
theme = "Solitude"
'''))
    return path

  def calls(self):
    return [c for c in self.log.read_text().splitlines() if c.startswith("suite")]

  def test_installs_once_then_updates_when_the_package_changes(self):
    self.assertEqual(user.sync(self.recipe(), shell_timeout=1, assume_yes=True), 0)
    self.assertEqual(self.calls(), ["suite install --yes timeout=30s"])
    self.log.write_text("")
    self.assertEqual(user.sync(self.recipe(), shell_timeout=1), 0)
    self.assertEqual(self.calls(), [])
    self.version.write_text("0.2.5-1")
    self.assertEqual(user.sync(self.recipe(), shell_timeout=1), 0)
    self.assertEqual(self.calls(), ["suite update --yes timeout=30s"])

  def test_nothing_runs_before_the_user_says_yes(self):
    self.assertEqual(user.sync(self.recipe(), shell_timeout=1), 0)
    self.assertIn("review /usr/lib/umami/bin/umami user-sync --review", review_log(self.log))
    self.assertEqual(self.calls(), [])

  def test_review_keeps_a_manual_command_when_the_terminal_cannot_launch(self):
    with mock.patch.object(subprocess, "Popen") as launch:
      launch.return_value.wait.return_value = 1
      self.assertIn("user-sync --review", user._review("pending"))
      launch.side_effect = OSError("terminal unavailable")
      self.assertIn("user-sync --remove --review", user._review("pending", "--remove --review"))
      self.assertEqual(launch.call_count, 2)

  def test_saying_no_keeps_it_away(self):
    original = user.ask
    user.ask = lambda recipe, pending, suites=(): False
    try:
      self.assertEqual(user.sync(self.recipe(), shell_timeout=1, interactive=True), 0)
    finally:
      user.ask = original
    self.version.write_text("0.2.5-1")
    self.assertEqual(user.sync(self.recipe(), shell_timeout=1), 0)
    self.assertEqual(self.calls(), [])

  def test_a_command_its_package_does_not_own_is_not_run(self):
    self.owner.write_text("something-else")
    self.assertEqual(user.sync(self.recipe(), shell_timeout=1, assume_yes=True), 1)
    self.assertEqual(self.calls(), [])

  def test_a_missing_package_is_reported(self):
    self.version.write_text("")
    self.assertEqual(user.sync(self.recipe(), shell_timeout=1, assume_yes=True), 1)
    self.assertEqual(self.calls(), [])

  def test_the_removed_suite_is_named_plainly(self):
    state = {"suite:shibumi": {"package": "shibumi-shell", "version": "1", "uninstall": ["uninstall", "--yes"],
                               "command": str(self.pkgbin / "shibumi-shell"), "flavor": "shibumi"}}
    original = user.ask_leftovers
    user.ask_leftovers = lambda recipe, state, ids: True
    try:
      lines = user.tidy(user.load(self.recipe("zen", suite=False)), state, ["suite:shibumi"],
                        dry_run=False, interactive=True, assume_yes=False)
    finally:
      user.ask_leftovers = original
    self.assertEqual(lines, ["  removed   shibumi (the shibumi-shell suite)"])

  def test_a_flavor_without_it_offers_its_uninstall(self):
    self.assertEqual(user.sync(self.recipe(), shell_timeout=1, assume_yes=True), 0)
    self.log.write_text("")
    asked, original = [], user.ask_leftovers
    user.ask_leftovers = lambda recipe, state, ids: asked.append(ids) or True
    try:
      self.assertEqual(user.sync(self.recipe("zen", suite=False), shell_timeout=1, interactive=True), 0)
    finally:
      user.ask_leftovers = original
    self.assertEqual(asked, [["suite:shibumi"]])
    self.assertEqual(self.calls(), ["suite uninstall --yes timeout=30s"])
    self.assertNotIn("suite:shibumi", user.load_state())

  def test_a_kept_suite_is_never_updated_or_uninstalled(self):
    self.assertEqual(user.sync(self.recipe(), shell_timeout=1, assume_yes=True), 0)
    with mock.patch.object(user, "ask_leftovers", return_value=False):
      self.assertEqual(user.sync(self.recipe("zen", suite=False), interactive=True), 0)
    self.version.write_text("0.2.5-1")
    self.log.write_text("")
    self.assertEqual(user.sync(self.recipe(), assume_yes=True), 0)
    self.assertEqual(user.remove(assume_yes=True), 0)
    self.assertEqual(self.calls(), [])
    self.assertTrue(user.load_state()["suite:shibumi"]["kept"])


class RestoreBarTest(unittest.TestCase):
  BEFORE = {"left": [{"id": "omarchy.menu"}, {"id": "omarchy.workspaces"}],
            "center": [{"id": "omarchy.clock", "format": "dddd HH:mm"}],
            "right": [{"id": "omarchy.weather"}, {"id": "omarchy.audio"}]}
  DONE = [["omarchy-plugin-disable", "omarchy.weather"],
          ["omarchy-plugin-disable", "omarchy.menu"],
          ["omarchy-bar", "put", "omarchy.tailscale", "--section", "right", "--index", "0"],
          ["omarchy-bar", "move", "omarchy.clock", "--section", "left", "--index", "0"],
          ["omarchy-bar", "set", "omarchy.clock", "format", "HH:mm"]]

  def test_each_entry_still_as_the_flavor_left_it_is_undone(self):
    now = {"left": [{"id": "omarchy.clock", "format": "HH:mm"}, {"id": "omarchy.workspaces"}],
           "right": [{"id": "omarchy.tailscale"}, {"id": "omarchy.audio"}]}
    undo, changed = user.restore_commands(self.DONE, self.BEFORE, now)
    self.assertEqual(undo, [
        ["omarchy-plugin-disable", "omarchy.tailscale"],
        ["omarchy-plugin-enable", "omarchy.weather", "--section", "right", "--index", "0"],
        ["omarchy-plugin-enable", "omarchy.menu", "--section", "left", "--index", "0"],
        ["omarchy-bar", "move", "omarchy.clock", "--section", "center", "--index", "0"],
        ["omarchy-bar", "set", "omarchy.clock", "format", "dddd HH:mm"],
    ])
    self.assertEqual(changed, [])

  def test_what_failed_to_go_back_is_kept_to_retry(self):
    now = {"left": [{"id": "omarchy.workspaces"}], "center": [{"id": "omarchy.clock", "format": "dddd HH:mm"}],
           "right": [{"id": "omarchy.audio"}]}
    with tempfile.TemporaryDirectory() as tmp:
      state = Path(tmp) / "plugins.json"
      (Path(tmp) / "defaults.json").write_text(json.dumps({"server": {"before_bar": self.BEFORE, "bar_done": [
          user.command_key(self.DONE[0]), user.command_key(self.DONE[1])]}}))
      fails = lambda c: subprocess.CompletedProcess(c, 1 if "omarchy.menu" in c else 0, "", "busy")
      with mock.patch.object(user, "state_file", lambda: state), mock.patch.object(user, "bar_layout", lambda: now), \
           mock.patch.object(user, "wait_for_shell", lambda t: True), mock.patch.object(user, "run_shell_call", fails):
        with contextlib.redirect_stdout(io.StringIO()):
          user.restore_defaults()
        self.assertEqual([c["commands"] for c in user.load_undo()], [[self.DONE[1]]])

  def test_entries_you_changed_since_are_left_alone(self):
    now = {"left": [{"id": "omarchy.menu"}, {"id": "omarchy.workspaces"}],
           "right": [{"id": "omarchy.clock", "format": "HH:mm:ss"}, {"id": "omarchy.audio"}]}
    undo, changed = user.restore_commands(self.DONE, self.BEFORE, now)
    self.assertEqual(undo, [["omarchy-plugin-enable", "omarchy.weather", "--section", "right", "--index", "0"]])
    self.assertEqual(sorted(set(changed)), ["omarchy.clock", "omarchy.menu"])


if __name__ == "__main__":
  unittest.main()

