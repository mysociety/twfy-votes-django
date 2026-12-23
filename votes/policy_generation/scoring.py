from __future__ import annotations

from dataclasses import dataclass
from typing import Generic, Protocol, TypeVar

import pandas as pd

ScoreType = TypeVar("ScoreType", float, pd.Series)


@dataclass
class ScoreFloatPair(Generic[ScoreType]):
    """
    Keep the weak and strong counts for one voting outcome together.
    """

    weak: ScoreType
    strong: ScoreType


class ScoringFuncProtocol(Protocol, Generic[ScoreType]):
    """
    Define the counts each policy scoring method accepts.
    """

    @staticmethod
    def score(
        *,
        votes_same: ScoreFloatPair[ScoreType],
        votes_different: ScoreFloatPair[ScoreType],
        votes_absent: ScoreFloatPair[ScoreType],
        votes_abstain: ScoreFloatPair[ScoreType],
        agreements_same: ScoreFloatPair[ScoreType],
        agreements_different: ScoreFloatPair[ScoreType],
    ) -> ScoreType: ...


def calculate_policy_score(
    votes_same: float,
    votes_different: float,
    votes_absent: float,
    votes_abstain: float,
    agreements_same: float,
    agreements_different: float,
) -> float:
    """
    Calculate the distance from a policy using only strong decisions.

    Disagreement costs ten points and abstention costs five. Absences limit
    how strongly we describe the record without adding points to the score.
    """
    available_points = 10 * (
        votes_same
        + votes_different
        + agreements_same
        + agreements_different
        + votes_abstain
    )
    if available_points == 0:
        return -1.0

    points = 10 * (votes_different + agreements_different) + 5 * votes_abstain
    score = points / available_points

    # More than one absence rules out describing the record as “consistently”.
    if votes_absent > 1:
        if score <= 0.05:
            score = 0.06
        elif score >= 0.95:
            score = 0.94

    # Missing at least a third of divisions also rules out “almost always”.
    # Round only the comparisons because party fractions can sum in any order.
    divisions = votes_same + votes_different + votes_absent + votes_abstain
    if votes_absent > 0 and round(votes_absent, 12) >= round(divisions / 3, 12):
        if round(score, 12) <= 0.15:
            score = 0.16
        elif round(score, 12) >= 0.85:
            score = 0.84

    return score


class SimplifiedScore(ScoringFuncProtocol, Generic[ScoreType]):
    @staticmethod
    def score(
        *,
        votes_same: ScoreFloatPair[ScoreType],
        votes_different: ScoreFloatPair[ScoreType],
        votes_absent: ScoreFloatPair[ScoreType],
        votes_abstain: ScoreFloatPair[ScoreType],
        agreements_same: ScoreFloatPair[ScoreType],
        agreements_different: ScoreFloatPair[ScoreType],
    ) -> ScoreType:
        """
        Apply the same scoring rules to a single record or a series of records.
        """
        counts = [
            votes_same.strong,
            votes_different.strong,
            votes_absent.strong,
            votes_abstain.strong,
            agreements_same.strong,
            agreements_different.strong,
        ]
        if isinstance(votes_same.strong, pd.Series):
            frame = pd.concat(counts, axis=1)
            return pd.Series(
                [
                    calculate_policy_score(*row)
                    for row in frame.itertuples(index=False, name=None)
                ],
                index=frame.index,
                dtype=float,
            )
        return calculate_policy_score(*counts)
