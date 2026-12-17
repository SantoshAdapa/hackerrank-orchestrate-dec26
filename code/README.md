# Campaign allocation agent

## Setup and reproduction

Requirements: Python 3.11+, the pinned Pillow version in `requirements.txt`,
and a local FFmpeg executable (7.1 used for the release). Supply the original
kickoff `dataset/` separately. Run from the archive root, with a new replay
directory. The same commands work from the checkout when pointing
`--receipts` to the final run's scored trace:

```powershell
py -3 -m pip install -r code/requirements.txt
py -3 -X utf8 -B code/release.py --dataset <kickoff-dataset> --stage replay --output replay/output.csv --receipts evaluation/scored-traces.jsonl --ffmpeg <ffmpeg-executable> --replay
```

On Linux or macOS, substitute `python3` for `py -3`. For a fully offline
setup, install the pinned Pillow wheel from a local wheelhouse first. The
replay needs no model server, credentials, network, or model weights. It
regenerates the CSV and evaluation report. Compare CSV bytes or SHA-256 with
`evaluation/release-manifest.json`.

To rerun just the evaluator:

```powershell
py -3 -X utf8 -B code/evaluation/main.py --dataset <kickoff-dataset> --requests <kickoff-dataset>/marketing_requests.csv --predictions replay/output.csv --trace replay/evaluation/scored-traces.jsonl --report replay/evaluation/recheck.md
```

For the 37 worked samples, run `code/main.py --output samples.csv --trace samples.jsonl`
with the same Python and FFmpeg settings; the sample input is the default.
The planner never reads `sample_output.csv`.

## Retrieval tools and scored trace

`evidence.py` implements read-only tools. `get_brief` selects the campaign
brief, `get_scopes` and `get_deliveries` bind the case, and `get_outcomes`,
`get_secondary`, and `get_limits` retrieve dated observations and approvals.
`get_comparisons` retrieves arm assignments; `get_served_segments` retrieves
recorded playback windows. `lookup_creatives` joins the ad catalog by ID.
`get_reference_deliveries` and `list_peer_brands` isolate reference/peer
records from rollout evidence. Publication, delivery, and effective dates are
bounded by `as_of`; undated catalog and scope records are joined to dated
deliveries. A missing `settles_on` with a zero count is treated as settled
(whereas an unsettled null observation without `settles_on > as_of` is
`unavailable`). The source dataset is opened read-only.

Every scored trace records arguments and returned IDs or zero rows, the raw
records, candidate blockers, exact output row, and media or model activity
as applicable. For visual-restriction placements, the local model (`qwen3-vl:4b`)
proposes an image (`image_id`), and its output is never used to calculate a
metric or assign spend directly. Spend on visual-restriction cases is authorized
only when the `(visual_rule, sha256)` pair is present in `code/reviewed_visual.json`.
Those 33 confirmation entries in `code/reviewed_visual.json` were confirmed by
coding agents (OpenCode and Antigravity) inspecting the exact extracted assets,
not by a human or an independent system. This gate can only withhold spend and
never creates it, and it blocked the model's wrong picks on `case_456` and
`case_639`. Checksum or evidence-binding failures likewise do not clear a
placement.

## Decisions and comparisons

The solver ranks eligible settled observations by exact marginal yield or
net contribution. It enforces the request and scope budgets, individual and
shared caps, qualifying-count and secondary gates, and any fixed-cohort
audit limits. Whole bookings use the signed full price and floor projected
counts; overlapping bundles are compared as fixed options, not prorated.
Display values use decimal `ROUND_HALF_EVEN`; exact values govern constraints.
Unsupported spending stays unallocated.

Completed comparisons give both arms and observed counts. The agent pools
only proven disjoint, keyed, comparable evidence; otherwise it reports
components and limits its claim. It distinguishes a full-creative contrast
from a causally isolated element, and a peer inspiration from a numeric
benchmark. Proposed tests specify one change, controls and a two-metric
switch rule. Test price includes both arms and one-time fees where quoted;
timing adds full delivery and reporting days to the start date using
capacity, enrollment and signed terms when available. A proposal never
reduces the rollout balance.

## Evaluation and reproducibility

The evaluator joins the source tables separately, verifies the scope,
reported metrics, comparisons, budget and caps, checks the attached
cutoff records, and verifies media binding without inventing pixel
semantics. Each row records the optimization check that ran. All 36
visual-restriction cases are reported `REVIEW` by the evaluator by design,
since visual alternatives lie outside the numeric oracle; qualitative
uncertainties are marked `REVIEW`, not numeric `PASS`. See
[`evaluation/README.md`](evaluation/README.md) for the evaluator policy.

The live runtime uses only local Ollama; see
[`runtime-config.example.json`](runtime-config.example.json). The release
traces contain the exact structured responses used to make the run
reproducible without fresh inference. A fresh run can vary if runtime,
backend, model or image bytes change. `evaluation/usage_report.md` contains
only actual calls for the submitted run, input/output token totals and
averages, and $0 metered API cost. Local hardware and electricity are not
priced. Development, rehearsal and audit calls do not count toward it.
