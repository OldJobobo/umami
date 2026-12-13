import subprocess
from pathlib import Path

VERSION = "0.2.0"

def identity() -> dict:
  root = Path(__file__).resolve().parent.parent
  marker = root / "BUILD"
  if marker.is_file():
    package, revision = marker.read_text().strip().split()
    return {"version": package, "revision": revision}
  revision = "unknown"
  if (root / ".git").exists():
    try:
      result = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True)
      if not result.returncode: revision = result.stdout.strip()
    except OSError: pass
  return {"version": VERSION, "revision": revision}
