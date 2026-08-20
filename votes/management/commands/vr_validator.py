"""
Check the policy query against an independent count of votes in Python.
"""

from __future__ import annotations

import datetime
from math import isclose
from pathlib import Path
from typing import Any

from django.core.management.base import BaseCommand
from django.db.models import Q

import pandas as pd
import rich
from pydantic import BaseModel, computed_field
from tqdm import tqdm
from typing_extensions import Self

from ...consts import PolicyDirection, PolicyStrength, VotePosition
from ...models import (
    Chamber,
    Membership,
    Organization,
    Person,
    Policy,
    PolicyComparisonPeriod,
)
from ...populate.policycalc import PolicySelection, get_connected_duck
from ...populate.policycalc_query import bulk_policy_pivot_query


class Score(BaseModel):
    num_votes_same: float = 0.0
    num_strong_votes_same: float = 0.0
    num_votes_different: float = 0.0
    num_strong_votes_different: float = 0.0
    num_votes_absent: float = 0.0
    num_strong_votes_absent: float = 0.0
    num_votes_abstain: float = 0.0
    num_strong_votes_abstain: float = 0.0
    num_agreements_same: float = 0.0
    num_strong_agreements_same: float = 0.0
    num_agreements_different: float = 0.0
    num_strong_agreements_different: float = 0.0

    def __eq__(self, other: Self) -> bool:
        return not self.tol_errors(other)

    def tol_errors(self, other: Self) -> list[str]:
        """
        List vote counts that differ by more than the tolerance of 0.05.
        """
        errors: list[str] = []

        def tol(a: float, b: float) -> bool:
            return isclose(a, b, abs_tol=0.05)

        fields = [
            "num_votes_same",
            "num_strong_votes_same",
            "num_votes_different",
            "num_strong_votes_different",
            "num_votes_absent",
            "num_strong_votes_absent",
            "num_votes_abstain",
            "num_strong_votes_abstain",
            "num_agreements_same",
            "num_strong_agreements_same",
            "num_agreements_different",
            "num_strong_agreements_different",
        ]

        for field in fields:
            if not tol((o := getattr(self, field)), (t := getattr(other, field))):
                errors.append(f"{field} is not equal - {o} != {t}")

        return errors

    @computed_field
    @property
    def total_votes(self) -> float:
        return (
            self.num_votes_same
            + self.num_votes_different
            + self.num_votes_absent
            + self.num_strong_votes_same
            + self.num_strong_votes_different
            + self.num_strong_votes_absent
            + self.num_votes_abstain
            + self.num_strong_votes_abstain
        )

    def record_vote(
        self, vote: VotePosition, alignment: PolicyDirection, strength: PolicyStrength
    ) -> None:
        """
        Count one member's vote against the position taken by the policy.
        """
        if alignment == PolicyDirection.NEUTRAL:
            return
        aligned = (
            vote in (VotePosition.AYE, VotePosition.TELLAYE)
            and alignment == PolicyDirection.AGREE
        ) or (
            vote in (VotePosition.NO, VotePosition.TELLNO)
            and alignment == PolicyDirection.AGAINST
        )
        if strength == PolicyStrength.STRONG:
            if vote == VotePosition.ABSTAIN:
                self.num_strong_votes_abstain += 1
            elif vote == VotePosition.ABSENT:
                self.num_strong_votes_absent += 1
            elif aligned:
                self.num_strong_votes_same += 1
            else:
                self.num_strong_votes_different += 1
        elif vote == VotePosition.ABSTAIN:
            self.num_votes_abstain += 1
        elif vote == VotePosition.ABSENT:
            self.num_votes_absent += 1
        elif aligned:
            self.num_votes_same += 1
        else:
            self.num_votes_different += 1

    def reduce(self) -> Self:
        """
        Return each vote count as a fraction of the total for this division.
        """
        new = self.model_copy()
        total = new.total_votes
        new.num_votes_same /= total
        new.num_votes_different /= total
        new.num_votes_absent /= total
        new.num_strong_votes_same /= total
        new.num_strong_votes_different /= total
        new.num_strong_votes_absent /= total
        new.num_votes_abstain /= total
        new.num_strong_votes_abstain /= total
        if not isclose(new.total_votes, 1.0):
            raise ValueError(f"Total votes should be 1, not {self.total_votes}")
        return new

    def __add__(self: Self, other: Self) -> Self:
        if isinstance(other, Score):
            self.num_votes_same += other.num_votes_same
            self.num_strong_votes_same += other.num_strong_votes_same
            self.num_votes_different += other.num_votes_different
            self.num_strong_votes_different += other.num_strong_votes_different
            self.num_votes_absent += other.num_votes_absent
            self.num_strong_votes_absent += other.num_strong_votes_absent
            self.num_votes_abstain += other.num_votes_abstain
            self.num_strong_votes_abstain += other.num_strong_votes_abstain
        else:
            raise TypeError(f"Cannot add {type(self)} and {type(other)}")
        return self


class PolicyComparison(BaseModel):
    target_distribution: Score
    other_distribution: Score

    def __eq__(self, other: Self) -> bool:
        target_eq = self.target_distribution == other.target_distribution
        other_eq = self.other_distribution == other.other_distribution

        return target_eq and other_eq


def get_scores_slow(
    *,
    person_id: int,
    policy_id: int,
    party_id: int | None,
    period_id: int,
    chamber_id: int,
    debug: bool = False,
) -> PolicyComparison:
    """
    Count decisions one at a time using Django models to check the SQL calculation.
    """
    comparison_period = PolicyComparisonPeriod.objects.get(id=period_id)
    policy = Policy.objects.get(id=policy_id)
    party = Organization.objects.get(id=party_id) if party_id else None
    person = Person.objects.get(id=person_id)
    chamber = Chamber.objects.get(id=chamber_id)

    member_score = Score()

    def debug_print(*args: Any, **kwargs: Any):
        if debug:
            print(*args, **kwargs)

    # Include the member even if they have since changed party.
    party_members = Membership.objects.filter(chamber=chamber).filter(
        Q(effective_party=party) | Q(person=person)
    )
    party_members = pd.DataFrame(
        party_members.values("person_id", "start_date", "end_date")
    )

    mp_dates = Membership.objects.filter(person=person, chamber=chamber)
    mp_dates = pd.DataFrame(mp_dates.values("person_id", "start_date", "end_date"))

    def is_valid_date(date: datetime.date) -> bool:
        mask = (mp_dates["start_date"] <= date) & (mp_dates["end_date"] >= date)
        return mask.any()

    for decision_link in policy.agreement_links.all():
        if not is_valid_date(decision_link.decision.date):
            continue
        if not comparison_period.is_valid_date(decision_link.decision.date):
            continue
        if decision_link.decision.chamber != chamber:
            continue
        if decision_link.alignment == PolicyDirection.NEUTRAL:
            continue
        if decision_link.strength == PolicyStrength.STRONG:
            if decision_link.alignment == PolicyDirection.AGREE:
                member_score.num_strong_agreements_same += 1
            else:
                member_score.num_strong_agreements_different += 1
        else:
            if decision_link.alignment == PolicyDirection.AGREE:
                member_score.num_agreements_same += 1
            else:
                member_score.num_agreements_different += 1

    # Both records include the same agreements, even when their votes differ.
    other_score = member_score.model_copy(deep=True)

    for decision_link in policy.division_links.all():
        if decision_link.alignment == PolicyDirection.NEUTRAL:
            debug_print(f"policy neutral {decision_link.decision.id} - discarded")
            continue
        if decision_link.decision.chamber != chamber:
            debug_print("policy out of chamber - discarded")
            continue

        if not comparison_period.is_valid_date(decision_link.decision.date):
            debug_print("policy not in comparison period - discarded")
            debug_print(f"date is {decision_link.decision.date}")
            debug_print(
                f"period is {comparison_period.start_date} - {comparison_period.end_date}"
            )
            continue

        if not is_valid_date(decision_link.decision.date):
            debug_print("person not a member of this date")
            debug_print(f"date is {decision_link.decision.date}")
            continue

        votes = list(decision_link.decision.votes.all())
        if votes[0].division_id != decision_link.decision.id:
            raise ValueError("votes and division_id do not match")
        vote_lookup = {v.person.id: v for v in votes}
        date = decision_link.decision.date

        party_mask = (party_members["start_date"] <= date) & (
            party_members["end_date"] >= date
        )
        other_this_vote_score = Score()
        for voter_id in party_members.loc[party_mask, "person_id"]:
            vote = vote_lookup.get(voter_id)
            if vote is None:
                raise ValueError(
                    f"No vote for person {voter_id} in division {decision_link.decision_id}"
                )
            record = member_score if voter_id == person_id else other_this_vote_score
            record.record_vote(
                vote.vote, decision_link.alignment, decision_link.strength
            )

        # Give each division equal weight, even if the party changed size.
        if other_this_vote_score.total_votes > 0:
            other_score += other_this_vote_score.reduce()

    if other_score.total_votes == 0:
        other_score = member_score

    return PolicyComparison(
        target_distribution=member_score, other_distribution=other_score
    )


class ValidationResult(BaseModel):
    slow: PolicyComparison
    fast: PolicyComparison
    results_match: bool


def validate_approach(
    person_id: int,
    policy_id: int,
    party_id: int,
    chamber_id: int,
    period_id: int,
    debug: bool = False,
) -> ValidationResult:
    """
    Compare the SQL and Python vote counts for one member and comparison party.
    """

    selection = PolicySelection(
        person_ids=[person_id], chamber_id=chamber_id, party_id=party_id
    )
    with get_connected_duck() as duck:
        duck.compile(selection.query()).run()
        df = duck.compile(bulk_policy_pivot_query()).df()

    mask = (df["policy_id"] == policy_id) & (df["period_id"] == period_id)
    df = df[mask]

    records = df.set_index("is_target").to_dict("index")
    member = Score.model_validate(records.get(1, {}))
    fast_approach = PolicyComparison(
        target_distribution=member,
        other_distribution=Score.model_validate(records[0]) if 0 in records else member,
    )

    slow_approach = get_scores_slow(
        person_id=person_id,
        policy_id=policy_id,
        party_id=party_id,
        chamber_id=chamber_id,
        period_id=period_id,
        debug=debug,
    )

    result = slow_approach == fast_approach

    return ValidationResult(
        slow=slow_approach, fast=fast_approach, results_match=result
    )


def test_policy_sample(sample: int = 50, policy_id: int | None = None) -> bool:
    """
    Return True if any sampled voting record fails validation.
    """

    path = Path("data", "compiled", "relevant_person_policy_period.parquet")

    df = pd.read_parquet(path)

    if policy_id:
        df = df[df["policy_id"] == policy_id]

    df = df.sample(sample).fillna(0)

    has_errors = False

    for _, row in tqdm(df.iterrows(), total=len(df)):
        policy_id = int(row["policy_id"])
        person_id = int(row["person_id"])
        party_id = int(row["party_id"])
        chamber_id = int(row["chamber_id"])
        period_id = int(row["period_id"])

        result = validate_approach(
            person_id=person_id,
            policy_id=policy_id,
            party_id=party_id,
            chamber_id=chamber_id,
            period_id=period_id,
        )

        summary = {
            "policy_id": policy_id,
            "person_id": person_id,
            "party_id": party_id,
            "chamber_id": chamber_id,
            "period_id": period_id,
            "result": result.results_match,
        }

        if not result.results_match:
            rich.print(summary)
            has_errors = True

    if not has_errors:
        rich.print("[green]No errors found[/green]")
    return has_errors


class Command(BaseCommand):
    help = "Compare policy vote counts with an independent calculation in Python."
    message = ""

    def add_arguments(self, parser):
        parser.add_argument(
            "-q", "--quiet", action="store_true", help="Silence progress bars."
        )

        parser.add_argument(
            "--sample",
            type=int,
            help="Number of voting records to check (default 50).",
            nargs="?",
            default=50,
        )

        parser.add_argument(
            "--policy_id",
            type=int,
            help="Limit the sample to this policy ID.",
            nargs="?",
            default=None,
        )

    def handle(
        self,
        *args,
        sample: int = 50,
        policy_id: int | None = None,
        quiet: bool = False,
        **options,
    ):
        if not quiet:
            rich.print("[bold]Validating policy generation[/bold]")

        has_errors = test_policy_sample(sample=sample, policy_id=policy_id)

        if has_errors:
            raise ValueError("Errors found in policy generation")
