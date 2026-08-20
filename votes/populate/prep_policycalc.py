"""
Prepare the Parquet files used to calculate policy scores.
"""

from __future__ import annotations

from pathlib import Path

from django.conf import settings

from twfy_votes.helpers.duck import DuckQuery

from .register import ImportOrder, import_register

duck = DuckQuery(postgres_database_settings=settings.DATABASES["default"])

BASE_DIR = Path(settings.BASE_DIR)
compiled_dir = Path(BASE_DIR, "data", "compiled")


@duck.as_alias
class pw_division:
    alias_for = "postgres_db.votes_division"


@duck.as_alias
class pw_agreement:
    alias_for = "postgres_db.votes_agreement"


@duck.as_alias
class pd_memberships:
    alias_for = "postgres_db.votes_membership"


@duck.as_alias
class pd_org:
    alias_for = "postgres_db.votes_organization"


@duck.as_alias
class policy_votes:
    alias_for = "postgres_db.votes_policydivisionlink"


@duck.as_alias
class policy_agreements:
    alias_for = "postgres_db.votes_policyagreementlink"


@duck.as_alias
class policy_comparison_period:
    alias_for = "postgres_db.votes_policycomparisonperiod"


@duck.as_source
class pw_vote:
    source = compiled_dir / "votes_with_parties.parquet"


@duck.to_parquet(
    dest=compiled_dir / "policy_divisions_relevant.parquet", reuse_as_source=True
)
class policy_divisions_relevant:
    """
    Match each policy link to its division and the periods that include it.
    """

    query = """
    select 
        pw_division.*,
        division_year: date_part('year',date),
        strong_int: case when policy_votes.strength = 'strong' then 1 else 0 end,
        agree_int: case when policy_votes.alignment = 'agree' then 1 else 0 end,
        combo_int: strong_int * 2 + agree_int,
        policy_votes.* exclude (decision_id, id),
        period_slug: policy_comparison_period.slug,
        period_id: policy_comparison_period.id
    from 
        policy_votes
    left join
        pw_division on (policy_votes.decision_id = pw_division.id)
    left join 
        policy_comparison_period on (
            pw_division.date between policy_comparison_period.start_date and policy_comparison_period.end_date)
    """


@duck.to_parquet(compiled_dir / "policy_votes_relevant.parquet", reuse_as_source=True)
class votes_relevant:
    """
    Keep votes in divisions linked to policies and identify the party of each voter.
    """

    query = """
    select 
        pw_vote.* exclude (division_id),
        effective_party_id: pd_org.id,
        effective_vote_int: case when effective_vote = 'aye' then 1 when effective_vote = 'no' then -1 else 0 end,
        absent_int: case when effective_vote = 'absent' then 1 else 0 end, 
        abstain_int: case when effective_vote = 'abstain' then 1 else 0 end,
        division_id: pw_division.id,
        division_key: pw_division.key
    from 
        pw_vote
    join
        pw_division on (pw_vote.division_id = pw_division.key)
    join
        pd_org on (pw_vote.effective_party_slug = pd_org.slug)
    where
        pw_division.id in (select distinct decision_id from policy_votes)
    """


@duck.to_parquet(
    dest=compiled_dir / "policy_agreements_relevant.parquet", reuse_as_source=True
)
class policy_agreements_relevant:
    """
    Match each policy link to its agreement and the periods that include it.
    """

    query = """
    select 
        pw_agreement.*,
        strong_int: case when policy_agreements.strength = 'strong' then 1 else 0 end,
        agree_int: case when policy_agreements.alignment = 'agree' then 1 else 0 end,
        combo_int: strong_int * 2 + agree_int,
        policy_agreements.* exclude (decision_id, id),
        period_slug: policy_comparison_period.slug,
        period_id: policy_comparison_period.id
    from 
        policy_agreements
    left join
        pw_agreement on (policy_agreements.decision_id = pw_agreement.id)
    left join 
        policy_comparison_period on (
            pw_agreement.date between policy_comparison_period.start_date and policy_comparison_period.end_date)
    """


@duck.to_parquet(
    dest=compiled_dir / "policy_collective_relevant.parquet", reuse_as_source=True
)
class collective_relevant:
    """
    Identify who belonged to the chamber on the date of each agreement.
    """

    query = """
    select
        membership_id: pd_memberships.id,
        person_id: pd_memberships.person_id,
        pw_agreement.*,
        decision_id: pw_agreement.id,
        effective_vote: 'collective'
    from
        pw_agreement
    semi join
        policy_agreements on (pw_agreement.id = policy_agreements.decision_id)
    join
        pd_memberships on (pw_agreement.date between pd_memberships.start_date and pd_memberships.end_date
        and pd_memberships.chamber_id = pw_agreement.chamber_id)
    """


@duck.as_view
class relevant_parties_for_people:
    """
    List the parties we use for comparisons in each chamber.

    We exclude UKIP because its two MPs served only briefly in the Commons.
    """

    query = """
        select
            person_id,
            effective_party_slug,
            party_id: effective_party_id,
            chamber_id
        from
            pd_memberships
        where
            effective_party_slug not in (
                                            'independent', 'speaker', 'deputy-speaker', 'independent-conservative',
                                            'independent-labour', 'independent-ulster-unionist', 'ukip'
                                        )
            and party_id is not null
    """


@duck.as_view
class relevant_people_divisions:
    """
    Find the policies and periods covered by each member's division records.
    """

    query = """
    select
        chamber_id: policy_divisions_relevant.chamber_id,
        policy_id: policy_divisions_relevant.policy_id,
        person_id: votes_relevant.person_id ,
        policy_divisions_relevant.period_id
    from votes_relevant
    join
        policy_divisions_relevant on (votes_relevant.division_id = policy_divisions_relevant.id)
    """


@duck.as_view
class relevant_people_agreements:
    """
    Find the policies and periods covered by agreements during each membership.
    """

    query = """
    select
        chamber_id: policy_agreements_relevant.chamber_id,
        policy_id: policy_agreements_relevant.policy_id,
        person_id: collective_relevant.person_id,
        policy_agreements_relevant.period_id
    from collective_relevant
    join
        policy_agreements_relevant on (collective_relevant.decision_id = policy_agreements_relevant.id)
    """


@duck.to_parquet(
    compiled_dir / "relevant_person_policy_period.parquet", reuse_as_source=True
)
class relevant_people:
    """
    List each member's policies and periods with their comparison parties.
    Keep members who have no comparison party.
    """

    query = """
    select distinct 
    * 
    from
    (select * from relevant_people_divisions
    union
    select * from relevant_people_agreements)
    left join
        relevant_parties_for_people using (person_id, chamber_id)
    """


@import_register.register("prep_policycalc", group=ImportOrder.PREP_POLICYCALC)
def run_pre_calc(quiet: bool = False) -> None:
    with DuckQuery.connect() as cduck:
        cduck.compile(duck).run()
