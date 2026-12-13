# Umami changes

## 0.2.0

### Upgrading from 0.1

Keep the previous package and a copy of your recipes. [Install the new package](README.md#install-or-upgrade), then run these commands from your desktop.

```sh
umami status
umami check --all
umami repair --dry-run
```

An upgrade leaves the active flavor in place. Older builds did not record confirmation from your login session, so `status` may say that confirmation is missing until the next switch. You can preview the installed recipe with `umami plan /etc/umami --against active --diff` if you have a flavor enabled.

- **Recipes** now reject unknown fields and invalid options. Fix reported typos before the next Omarchy update. Existing standalone recipes can stay standalone.
- **Scripts** should read `--json` instead of parsing the new text layout. A failed user action now returns exit code 1. A required failure or a strict check with new issues returns 2. See [output and exit codes](README.md#output-for-scripts-and-agents).
- **Downgrades** replace the software only. To undo a flavor as well, [return to stock](README.md#return-to-stock), finish user cleanup and verify the next boot before reinstalling the earlier package.

### Changes for desktop users

- Choosing **Keep** protects personal changes to plugins and suites across later switches. Package removal and plugin removal have separate approvals.
- Switching stages the complete recipe before installing packages. The active flavor and the last attempt have separate records. `umami repair --dry-run` shows unfinished work.
- After an interrupted setup, `umami user-sync` retries the unfinished steps. `umami status` distinguishes a requested reload from confirmation by your desktop session.
- Previews copy only the affected inputs when the recipe permits it. Use `--full` to compare with a complete build. Switching and updates still build a complete tree.

### Changes for recipe authors

- Share named groups across flavors, edit translated menu entries by key and [export a standalone copy](README.md#shared-changes).
- Check the whole collection with `umami check --all`. A reviewed baseline lets `--strict` flag new problems on the next update.
- Use `umami explain` to identify where a change came from and which patch applied. Use `--json --summary` for counts and issue IDs.
