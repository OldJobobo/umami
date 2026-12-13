import json, re

MENU = "default/omarchy/omarchy-menu.jsonc"
_STRING = r'"(?:[^"\\]|\\.)*"'
_COMMENTS = re.compile(_STRING + r'|//[^\n]*|/\*.*?\*/', re.S)
_TRAILING = re.compile(_STRING + r'|,(?=\s*[\]}])', re.S)
_SPACE = re.compile(r"\s*")

class Outdated(ValueError): pass

def target(edit): return MENU if edit["type"] == "menu.add" else edit["file"]

def _unique(pairs):
  result = {}
  for key, value in pairs:
    if key in result: raise ValueError(f"duplicate JSON key {key!r}")
    result[key] = value
  return result

def _invalid(name): raise ValueError(f"invalid JSON constant {name}")

def _mask(match):
  return match[0] if match[0].startswith('"') else re.sub(r"[^\n]", " ", match[0])

def _parse(text, jsonc):
  clean = _TRAILING.sub(_mask, _COMMENTS.sub(_mask, text)) if jsonc else text
  decoder = json.JSONDecoder(object_pairs_hook=_unique, parse_constant=_invalid)
  obj = decoder.decode(clean)
  if not isinstance(obj, dict): raise ValueError("expected a JSON object")
  spans = {}
  pos = clean.index("{") + 1
  for key in obj:
    start = _SPACE.match(clean, pos).end()
    _, stop = decoder.raw_decode(clean, start)
    _, end = decoder.raw_decode(clean, _SPACE.match(clean, clean.index(":", stop) + 1).end())
    spans[key] = (start, end)
    pos = _SPACE.match(clean, end).end() + 1
  return obj, spans

def insert(text, edit):
  file, entries = target(edit), edit["entries"]
  jsonc = file.endswith(".jsonc")
  obj, spans = _parse(text, jsonc)
  if overlap := set(entries) & set(obj): raise Outdated(f"{file} already contains {', '.join(sorted(overlap))}")
  if (anchor := edit.get("before") or edit.get("after")) and anchor not in spans:
    raise Outdated(f"{file} no longer contains {anchor!r}")
  if file == MENU:
    for key in entries:
      parent, _, _ = key.rpartition(".")
      if parent and parent not in obj and parent not in entries: raise Outdated(f"{file} has no parent menu {parent!r}")
  def encode(value):
    if jsonc: return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2).replace("\n", "\n  ")
  block = ",\n  ".join(f"{encode(key)}: {encode(val)}" for key, val in entries.items())
  if not spans:
    pos = _COMMENTS.sub(_mask, text).rindex("}")
    addition = "\n  " + block + "\n"
  elif "before" in edit:
    pos = spans[anchor][0]
    addition = block + ",\n  "
  else:
    pos = spans[anchor or next(reversed(obj))][1]
    addition = ",\n  " + block
  updated = text[:pos] + addition + text[pos:]
  if _parse(updated, jsonc)[0] != {**obj, **entries}: raise ValueError(f"could not verify new entries in {file}")
  return updated
