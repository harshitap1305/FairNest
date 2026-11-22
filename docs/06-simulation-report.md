# Simulation evaluation

## Method and reproducibility

This evaluation uses **synthetic data only**: a fixed cohort of 300 students, 100 beds across four hostel scopes, groups reformed each cycle, 20 cycles per run, and 30 independent seeds. S5 runs 50 cycles. There are **46 cases and 1,380 runs**, spanning the implementation plan’s S1–S8 sweeps. No payments are simulated. Accessibility tiers are disabled in the primary comparison to isolate the lottery policies; this is a controlled policy comparison rather than a complete reproduction of the production accessibility population.

Run `make evaluate-sim`. Inputs and every per-seed result are in [runs.csv](../evaluation/simulation/runs.csv); the [summary CSV](../evaluation/simulation/summary.csv) and [summary JSON](../evaluation/simulation/summary.json) contain seed-level means and 95% t intervals. Separate S1–S8 CSVs and SVG figures are alongside them. The default interval uses t(29)=2.045229642. Intervals describe variation across seeds, not across the dependent cycles inside one run. Secondary comparisons are exploratory and are not adjusted for multiple testing.

Groups target 50% of students in groups, with rounding by hostel. Room capacity is sampled from 1–4 beds while preserving the exact 100-bed budget. Preferences share a Zipf popularity order (s=1 by default), sampled without replacement with independent noise; some preferences rank a floor. All group members must independently accept (p=0.85 per member). This makes confirmation harder for larger groups. Cascade continues for at most ten extra rounds. Credits use the shared production outcome rules and decay only after valid participation. Groups without valid preferences are recorded as non-applicants, do not enter the lottery, and earn no unallotted credits. Cohort fairness includes these students’ unsuccessful cycles so lack of fitting supply is not hidden.

Static priority orders groups by their minimum member roll ID; FCFS orders by the slowest member’s persistent lognormal latency plus cycle jitter. Random has no credit memory in its lottery weights. Credit policies use MEAN, MIN, or MAX member weights. Every simulated cycle asserts room uniqueness, hostel scope, fill-rule capacity, and credit bounds.

## Baseline: S1

| Policy | Jain mean [95% interval] | Occupied beds | Mean preference rank | Never allotted |
|---|---:|---:|---:|---:|
| random | 0.8596 [0.8552, 0.8640] | 72.8% | 1.47 | 0.47% |
| credit_weighted | 0.8688 [0.8636, 0.8741] | 73.0% | 1.47 | 0.38% |
| min_credit | 0.8711 [0.8663, 0.8759] | 72.9% | 1.47 | 0.36% |
| max_credit | 0.8686 [0.8631, 0.8740] | 73.0% | 1.47 | 0.40% |
| static_priority | 0.7027 [0.6900, 0.7154] | 73.1% | 1.46 | 1.36% |
| fcfs | 0.7421 [0.7310, 0.7532] | 73.0% | 1.46 | 1.28% |

The pre-specified credit-MEAN versus random comparison improves Jain’s index by **0.0092**, with paired seed-level 95% interval **[0.0066, 0.0118]**. This is a modest absolute improvement, not a guarantee to each student. Fixed priority and persistent speed bias show substantially less equality in this model. Bed utilization is similar across the S1 policies, so credit weighting chiefly changes who wins rather than how many beds fill.

![S1 policy comparison](../evaluation/simulation/S1.svg)

## Sensitivity and limitations

- **S2, group share:** 20%, 50%, and 80%, each under MEAN/MIN/MAX. Supply pools and unanimous acceptance constrain larger groups. The seed-level table and [S2 figure](../evaluation/simulation/S2.svg) preserve these comparisons rather than choosing a group policy from Jain alone.
- **S3, popularity:** Zipf exponents 0.5, 1.0, and 1.5 vary shared popularity, not initial credit skew. See [S3](../evaluation/simulation/S3.svg).
- **S4, confirmation:** raising per-member acceptance from 0.70 to 0.85 to 0.95 increases occupied-bed utilization from **50.7% to 73.0% to 86.6%**. Confirmation behavior has a much larger efficiency effect than the small S1 weighting differences. See [S4](../evaluation/simulation/S4.svg).
- **S5, long run:** at 50 cycles Jain means are **0.9364 random, 0.9413 credit-MEAN, 0.7483 static, and 0.7921 FCFS**. The mean longest per-seed losing streak is still **27.37 cycles** for credit-MEAN. A high aggregate equality index does not eliminate long waits. See [S5](../evaluation/simulation/S5.svg).
- **S6, parameters:** full history (decay=1) raises Jain to **0.8806** here, versus **0.8596** when history is erased (decay=0). Cap changes to 6 and 20 do not change lottery outcomes under this particular half-decay baseline; they should not be assumed irrelevant under other history distributions. Rank, unallotted, and forfeit deltas are also varied. These one-at-a-time sweeps do not establish a globally optimal default. See [S6](../evaluation/simulation/S6.svg).
- **S7, deliberate decline:** 10% deliberate decliners lower occupied-bed utilization to about **60%**, and 30% to about **37%**. With 10% decliners, their mean final credit is **5.13 without a forfeit penalty versus 3.40 with −2**. A decliner is forced to decline every offer in this stress model, so success is zero by construction: this demonstrates consequences, not strategic deterrence or rational gaming behavior. See [S7](../evaluation/simulation/S7.svg).
- **S8, fill rule:** balanced EXACT fills **73.0% of beds**, versus **53.6%** for AT_MOST. Allowing a solo to rank and occupy a larger room can consume the whole room while leaving its other beds unused. Singles-heavy supply fills **88.9%** under EXACT, versus **62.9%** with large-room-heavy supply. This result depends on the chosen group distribution and indivisible-room semantics. See [S8](../evaluation/simulation/S8.svg).

The fixed cohort, random regrouping, synthetic preferences, persistent-latency model, fixed confirmation probabilities, finite cascade cap, and excluded accessibility tiers limit external validity. No real hostel survey or user behavior was measured. Every policy shares the allocator and outcome helpers, but complete production/simulator equivalence is not assumed; a real-database Round-1 cross-check is included in the backend test suite.

The stored CSVs allow unfavorable results to remain visible. No production policy defaults were changed on the basis of these exploratory sweeps.
