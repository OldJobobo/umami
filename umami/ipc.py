import re
from pathlib import Path

_TOKEN = re.compile(r'("(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|`(?:\\.|[^`\\])*`)|//[^\n]*|/\*[\s\S]*?\*/')
_BLOCK_START = re.compile(r"\b(?:ShellIpc|IpcHandler)\s*\{")
_TARGET = re.compile(r"(?:^|;)\s*target\s*:\s*([^;\n]+)", re.MULTILINE)
_FUNCTION = re.compile(r"\bfunction\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(")
def _strip(text: str, mask_strings: bool) -> str:
  def replace(match):
    quoted = match.group(1)
    if not quoted: return re.sub(r"[^\n]", " ", match.group(0))
    return quoted[0] + " " * (len(quoted) - 2) + quoted[-1] if mask_strings else quoted
  return _TOKEN.sub(replace, text)
def _blocks(text: str):
  clean, masked = _strip(text, False), _strip(text, True)
  for match in _BLOCK_START.finditer(masked):
    depth, raw, code = 0, [], []
    for index in range(match.end() - 1, len(masked)):
      ch = masked[index]
      if ch == "{": depth += 1
      elif ch == "}":
        depth -= 1
        if depth == 0:
          yield "".join(raw), "".join(code)
          break
        if depth == 1: code.append(" ")
      elif depth == 1:
        raw.append(clean[index])
        code.append(ch)
def surface(root: Path) -> dict:
  result = {}
  for path in sorted(root.rglob("*.qml")):
    if path.name == "ShellIpc.qml": continue
    for raw_body, code_body in _blocks(path.read_text(errors="replace")):
      target = _TARGET.search(raw_body)
      name = target.group(1).strip().rstrip(";").strip().strip("\"'") if target else "<no target>"
      if functions := set(_FUNCTION.findall(code_body)):
        result.setdefault(name, set()).update(functions)
  return result
def missing(original: dict, replacement: dict) -> list:
  return [f"{target}.{name}" for target, fns in sorted(original.items()) for name in sorted(fns - replacement.get(target, set()))]
