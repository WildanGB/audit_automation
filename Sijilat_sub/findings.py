"""
Results of checks and rules, in one shape for the log, the GUI and the filing flow.

severity: block = the filing must not go ahead while it fails; warn = a person must acknowledge it;
          info = shown and logged only.
status:   pass, fail, or not_run (the check could not be done, e.g. a statement is scanned).
          A block check that did not run needs a person to verify the figures by hand.
"""
from dataclasses import dataclass, field, asdict
from typing import Literal

Severity = Literal["block", "warn", "info"]
Status = Literal["pass", "fail", "not_run"]


@dataclass
class Finding:
    id: str
    severity: Severity
    status: Status
    message: str
    source: str = ""        # where the rule or figure comes from (law article, MOIC page, PDF page)
    verified: bool = True   # False if the rule itself has not been confirmed against an official source
    figures: dict = field(default_factory=dict)

    @property
    def blocks(self) -> bool:
        """A failed block check stops the filing; no Yes button gets past it."""
        return self.severity == "block" and self.status == "fail"

    @property
    def needs_ack(self) -> bool:
        """A person must look at it before filing: a failed warning, or a block check that could not run."""
        return (self.severity == "warn" and self.status == "fail") or (
            self.severity == "block" and self.status == "not_run"
        )

    def as_dict(self) -> dict:
        return asdict(self)

    def line(self) -> str:
        tag = {"pass": "OK", "fail": self.severity.upper(), "not_run": "NOT RUN"}[self.status]
        suffix = "" if self.verified else " (rule not yet verified)"
        return f"[{tag}] {self.message}{suffix}"
