---
name: job-evaluation
description: >-
  Evaluate and score discovered job postings (0-100) against your configured profile, India-only
  eligibility rules, 2027 graduation batch filter, and INR compensation thresholds, logging exact
  rejection phrases. Use when filtering, scoring, or ranking jobs.
---

# Job Evaluation

Runs Agent 2 (Job Evaluation and Matching Agent) via `$env:AUTOINTERN_HOME`.

## Steps
1. Run evaluation: `powershell -File ./scripts/run.ps1 evaluate` (add `--reevaluate` to re-score).
2. Inspect `eligible`, `match_score`, `recommendation` (`APPLY`/`MAYBE`/`SKIP`/`REJECT`), `exact_reject_phrases`, `missing_skills`, and `recommended_track`.
3. Confirm no US/UK/EU-only or wrong-batch job slipped through and missing pay is flagged as `unknown` rather than rejected.

## References & Resources
- Eligibility & scoring rules: [references/scoring.md](./references/scoring.md)
- Filter defaults: [resources/defaults.json](./references/defaults.json)
