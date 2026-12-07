import math, re
from pathlib import Path

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_ESCAPES = {"\\": "\\\\", '"': '\\"', "\n": "\\n", "\r": "\\r", "\t": "\\t"}
_MOD_RANK = {"SUPER": 0, "WIN": 0, "MOD4": 0, "CTRL": 1, "CONTROL": 1, "ALT": 2, "MOD1": 2, "SHIFT": 3}
_BIND = re.compile(r'\bo\.(?:bind|rebind|bind_toggle|bind_hold)\(\s*'
                   r'(?:"([^"]+)"\s*[,)]|(?:"([^"]+)"\s*\.\.\s*)?(?:keyboard\.key\(\s*"([^"]+)"\s*\)|([A-Za-z_][A-Za-z0-9_]*)\s*[,)]))')
_KEY_VAR = re.compile(r'\blocal\s+([A-Za-z_][A-Za-z0-9_]*)\s*=\s*keyboard\.key\(\s*"([^"]+)"\s*\)')
_KEY_CALL = re.compile(r'\bkeyboard\.key\(\s*"([^"]+)"\s*\)')
def literal(value) -> str:
  if isinstance(value, bool): return "true" if value else "false"
  if isinstance(value, (int, float)):
    if isinstance(value, float) and not math.isfinite(value): raise ValueError("non-finite float")
    return repr(value)
  if isinstance(value, str):
    return '"' + "".join(_ESCAPES.get(ch, f"\\{ord(ch):03d}" if ord(ch) < 32 or ord(ch) == 127 else ch) for ch in value) + '"'
  if isinstance(value, list): return "{ " + ", ".join(literal(item) for item in value) + " }"
  if isinstance(value, dict):
    return "{ " + ", ".join(f"{key if _IDENT.match(key) else f'[{literal(key)}]'} = {literal(item)}" for key, item in value.items()) + " }"
  raise ValueError(f"cannot render {type(value).__name__} as Lua")
def nested(path: str, value) -> dict:
  keys = path.split(".")
  if not all(keys): raise ValueError(f"bad config path: {path!r}")
  for key in reversed(keys): value = {key: value}
  return value
def normalize_keys(keys: str) -> str:
  parts = [part.strip().upper() for part in keys.split("+")]
  return " + ".join([*sorted(parts[:-1], key=lambda mod: (_MOD_RANK.get(mod, 9), mod)), parts[-1]])
def literal_bindings(hypr_dir: Path) -> dict:
  found = {}
  for path in sorted(hypr_dir.rglob("*.lua")):
    text, rel = path.read_text(errors="replace"), path.relative_to(hypr_dir.parent.parent)
    key_vars = dict(_KEY_VAR.findall(text))
    for lit, prefix, direct, var in _BIND.findall(text):
      if lit or direct or var in key_vars:
        found.setdefault(normalize_keys(lit or ((prefix or "") + (direct or key_vars[var]))), rel)
  return found
def key_expr(keys: str, hypr_dir: Path) -> str:
  if (hypr_dir / "keyboard.lua").is_file():
    parts = [part.strip() for part in keys.split("+")]
    syms = {sym.upper(): sym for path in sorted(hypr_dir.rglob("*.lua")) for sym in _KEY_CALL.findall(path.read_text(errors="replace"))}
    if sym := syms.get(parts[-1].upper()):
      call = f'require("default.hypr.keyboard").key({literal(sym)})'
      prefix = " + ".join(parts[:-1])
      return f'{literal(prefix + " + ")} .. {call}' if prefix else call
  return literal(keys)
