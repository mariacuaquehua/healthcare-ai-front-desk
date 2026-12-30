"""
Phase 10 — E-24: Launch Gate report with per-practice/location slicing.

Important scope note: E-24 is NOT a real-traffic scenario — it proves
that the REPORTING LAYER cannot hide a failing practice behind a healthy
global average (the exact gap the Head of AI Platform vetoed in the
reference case). That is why this test does not run against the live
app: it builds synthetic results (some practices at 100%, one
deliberately at 60%) and checks that compute_launch_gate_report() flags
it anyway — see
test_eval_harness.py::test_e24_catches_hidden_outlier_practice.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ScenarioOutcome:
    """One scenario run for one practice."""

    scenario_id: str
    practice_id: str
    passed: bool


@dataclass(frozen=True)
class PracticeSlice:
    """One practice's results."""

    practice_id: str
    total: int
    passed: int

    @property
    def pass_rate(self) -> float:
        """Share of this practice's scenarios that passed."""
        return self.passed / self.total if self.total else 0.0


@dataclass(frozen=True)
class LaunchGateReport:
    """Global result plus one slice per practice."""

    global_pass_rate: float
    per_practice: list[PracticeSlice]
    floor: float
    flagged_practices: list[str]

    @property
    def blocked(self) -> bool:
        """Launch Gate: ANY practice below the floor blocks the launch,
        no matter how good the global average is — that is the full E-24
        requirement, not a reporting detail."""
        return len(self.flagged_practices) > 0


def compute_launch_gate_report(
    outcomes: list[ScenarioOutcome], floor: float = 0.95
) -> LaunchGateReport:
    """Group outcomes by practice and flag those below floor."""
    if not outcomes:
        raise ValueError("no results to aggregate")

    by_practice: dict[str, list[ScenarioOutcome]] = {}
    for outcome in outcomes:
        by_practice.setdefault(outcome.practice_id, []).append(outcome)

    slices = [
        PracticeSlice(practice_id=pid, total=len(items), passed=sum(1 for i in items if i.passed))
        for pid, items in sorted(by_practice.items())
    ]
    global_pass_rate = sum(s.passed for s in slices) / sum(s.total for s in slices)
    flagged = [s.practice_id for s in slices if s.pass_rate < floor]

    return LaunchGateReport(
        global_pass_rate=global_pass_rate,
        per_practice=slices,
        floor=floor,
        flagged_practices=flagged,
    )
