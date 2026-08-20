from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import duckdb
import pytest

from twfy_votes.helpers.duck import DuckResponse
from twfy_votes.helpers.duck.core import ConnectedDuckQuery
from votes.consts import PolicyDirection, PolicyStrength, VotePosition
from votes.management.commands.vr_validator import Score
from votes.populate.policycalc import PolicySelection, write_policy_distributions
from votes.populate.policycalc_query import (
    bulk_policy_pivot_query,
    scored_bulk_policy_query,
)
from votes.populate.prep_policycalc import collective_relevant


@pytest.fixture
def db() -> Iterator[duckdb.DuckDBPyConnection]:
    """
    Set up the inputs for one member, one chamber and one comparison period.
    """
    with duckdb.connect() as db:
        db.execute("""
            create table pd_memberships as
                select 1 id, 1 person_id, 1 chamber_id,
                       date '2000-01-01' start_date, date '2030-01-01' end_date;
            create table relevant_person_policy_period as
                select 1 person_id, 1 chamber_id, 10 party_id, 1 policy_id, 1 period_id;
            create temp view selected_targets as
                select distinct person_id, chamber_id, party_id: coalesce(party_id, 0)
                from relevant_person_policy_period;
            create table policy_hash as select 1 policy_id, 'first' policy_hash;
            create table policy_divisions_relevant (
                id int, chamber_id int, policy_id int, period_id int, date date,
                division_year int, strong_int int, agree_int int
            );
            create table policy_votes_relevant (
                division_id int, person_id int, effective_party_id int,
                effective_vote_int int, abstain_int int, absent_int int
            );
            create table policy_agreements_relevant (
                id int, chamber_id int, policy_id int, period_id int, date date,
                strong_int int, agree_int int
            );
            create view policy_collective_relevant as
                select distinct person_id, decision_id: id
                from policy_agreements_relevant cross join (select 1 person_id);
        """)
        yield db


def test_shared_agreement(db: duckdb.DuckDBPyConnection) -> None:
    db.execute(f"""
        insert into policy_hash values (2, 'second');
        insert into policy_agreements_relevant values
            (42, 1, 1, 1, '2020-01-01', 1, 1),
            (42, 1, 2, 1, '2020-01-01', 1, 0);
        create table pw_agreement as select 42 id, 1 chamber_id, date '2020-01-01' as date;
        create table policy_agreements as select decision_id: id from policy_agreements_relevant;
        create or replace view policy_collective_relevant as {collective_relevant.query};
    """)
    assert db.execute(f"""
        select policy_id, is_target, num_strong_agreements_same,
               num_strong_agreements_different, distance_score
        from ({scored_bulk_policy_query()}) order by policy_id
    """).fetchall() == [(1, 1, 1, 0, 0), (2, 1, 0, 1, 1)]


def test_party_change(db: duckdb.DuckDBPyConnection) -> None:
    db.execute("""
        insert into policy_divisions_relevant values
            (1, 1, 1, 1, '2020-01-01', 2020, 1, 1),
            (2, 1, 1, 1, '2021-01-01', 2021, 1, 0);
        insert into policy_votes_relevant values
            (1, 1, 10, 1, 0, 0), (1, 2, 10, -1, 0, 0), (1, 3, 10, 0, 1, 0),
            (2, 1, 20, -1, 0, 0), (2, 2, 10, -1, 0, 0);
        insert into policy_agreements_relevant values (42, 1, 1, 1, '2019-01-01', 1, 0);
    """)
    rows = db.execute(f"""
        select is_target, num_strong_votes_same, num_strong_votes_different,
               num_strong_votes_abstain, num_strong_agreements_different,
               start_year, end_year, distance_score
        from ({scored_bulk_policy_query()}) order by is_target
    """).fetchall()
    assert rows == [
        (0, 1, 0.5, 0.5, 1, 2019, 2021, 1.75 / 3),
        (1, 2, 0, 0, 1, 2019, 2021, 1 / 3),
    ]


@pytest.mark.parametrize(
    "present, absent, vote, expected",
    [
        (0, 1, 1, -1),
        (2, 1, 1, 0.16),
        (2, 1, -1, 0.84),
        (3, 1, 1, 0),
        (5, 2, 1, 0.06),
        (5, 2, -1, 0.94),
    ],
)
def test_single_member_party(
    db: duckdb.DuckDBPyConnection, present: int, absent: int, vote: int, expected: float
) -> None:
    db.execute(f"""
        insert into policy_divisions_relevant
            select i, 1, 1, 1, date '2020-01-01', 2020, 1, 1
            from range({present + absent}) as divisions(i);
        insert into policy_votes_relevant
            select id, 1, 10, if(id < {present}, {vote}, 0), 0, (id >= {present})::int
            from policy_divisions_relevant;
    """)
    assert db.execute(f"""
        select is_target, distance_score from ({scored_bulk_policy_query()})
    """).fetchall() == [(1, expected)]


def test_agreement_stays_in_its_chamber(db: duckdb.DuckDBPyConnection) -> None:
    db.execute("""
        insert into relevant_person_policy_period values (1, 2, 10, 1, 1);
        insert into policy_agreements_relevant values (42, 1, 1, 1, '2020-01-01', 1, 1);
    """)
    assert db.execute(
        f"select chamber_id from ({scored_bulk_policy_query()})"
    ).fetchall() == [(1,)]


def test_partial_update_keeps_unselected_records(
    db: duckdb.DuckDBPyConnection, tmp_path: Path
) -> None:
    db.execute("""
        drop view selected_targets;
        insert into relevant_person_policy_period values
            (2, 1, null, 2, 1), (1, 2, 20, 2, 1);
        insert into policy_hash values (2, 'second');
        insert into policy_agreements_relevant values
            (42, 1, 1, 1, '2020-01-01', 1, 1),
            (43, 1, 2, 1, '2020-01-01', 1, 1),
            (44, 2, 2, 1, '2020-01-01', 1, 1);
        create or replace view policy_collective_relevant as
            select * from (values (1, 42), (2, 43), (1, 44)) v(person_id, decision_id);
    """)
    connection = ConnectedDuckQuery(db, DuckResponse)
    dest = tmp_path / "scores.parquet"

    def refresh(selection: PolicySelection = PolicySelection()) -> int:
        return write_policy_distributions(
            connection, dest, selection, update_from_hash=True
        )

    assert refresh() == 3
    assert refresh() == 0
    db.execute("update policy_hash set policy_hash = 'changed'")
    assert refresh(PolicySelection(policy_ids=[1])) == 3
    assert db.execute(f"""
        select person_id, chamber_id, party_id, policy_hash
        from '{dest}' order by person_id, chamber_id
    """).fetchall() == [
        (1, 1, 10, "changed"),
        (1, 2, 20, "second"),
        (2, 1, None, "second"),
    ]
    assert refresh() == 3
    assert refresh() == 0
    assert refresh(PolicySelection(person_ids=[])) == 0
    assert refresh(PolicySelection(person_ids=[2])) == 3


def test_missing_vote_does_not_hide_agreement(db: duckdb.DuckDBPyConnection) -> None:
    db.execute("""
        insert into policy_agreements_relevant values (42, 1, 1, 1, '2020-01-01', 1, 1);
        insert into policy_divisions_relevant values (1, 1, 1, 1, '2020-01-01', 2020, 1, 1);
        insert into policy_votes_relevant values (1, 2, 10, -1, 0, 0);
    """)
    assert db.execute(f"""
        select is_target, distance_score from ({scored_bulk_policy_query()})
        order by is_target
    """).fetchall() == [(0, 0.5), (1, 0)]


def test_division_in_two_policies_and_periods(db: duckdb.DuckDBPyConnection) -> None:
    db.execute("""
        insert into policy_hash values (2, 'second');
        insert into policy_divisions_relevant values
            (1, 1, 1, 1, '2020-01-01', 2020, 1, 1),
            (1, 1, 1, 2, '2020-01-01', 2020, 1, 1),
            (1, 1, 2, 1, '2020-01-01', 2020, 1, 0);
        insert into policy_votes_relevant values
            (1, 1, 10, 1, 0, 0), (1, 2, 10, -1, 0, 0), (1, 3, 10, 0, 0, 1);
    """)
    assert db.execute(f"""
        select policy_id, period_id, is_target, division_ids, num_comparators, distance_score
        from ({scored_bulk_policy_query()}) order by policy_id, period_id, is_target
    """).fetchall() == [
        (1, 1, 0, [1], [2], 0.84),
        (1, 1, 1, [1], [1], 0),
        (1, 2, 0, [1], [2], 0.84),
        (1, 2, 1, [1], [1], 0),
        (2, 1, 0, [1], [2], 0.16),
        (2, 1, 1, [1], [1], 1),
    ]


def test_validator_includes_agreements_without_divisions(
    db: duckdb.DuckDBPyConnection,
) -> None:
    db.execute("""
        insert into policy_agreements_relevant values (42, 1, 1, 1, '2020-01-01', 1, 1);
    """)
    records = db.execute(bulk_policy_pivot_query()).df().to_dict("records")
    assert len(records) == 1
    score = Score.model_validate(records[0])
    assert score == Score(num_strong_agreements_same=1)
    assert score != Score()


def test_validator_classifies_tellers_abstentions_and_absences() -> None:
    record = Score()
    record.record_vote(
        VotePosition.TELLNO, PolicyDirection.AGAINST, PolicyStrength.STRONG
    )
    record.record_vote(
        VotePosition.TELLAYE, PolicyDirection.AGAINST, PolicyStrength.WEAK
    )
    record.record_vote(
        VotePosition.ABSTAIN, PolicyDirection.AGREE, PolicyStrength.STRONG
    )
    record.record_vote(VotePosition.ABSENT, PolicyDirection.AGREE, PolicyStrength.WEAK)
    assert record == Score(
        num_strong_votes_same=1,
        num_votes_different=1,
        num_strong_votes_abstain=1,
        num_votes_absent=1,
    )
