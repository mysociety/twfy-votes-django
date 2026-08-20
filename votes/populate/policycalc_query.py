"""
Calculate voting records for members and their comparison parties in DuckDB.

A target pairs a member with a comparison party in one chamber. The two
records share the same eligible divisions, but we count the member's own
votes separately from those of the other party members.
"""

from __future__ import annotations

from twfy_votes.helpers.duck import DuckQuery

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


def division_pipeline() -> DuckQuery:
    """
    Calculate the member's vote and the rest of the party's votes per division.

    The selected_targets table contains one row per member, chamber and party.
    """
    pipeline = DuckQuery()

    @pipeline.as_cte()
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

    @pipeline.as_cte(materialized=True)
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

    @pipeline.as_cte()
    class party_division_votes:
        """
        Count each party's votes once per division, before applying policy directions.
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

    @pipeline.as_cte()
    class party_contributions:
        """
        Identify which part of each party total belongs to the member.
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

    @pipeline.as_cte()
    class comparison_by_division:
        """
        Omit the comparison when the member was the only person in the party.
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

    @pipeline.as_cte()
    class target_by_division:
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

    return pipeline


def policy_count_pipeline() -> DuckQuery:
    """
    Count divisions and agreements for each policy and comparison period.
    """
    pipeline = division_pipeline()

    @pipeline.as_cte()
    class target_comparison:
        # Every division in the member's own record has exactly one contributor.
        query = COMPARISON_AGGREGATION.format(
            source="target_by_division",
            comparators="list_transform(division_ids, division -> 1::double)",
        )

    @pipeline.as_cte()
    class party_comparison:
        query = COMPARISON_AGGREGATION.format(
            source="comparison_by_division",
            comparators="list((agreed + disagreed + abstained + absent)::double)",
        )

    @pipeline.as_cte(materialized=True)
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

    @pipeline.as_cte()
    class combined:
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

    @pipeline.as_cte()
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
        from combined
        """

    return pipeline


def bulk_policy_pivot_query() -> str:
    """
    Return the counts used by the independent Python validator.
    """
    return policy_count_pipeline().render_ctes(
        "select * exclude (division_ids, num_comparators, person_id_1) from results"
    )


def scored_bulk_policy_query() -> str:
    """
    Calculate distance scores from the same counts used by the validator.
    """
    pipeline = policy_count_pipeline()

    @pipeline.as_cte()
    class score_inputs:
        """
        Give each strong decision ten points for disagreement and five for
        abstention. Count absences separately when deciding whether to cap the score.
        """

        query = """
        select
            results.*,
            score_points: 10.0 * (num_strong_votes_different + num_strong_agreements_different)
                + 5.0 * num_strong_votes_abstain,
            available_points: 10.0 * (
                num_strong_votes_same + num_strong_votes_different
                + num_strong_agreements_same + num_strong_agreements_different
                + num_strong_votes_abstain
            ),
            strong_vote_total: num_strong_votes_same + num_strong_votes_different
                + num_strong_votes_absent + num_strong_votes_abstain
        from results
        """

    @pipeline.as_cte()
    class initial_score:
        """
        Calculate the distance score, using -1 when no points were available.
        """

        query = """
        select
            score_inputs.*,
            uncapped_score: if(available_points = 0, -1.0, score_points / available_points),
            -- Parallel sums can differ slightly at the cut-offs. Round only
            -- for comparisons so the stored counts keep their precision.
            absent_at_least_a_third: num_strong_votes_absent > 0
                and round(num_strong_votes_absent, 12) >= round(strong_vote_total / 3.0, 12)
        from score_inputs
        """

    @pipeline.as_cte()
    class absence_capped_score:
        """
        Limit extreme scores when the member or party missed more than one strong vote.
        """

        query = """
        select
            initial_score.*,
            once_capped_score: case
                when num_strong_votes_absent > 1 and uncapped_score <= 0.05 then 0.06
                when num_strong_votes_absent > 1 and uncapped_score >= 0.95 then 0.94
                else uncapped_score
            end
        from initial_score
        """

    final_query = """
    select
        absence_capped_score.* exclude (
            score_points, available_points, strong_vote_total, uncapped_score,
            once_capped_score, absent_at_least_a_third, party_id
        ),
        policy_hash.policy_hash,
        distance_score: case
            when available_points = 0 then -1.0
            when absent_at_least_a_third and round(once_capped_score, 12) <= 0.15 then 0.16
            when absent_at_least_a_third and round(once_capped_score, 12) >= 0.85 then 0.84
            else once_capped_score
        end,
        absence_capped_score.party_id
    from absence_capped_score
    join policy_hash using (policy_id)
    """
    return pipeline.render_ctes(final_query)
