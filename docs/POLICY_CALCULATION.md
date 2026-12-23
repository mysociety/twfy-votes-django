# How we calculate policy scores

A policy links parliamentary decisions to a position. For example, a policy might ask whether a member supports a particular reform. An aye on a motion to introduce the reform and a no on a motion to repeal it would both count as votes in favour of the policy.

For each person, chamber, comparison party, policy and period, we calculate up to two voting records. The **target** is the person whose record we want to describe (`is_target = 1`). The **comparison** shows how the other members of the party voted (`is_target = 0`).

Each record has a `distance_score`. A score of 0 means complete agreement with the policy and 1 means complete disagreement. We use −1 when there is too little information to calculate a score.

## Which decisions count?

[The preparation step](../votes/populate/prep_policycalc.py) writes the decisions linked to policies, their comparison periods, and the relevant votes and memberships to Parquet files. It also lists the parties we can use for each person in each chamber.

[The importer](../votes/populate/policycalc.py) puts each combination of person, chamber and comparison party in a temporary table called `selected_targets`. [The DuckDB query](../votes/populate/policycalc_query.py) then finds the divisions that took place while that person was a member of the chamber. It looks up their vote once per division before matching it to each policy and period. Two policies can take opposite positions on the same division.

Chamber membership determines eligibility. If a member switched from party A to party B, we can compare their whole record with either party. The comparison with party A includes divisions after the switch. We exclude the member from party A's totals only for divisions in which they belonged to party A.

## How we count a division

For each policy linked to a division, we count whether the member voted with or against the policy, abstained or was absent. We keep separate counts for strong and weak links.

For the comparison, we count the fraction of the other party members in each category. Suppose the member voted with the policy and the ten other members of their party split as follows.

| Outcome | Other members | Contribution to the comparison |
| --- | ---: | ---: |
| With the policy | 6 | 0.6 |
| Against the policy | 2 | 0.2 |
| Abstained | 1 | 0.1 |
| Absent | 1 | 0.1 |

The member adds one vote to their own record. The other members together also contribute one vote. This gives each division the same weight even when the size of the party changes. If no other members remain, we omit that division from the comparison.

To avoid counting the same votes for every member, `party_division_votes` calculates each party's totals once per division. `comparison_by_division` subtracts the member's contribution before we calculate the fractions.

We sum the counts by policy and period. To check how many people contributed to a division, look up its ID in `division_ids` and read `num_comparators` at the same position. The lists are unsorted.

## How we count agreements

When the chamber reaches an agreement without a division, there are no individual votes to count. We credit the agreement to everyone who was a member of the chamber on that date. Its link to the policy determines whether it counts for or against the policy.

An agreement linked to several policies counts once for each policy. We match members to the agreement before looking up its policy links, so adding a link leaves the counts for existing policies unchanged.

Both records use the same agreement counts. A full join keeps the member's record even when the only decisions were agreements. A left join adds agreements to an existing party comparison. Only divisions can create a party comparison.

## How counts become a score

DuckDB passes the strong vote and agreement counts to [`calculate_policy_score`](../votes/policy_generation/scoring.py). Each decision against the policy adds ten points, an abstention adds five and a decision in favour adds zero. Divide the points by ten times the number of strong decisions, including abstentions and excluding absences. If the denominator is zero, the final score is −1.

For example, if the division above is the only strong decision, the member scores 0. The comparison scores `(0.2 × 10 + 0.1 × 5) / 9 ≈ 0.278`. One of the ten other members was absent, so the party has nine points available out of ten.

Absences limit how strongly we describe a voting record. We apply the following rules in order, counting only strong divisions. Agreements do not enter the absence calculation.

| Absences | Adjustment at the low end | Adjustment at the high end |
| --- | --- | --- |
| More than one | Scores ≤ 0.05 become 0.06 | Scores ≥ 0.95 become 0.94 |
| A positive absence count of at least a third of all strong divisions | Scores ≤ 0.15 become 0.16 | Scores ≥ 0.85 become 0.84 |

For the second rule we round the values being compared to 12 decimal places. This keeps small differences in the order DuckDB adds fractions from changing the outcome at a boundary. We retain the original precision for the counts and for scores that pass through unchanged.

## Running and checking the calculation

The importer writes `data/compiled/policy_calc_to_load.parquet` and replaces the `VoteDistribution` table in PostgreSQL. The bulk download uses the same file, including the lists of division IDs and comparator counts.

On a partial update, DuckDB compares the current policy hashes with the saved member records. A missing record or changed hash triggers a refresh for that person. An explicit list of people bypasses the hash check.

A policy filter limits which targets we select. We still calculate every policy for each selected target. The merge uses the same `selected_targets` table to decide which old rows to replace. This preserves records for other chambers and comparison parties. If no targets match, the file stays untouched.

The count and scoring steps run in a single DuckDB query. [`DuckQuery.as_cte`](../twfy_votes/helpers/duck/core.py) registers each common table expression (CTE) in order. `render_ctes` combines them into a single `WITH` clause followed by the final `SELECT`.

With the prepared files and database in place, run `python manage.py vr_validator --sample 50` to check a random sample. [The validator](../votes/management/commands/vr_validator.py) compares the division and agreement counts for both records with an independent Python calculation. It allows an absolute difference of 0.05 per count.

Run `pytest tests/test_scoring.py tests/test_policycalc.py` to check the Python scoring rules, their use in DuckDB and partial updates without a populated database. The tests include changes of party, agreements shared by several policies and scores at the absence thresholds.
