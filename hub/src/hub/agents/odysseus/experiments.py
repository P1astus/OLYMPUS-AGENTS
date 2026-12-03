"""Run a single whitelisted strategy change against a measured baseline."""

from datetime import datetime, timedelta
from math import isclose

from pydantic import BaseModel, StrictBool, StrictFloat, StrictInt
from sqlmodel import Session, select

from . import constitution
from .metrics import average_scorecard, completed_research, nights_between
from .settings import NonBlank
from .store import OdysseusExperiment
from .strategy import valid_knob


class ExperimentProposal(BaseModel):
    knob: NonBlank
    new_value: StrictInt | StrictFloat | StrictBool | str | list[str] | None
    hypothesis: NonBlank
    expected_effect: NonBlank


def running_experiment(db: Session) -> OdysseusExperiment | None:
    return db.exec(select(OdysseusExperiment).where(OdysseusExperiment.status == "running").limit(1)).first()


def experiment_data(row: OdysseusExperiment) -> dict:
    return row.model_dump(mode="json")


def finish_experiment(
    db: Session, row: OdysseusExperiment, strategy: dict, now: datetime,
) -> tuple[dict, str]:
    nights = [night for night in nights_between(db, row.started_at, now)
              if night.context.get("experiment_id") == row.id and completed_research(night)]
    if len(nights) < constitution.EXPERIMENT_NIGHTS:
        return strategy, f"Experiment still running · {len(nights)} completed nights."
    card = average_scorecard(nights[:constitution.EXPERIMENT_NIGHTS])
    row.result_score = card["score"]
    breaches = {
        name: card["metrics"][name] - row.data["baseline_metrics"][name]
        for name, threshold in constitution.EXPERIMENT_GUARDS.items()
        if (delta := card["metrics"][name] - row.data["baseline_metrics"][name]) > threshold
        and not isclose(delta, threshold)
    }
    gain = row.result_score - row.baseline_score
    required = abs(row.baseline_score) * constitution.EXPERIMENT_KEEP_MIN_GAIN
    enough_gain = gain > 0 and (gain >= required or isclose(gain, required))
    row.status = "kept" if enough_gain and not breaches else "reverted"
    row.data = row.data | {
        "result_metrics": card["metrics"], "guard_breaches": breaches, "gain": gain,
        "completed_at": now.isoformat(),
    }
    outcome = f"{row.status.capitalize()} {row.knob} · mean score {row.baseline_score:.3f} → {row.result_score:.3f}."
    if breaches:
        outcome += " Guard thresholds exceeded for " + ", ".join(breaches) + "."
    if not enough_gain:
        outcome += " Score gain was below the required improvement."
    if row.status == "reverted":
        strategy = dict(strategy)
        if row.old is None:
            strategy.pop(row.knob, None)
        else:
            strategy[row.knob] = row.old
    return strategy, outcome


def start_experiment(
    db: Session, proposal: ExperimentProposal | None, strategy: dict, baseline: dict, now: datetime,
) -> tuple[dict, str]:
    if proposal is None:
        return strategy, "No new experiment proposed."
    if not valid_knob(proposal.knob, proposal.new_value):
        return strategy, f"Rejected an invalid strategy experiment for {proposal.knob}."
    old = strategy.get(proposal.knob)
    if proposal.new_value == old:
        return strategy, f"No change proposed for {proposal.knob}."
    if baseline["nights"] < constitution.EXPERIMENT_NIGHTS:
        return strategy, "Collecting a full baseline before starting an experiment."
    db.add(OdysseusExperiment(
        **proposal.model_dump(exclude={"new_value"}), old=old, new=proposal.new_value,
        started_at=now, ends_at=now + timedelta(days=constitution.EXPERIMENT_NIGHTS),
        baseline_score=baseline["score"], data={"baseline_metrics": baseline["metrics"]},
    ))
    return {**strategy, proposal.knob: proposal.new_value}, (
        f"Started {proposal.knob} · {proposal.hypothesis} Expected effect · {proposal.expected_effect}"
    )
