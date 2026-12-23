"""
This file compiles a policy comparison query to calculate voting
comparisons with parties.

What we want to produce
-----------------------
The importer in policycalc.py gives us a table called selected_targets.
Each target is a person, a chamber and a party to compare them with. For
each target, policy and comparison period we produce up to two rows.

* is_target = 1 records how the member voted.
* is_target = 0 records how the other members of the comparison party voted.

Both rows carry the target's person_id. For example, two members of the same
party can have different comparison rows because we leave out a different
person each time. Each row gets its own distance_score. A score of 0 means
complete agreement with the policy, 1 means complete disagreement and -1
means there was nothing to score.

How to read the query
---------------------
Each class decorated with @duck.as_cte defines a common table expression
(CTE). You can read these as named steps in one SQL query. The two SELECTs
at the bottom use the same steps but return different parts of the result.

1. Find the divisions the member could take part in.

   A division is a decision with a recorded vote. eligible_divisions uses
   dates of chamber membership, so we can compare someone who changed party
   with either party over their whole time in the chamber. member_votes
   looks up their vote before matching the division to each relevant policy
   and period. An aye can support one policy and oppose another.

2. Count the member and the rest of the party separately.

   target_by_division records whether the member voted with the policy,
   voted against it, abstained or was absent.
   A missing vote row leaves us with no individual result for that division.

   To avoid counting the same party's votes for every member, we calculate
   party_division_votes once per party and division. party_contributions
   works out which votes supported the policy and whether the totals include
   the member. comparison_by_division subtracts their contribution if so.
   If nobody else remains, we omit that division from the comparison.

3. Give each division equal weight, then add up the divisions.

   target_comparison and party_comparison share the SQL template
   COMPARISON_AGGREGATION. For each division it divides each count by the
   number of people contributing to that record, then sums the fractions
   by policy and period. For the member the denominator is always one. If
   six of ten other party members voted with the policy, the comparison
   gains 0.6 votes in favour. A split of 60 out of 100 contributes the same
   amount. We keep separate totals for strong and weak policy links.

4. Include decisions made without a division.

   When the chamber agrees collectively, there are no individual votes to
   compare. target_agreements counts those decisions during the member's
   time in the chamber. combined_divisions_and_agreements adds the same
   agreement counts to both records.
   The full join keeps the member's record even if there were only
   agreements. The left join adds agreements to a party comparison only
   where a division has already given us one.

5. Return the counts or calculate a score.

   results fills missing counts with zero and finds the first and last
   years covered by either kind of decision. VALIDATION_QUERY returns the
   counts for comparison with the independent Python calculation in
   vr_validator.py. SCORED_QUERY passes the strong counts to the Python
   function calculate_policy_score and includes the policy hash so the
   importer can tell when a policy has changed.
"""

from __future__ import annotations

from twfy_votes.helpers.duck import DuckQuery

duck = DuckQuery()


@duck.as_cte()
class eligible_divisions:
    """
    Find each division once, even if several policies or periods include it.
    A change of party does not interrupt membership of the chamber.
    """

    query = """
    select targets.*, division_id: divisions.id
    from selected_targets as targets
    join pd_memberships as memberships using (person_id, chamber_id)
    join (
        select distinct id, chamber_id, date from policy_divisions_relevant
    ) as divisions
      on divisions.chamber_id = targets.chamber_id
     and divisions.date between memberships.start_date and memberships.end_date
    """


@duck.as_cte(materialized=True)
class member_votes:
    """
    Classify the member's vote once. A missing vote still allows a comparison
    with the party, so keep the division even if the member has no vote row.
    """

    query = """
    select
        eligible.*,
        divisions.period_id, divisions.policy_id,
        divisions.division_year, divisions.strong_int,
        supporting_vote: if(divisions.agree_int = 1, 1, -1),
        has_vote: votes.person_id is not null,
        in_party: coalesce(votes.effective_party_id = eligible.party_id, false),
        agreed: (effective_vote_int = supporting_vote)::int,
        disagreed: (effective_vote_int = -supporting_vote)::int,
        abstained: abstain_int,
        absent: absent_int
    from eligible_divisions as eligible
    left join policy_votes_relevant as votes using (person_id, division_id)
    join policy_divisions_relevant as divisions on eligible.division_id = divisions.id
    """


@duck.as_cte()
class party_division_votes:
    """
    Count the ayes, noes, abstentions and absences for each party in a division.

    Everyone we compare with this party starts with the same totals. We keep
    ayes and noes separate because the same division can count towards several
    policies, and an aye may support one policy and oppose another.
    """

    query = """
    select
        division_id,
        party_id: effective_party_id,
        party_total: count(*),
        ayes: count(*) filter (where effective_vote_int = 1),
        noes: count(*) filter (where effective_vote_int = -1),
        party_abstained: sum(abstain_int),
        party_absent: sum(absent_int)
    from policy_votes_relevant
    group by division_id, effective_party_id
    """


@duck.as_cte()
class party_contributions:
    """
    Work out how many party members voted for and against each policy, and
    how much the member we're comparing contributed to those counts.

    If the member had already left the party by the date of the division,
    their vote is outside the party totals. In that case all the member_*
    columns are zero, so the next step keeps the whole party as the comparison.
    """

    query = """
    select
        person_id, chamber_id, party_id, period_id, policy_id,
        division_id, division_year, strong_int,
        party_total,
        party_agreed: if(supporting_vote = 1, ayes, noes),
        party_disagreed: if(supporting_vote = 1, noes, ayes),
        party_abstained,
        party_absent,
        member_in_party: in_party::int,
        member_agreed: if(in_party, agreed, 0),
        member_disagreed: if(in_party, disagreed, 0),
        member_abstained: if(in_party, abstained, 0),
        member_absent: if(in_party, absent, 0)
    from member_votes
    join party_division_votes using (division_id, party_id)
    """


@duck.as_cte()
class comparison_by_division:
    """
    Count how the other members of the comparison party voted in one division.

    For example, if seven of eleven party members supported the policy and
    the member we're comparing was one of the seven, we subtract one from
    both agreed and total. That leaves six supporters out of ten. If nobody
    remains, we skip this division in the party's record.
    """

    query = """
    select
        person_id, chamber_id, party_id, period_id, policy_id,
        division_id, division_year, strong_int,
        is_target: 0,
        total: party_total - member_in_party,
        agreed: party_agreed - member_agreed,
        disagreed: party_disagreed - member_disagreed,
        abstained: party_abstained - member_abstained,
        absent: party_absent - member_absent
    from party_contributions
    where total > 0
    """


@duck.as_cte()
class target_by_division:
    """
    Count the member's own contribution to each division. Include recorded
    absences, but skip divisions where the member has no vote record.
    """

    query = """
    select
        person_id, chamber_id, party_id, period_id, policy_id,
        division_id, division_year, strong_int,
        is_target: 1,
        total: 1,
        agreed, disagreed, abstained, absent
    from member_votes
    where has_vote
    """


COMPARISON_AGGREGATION = """
select
    person_id,
    chamber_id,
    party_id,
    period_id,
    policy_id,
    is_target,
    num_votes_same: sum(agreed::double / total) filter (where strong_int = 0),
    num_strong_votes_same: sum(agreed::double / total) filter (where strong_int = 1),
    num_votes_different: sum(disagreed::double / total) filter (where strong_int = 0),
    num_strong_votes_different: sum(disagreed::double / total) filter (where strong_int = 1),
    num_votes_absent: sum(absent::double / total) filter (where strong_int = 0),
    num_strong_votes_absent: sum(absent::double / total) filter (where strong_int = 1),
    num_votes_abstain: sum(abstained::double / total) filter (where strong_int = 0),
    num_strong_votes_abstain: sum(abstained::double / total) filter (where strong_int = 1),
    -- The public download pairs each division with its count by list position.
    division_ids: list(division_id),
    num_comparators: {comparators},
    start_year: min(division_year),
    end_year: max(division_year)
from {source}
group by person_id, chamber_id, party_id, period_id, policy_id, is_target
"""


@duck.as_cte()
class target_comparison:
    """
    Summarise the member's own voting record for each policy and period.

    Each division contributes one to a single category, such as agreement
    or absence. The member is the sole contributor, so every entry in
    num_comparators is one, regardless of the size of their party.
    """

    query = COMPARISON_AGGREGATION.format(
        source="target_by_division",
        comparators="list_transform(division_ids, division -> 1::double)",
    )


@duck.as_cte()
class party_comparison:
    """
    Summarise how the other party members voted over the same policy and period.

    We divide each count by the number of other members in that division
    before adding it to the record. Six supporters out of ten contribute
    0.6 votes in favour. Three out of five in the next division add another
    0.6, giving 1.2 across the two divisions. This gives both divisions equal
    weight even though the party changed size.

    num_comparators records the number of other members for each division,
    including those who abstained or were absent.
    """

    query = COMPARISON_AGGREGATION.format(
        source="comparison_by_division",
        comparators="list((agreed + disagreed + abstained + absent)::double)",
    )


@duck.as_cte(materialized=True)
class target_agreements:
    """
    Both records use the agreements reached during the member's time in office.
    """

    query = """
    select
        targets.person_id, targets.chamber_id, targets.party_id,
        agreements.period_id, agreements.policy_id,
        num_strong_agreements_same: count(*) filter (where strong_int = 1 and agree_int = 1),
        num_agreements_same: count(*) filter (where strong_int = 0 and agree_int = 1),
        num_strong_agreements_different: count(*) filter (where strong_int = 1 and agree_int = 0),
        num_agreements_different: count(*) filter (where strong_int = 0 and agree_int = 0),
        agreement_start_year: min(year(agreements.date)),
        agreement_end_year: max(year(agreements.date))
    from policy_collective_relevant as collective
    join policy_agreements_relevant as agreements
      on collective.decision_id = agreements.id
    join selected_targets as targets
      on targets.person_id = collective.person_id
     and targets.chamber_id = agreements.chamber_id
    group by all
    """


@duck.as_cte()
class combined_divisions_and_agreements:
    """
    An agreement can create a member record on its own. A party comparison
    needs at least one division with another member to compare against.
    """

    query = """
    select *
    from target_comparison
    full join target_agreements using (person_id, chamber_id, party_id, policy_id, period_id)
    union all by name
    select *
    from party_comparison
    left join target_agreements using (person_id, chamber_id, party_id, policy_id, period_id)
    """


@duck.as_cte()
class results:
    """
    Count a missing category as zero and take the years from both decision types.
    """

    query = """
    select
        period_id, policy_id, is_target: coalesce(is_target, 1),
        person_id, chamber_id, num_comparators, division_ids,
        start_year: least(start_year, agreement_start_year),
        end_year: greatest(end_year, agreement_end_year),
        coalesce(columns('^num_(strong_)?votes_'), 0),
        -- Preserve the person ID from the original agreement join for bulk downloads.
        person_id_1: if(agreement_start_year is null, 0, person_id),
        coalesce(columns('^num_(strong_)?agreements_'), 0),
        party_id
    from combined_divisions_and_agreements
    """


VALIDATION_QUERY = duck.render_ctes(
    "select * exclude (division_ids, num_comparators, person_id_1) from results"
)


SCORED_QUERY = duck.render_ctes("""
    select
        results.* exclude (party_id),
        policy_hash.policy_hash,
        distance_score: calculate_policy_score(
            num_strong_votes_same,
            num_strong_votes_different,
            num_strong_votes_absent,
            num_strong_votes_abstain,
            num_strong_agreements_same,
            num_strong_agreements_different
        ),
        results.party_id
    from results
    join policy_hash using (policy_id)
""")
