from dataclasses import asdict, dataclass

@dataclass(frozen=True)
class Issue:
  action: str
  reason: str
  status: str

class Actions(list):
  def __init__(self, lines=()):
    super().__init__(lines)
    self.issues = []

  def __iadd__(self, other):
    if isinstance(other, Actions): self.issues.extend(other.issues)
    return super().__iadd__(other)

  def fail(self, action: str, reason: str):
    self.issues.append(Issue(action, reason, "failed"))
    self.append(f"  FAILED    {action}: {reason}")

  def wait(self, action: str, reason: str):
    self.issues.append(Issue(action, reason, "pending"))
    self.append(f"  waiting   {action}: {reason}")

  @property
  def failures(self):
    return sum(issue.status == "failed" for issue in self.issues)

  @property
  def status(self):
    return "failed" if self.failures else "pending" if self.issues else "ok"

  def report(self):
    return {"status": self.status, "issues": [asdict(issue) for issue in self.issues]}
