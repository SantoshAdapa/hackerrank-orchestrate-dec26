# Resolving evaluator reviews

The final `evaluation.md` must give exactly one verdict per scored case. The
agent's explanation is not evidence for the evaluator. For each case:

1. **Hard invariants:** query the raw files independently. Check file and case
   coverage, cutoff, exact snapshot rules, counts, thresholds, eligibility,
   amounts, constraints, comparisons and sources. Any contradicted requirement
   is `FAIL`. A recognized stronger feasible plan is also a `FAIL`, even if
   the returned abstention was conservative.
2. **Resolve mechanically when possible:** add an independent checker for
   explicit quote and cohort arithmetic, test the checker against a negative
   control, and rerun the evaluator. Example: a sufficiently documented partial
   routing audit can pass using the worst possible remaining adjudications.
   It must not be represented as a settled report. For a test result date,
   recompute approved enrollment, two arms plus fees, delivery days and reporting
   days from cutoff-visible source terms. A fully specified signed quote needs
   no human date estimate; an extrapolated schedule remains conditional.
3. **Re-review repairs:** when the agent cited an old note, used an unserved
   timestamp or omitted an A/B arm, fix the agent/tool logic and rerun that case.
   Do not change verdicts or patch CSV rows to make them pass.
4. **Keep genuinely unresolved items visible:** mark `REVIEW` with an exact
   reason and the change needed to resolve it. Remaining manual categories are
   ambiguous or illegible frame/crop evidence, conflicting creative clearance
   with no authoritative tie-breaker, incomparable or overlapping cohorts with
   missing assignment keys, and deadline estimates where a signed timing or
   roster term is absent. A single model response is not independent validation
   of what it saw. If there is no reviewer, keep these as honest `REVIEW` verdicts
   and withhold any spending they cannot support. Do not relabel them PASS.

For a final go/no-go summary, show counts by reason and list only decisions
with allocation impact or systemic failures. Review cards are evidence for
spot checks, not a requirement to read them one by one.
