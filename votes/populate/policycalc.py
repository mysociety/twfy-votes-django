"""
Calculate policy scores and load the voting records into PostgreSQL.
"""

from __future__ import annotations

import datetime
from pathlib import Path
from typing import NamedTuple

from django.conf import settings

import rich

from twfy_votes.helpers.duck import DuckQuery, DuckResponse
from twfy_votes.helpers.duck.core import ConnectedDuckQuery
from votes.models import VoteDistribution
from votes.policy_generation.scoring import calculate_policy_score

from .policycalc_query import SCORED_QUERY
from .register import ImportOrder, import_register

duck = DuckQuery(postgres_database_settings=settings.DATABASES["default"])
duck.python_function(calculate_policy_score)

BASE_DIR = Path(settings.BASE_DIR)
compiled_dir = Path(BASE_DIR, "data", "compiled")


@duck.as_source
class policy_divisions_relevant:
    source = compiled_dir / "policy_divisions_relevant.parquet"


@duck.as_source
class policy_agreements_relevant:
    source = compiled_dir / "policy_agreements_relevant.parquet"


@duck.as_source
class policy_votes_relevant:
    source = compiled_dir / "policy_votes_relevant.parquet"


@duck.as_source
class policy_collective_relevant:
    source = compiled_dir / "policy_collective_relevant.parquet"


@duck.as_alias
class pd_memberships_source:
    alias_for = "postgres_db.votes_membership"


@duck.as_source
class relevant_person_policy_period:
    source = compiled_dir / "relevant_person_policy_period.parquet"


@duck.as_table
class pd_memberships:
    query = """
    select person_id, chamber_id, start_date, end_date from pd_memberships_source
    where person_id in (select distinct person_id from relevant_person_policy_period)
    """


@duck.as_alias
class policies:
    alias_for = "postgres_db.votes_policy"


compiled_policy_output = compiled_dir / "policy_calc_to_load.parquet"


@duck.as_view
class policy_hash:
    query = "select policy_id: id, policy_hash from policies"


def get_connected_duck() -> ConnectedDuckQuery[DuckResponse]:
    connected = DuckQuery.connect()
    # Leave room for the rest of the worker when DuckDB groups votes in memory.
    connected.connection.execute("set memory_limit = '2.5GB'")
    connected.compile(duck).run()
    return connected


class PolicySelection(NamedTuple):
    """
    Restrict the records used to choose targets, before counting any decisions.
    """

    person_ids: list[int] | None = None
    policy_ids: list[int] | None = None
    chamber_id: int | None = None
    party_id: int | None = None

    def query(self, *, changed_only: bool = False) -> str:
        filters: list[str] = []
        if self.person_ids is not None:
            filters.append(f"person_id in {[int(i) for i in self.person_ids]}")
        if self.policy_ids is not None:
            filters.append(f"policy_id in {[int(i) for i in self.policy_ids]}")
        if self.chamber_id is not None:
            filters.append(f"chamber_id = {int(self.chamber_id)}")
        if self.party_id is not None:
            filters.append(f"coalesce(party_id, 0) = {int(self.party_id)}")
        if changed_only:
            filters.append("person_id in (select person_id from changed_people)")

        where = " and ".join(filters) or "true"
        return f"""
            create or replace temp table selected_targets as
            select distinct
                person_id,
                chamber_id: chamber_id::integer,
                party_id: coalesce(party_id, 0)::integer
            from relevant_person_policy_period
            where {where}
        """


CHANGED_PEOPLE = """
create or replace temp view changed_people as
select distinct expected.person_id
from relevant_person_policy_period as expected
join policy_hash as current using (policy_id)
-- Filter first so DuckDB can use a hash join on the record keys.
anti join (select * from previous_results where is_target = 1) as saved
  on saved.person_id = expected.person_id
 and saved.chamber_id = expected.chamber_id
 and saved.party_id is not distinct from expected.party_id
 and saved.period_id = expected.period_id
 and saved.policy_id = expected.policy_id
 and saved.policy_hash = current.policy_hash
"""


def write_policy_distributions(
    connection: ConnectedDuckQuery[DuckResponse],
    destination: Path,
    selection: PolicySelection,
    *,
    update_from_hash: bool,
) -> int:
    """
    Recalculate all policies for the selected targets and return the file's row count.

    On a partial update, use the same targets to replace the old records.
    Explicit person IDs force a refresh even if their policy hashes match.
    """
    merge = update_from_hash and destination.exists()
    changed_only = merge and selection.person_ids is None
    if merge:
        connection.compile(
            f"create or replace temp view previous_results as from '{destination}'"
        ).run()
    if changed_only:
        connection.compile(CHANGED_PEOPLE).run()

    connection.compile(selection.query(changed_only=changed_only)).run()
    if not connection.compile("select exists(from selected_targets)").bool():
        return 0

    results = f"""
        select scored.* exclude (party_id), party_id: nullif(scored.party_id, 0)
        from ({SCORED_QUERY}) as scored
    """
    if merge:
        results += """
            union all by name
            select saved.* exclude (id)
            from previous_results as saved
            anti join selected_targets as targets
              on targets.person_id = saved.person_id
             and targets.chamber_id = saved.chamber_id
             and targets.party_id = coalesce(saved.party_id, 0)
        """

    query = f"select id: row_number() over (), * from ({results})"
    temporary = destination.with_suffix(".tmp.parquet")
    # Zstandard keeps the per-division lists compact without sorting the rows.
    count = connection.compile(
        f"copy ({query}) to '{temporary}' (format parquet, compression zstd)"
    ).int()
    temporary.replace(destination)
    return count


def generate_policy_distributions(
    update_from_hash: bool = False,
    person_ids: list[int] | None = None,
    policy_ids: list[int] | None = None,
    quiet: bool = False,
) -> int:
    """
    Write the selected voting records to Parquet. Return zero if nothing changed.
    """
    with get_connected_duck() as connection:
        return write_policy_distributions(
            connection,
            compiled_policy_output,
            PolicySelection(person_ids=person_ids, policy_ids=policy_ids),
            update_from_hash=update_from_hash,
        )


@import_register.register("policycalc", group=ImportOrder.POLICYCALC)
def run_policy_calculations(
    quiet: bool = False, update_since: datetime.date | None = None
) -> None:
    partial_update = update_since is not None

    sources = [
        policy_divisions_relevant,
        policy_agreements_relevant,
        policy_votes_relevant,
        policy_collective_relevant,
        relevant_person_policy_period,
    ]

    for s in sources:
        if s.source.exists() is False:
            raise ValueError(f"{s.source} not present")

    count = generate_policy_distributions(update_from_hash=partial_update, quiet=quiet)

    if not quiet:
        rich.print(f"Calculated [green]{count}[/green] policy distributions")

    if count:
        count = VoteDistribution.replace_with_parquet(compiled_policy_output)

    if not quiet:
        rich.print(
            f"Created [green]{count}[/green] policy distributions in the database"
        )
