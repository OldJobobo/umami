import math, re
from .lua import literal

LUA_SET_SECTIONS = {"general", "decoration", "animations", "dwindle", "master", "scrolling", "group", "misc", "input", "cursor"}
LUA_SET_PATH = re.compile(r"^[a-z_]+(\.[a-z0-9_]+)+$")
SHELL_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
PLUGIN_FILE = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9._-]*(/[A-Za-z0-9_-][A-Za-z0-9._-]*)*\.lua$")
WINDOW_MATCH = {"class", "title", "initial_class", "initial_title", "tag", "xwayland"}
WINDOW_RULES = {"float", "tile", "fullscreen", "maximize", "center", "size", "move", "workspace", "pin", "opacity",
                "no_blur", "no_shadow", "no_anim", "rounding", "border_size", "idle_inhibit", "stay_focused", "tag"}
REMOVABLE_KINDS = {"bar-widget", "panel", "overlay", "menu"}
ACTION_HELP = ("action needs exactly one of: focus or swap (l, r, u, d), layout (a layout message), "
               "omarchy (an Omarchy command and plain arguments), menu, panel")
_ACTION_CHECKS = {
    "focus": lambda val: val in {"l", "r", "u", "d"}, "swap": lambda val: val in {"l", "r", "u", "d"},
    "layout": lambda val: bool(re.match(r"^[a-z]+( [a-z0-9-]+)?$", val)),
    "omarchy": lambda val: bool(re.match(r"^omarchy-[a-z0-9-]+( [A-Za-z0-9._:=-]+)*$", val)),
    "menu": lambda val: bool(SHELL_ID.match(val)), "panel": lambda val: bool(SHELL_ID.match(val)),
}
_CODE_REASONS = {
    "json.add": "changes an Omarchy JSON file", "menu.add": "adds entries to the Omarchy menu",
    "lua": "adds raw Lua", "diff": "applies a diff to Omarchy's files", "patch": "patches an Omarchy file",
    "file.add": "adds a file to Omarchy", "file.remove": "removes a file from Omarchy",
    "command.wrap": "wraps an Omarchy command", "command.replace": "replaces an Omarchy command",
    "shell.plugins.add": "adds a first-party shell plugin", "shell.plugins.replace": "replaces a first-party shell plugin",
    "shell": "replaces the shell",
}
def _safe_str(val, non_empty: bool = False) -> bool:
  return isinstance(val, str) and (bool(val) or not non_empty) and not any(ord(ch) < 32 or ord(ch) == 127 for ch in val)
def _safe_num(val) -> bool:
  return isinstance(val, (int, float)) and not isinstance(val, bool) and (not isinstance(val, float) or math.isfinite(val))
def plugin_file_ok(path) -> bool:
  return isinstance(path, str) and bool(PLUGIN_FILE.match(path)) and ".." not in path
def check_window_rule(match, rules):
  if not (isinstance(match, dict) and match and not set(match) - WINDOW_MATCH and all(_safe_str(val, True) or isinstance(val, bool) for val in match.values())):
    raise ValueError(f'match is a table of {", ".join(sorted(WINDOW_MATCH))}, such as {{ class = "omacalc" }}')
  scalar = lambda val: isinstance(val, bool) or _safe_num(val) or _safe_str(val, True)
  pair = lambda val: isinstance(val, list) and len(val) == 2 and all(_safe_num(num) for num in val)
  if not (isinstance(rules, dict) and rules and not set(rules) - WINDOW_RULES and all(scalar(val) or pair(val) for val in rules.values())):
    raise ValueError(f"rules is a table of {', '.join(sorted(WINDOW_RULES))}, each a plain value (size and move take {{ width, height }})")
def check_action(action):
  if not isinstance(action, dict) or len(action) != 1: raise ValueError(ACTION_HELP)
  (kind, value), = action.items()
  if not (isinstance(value, str) and _ACTION_CHECKS.get(kind, lambda _: False)(value)):
    raise ValueError(f"{ACTION_HELP}; got {kind} = {value!r}")
def action_lua(action) -> str:
  (kind, value), = action.items()
  lit = literal(value)
  return {"focus": f"hl.dsp.focus({{ direction = {lit} }})", "swap": f"hl.dsp.window.swap({{ direction = {lit} }})",
          "layout": f"hl.dsp.layout({lit})", "omarchy": lit}.get(kind, f"{{ {kind} = {lit} }}")
def lua_set_is_declarative(path, value) -> bool:
  if not (isinstance(path, str) and LUA_SET_PATH.match(path) and path.split(".")[0] in LUA_SET_SECTIONS): return False
  scalar = lambda val: isinstance(val, bool) or _safe_num(val) or _safe_str(val)
  return scalar(value) or (isinstance(value, list) and all(scalar(item) for item in value))
def code_reason(ttype: str, options: dict):
  if ttype == "lua.set":
    if lua_set_is_declarative(options.get("path"), options.get("value")): return None
    return f"sets {options.get('path')!r}, outside {', '.join(sorted(LUA_SET_SECTIONS))} or not a plain value"
  if ttype in ("bind.add", "bind.replace"):
    if "action" in options: return None
    return "binds a key to raw Lua" if "lua" in options else "binds a key to a shell command"
  if ttype in ("bind.remove", "shell.plugins.remove", "plugin.hypr", "window.rule"): return None
  return _CODE_REASONS.get(ttype, f"{ttype} runs code")
