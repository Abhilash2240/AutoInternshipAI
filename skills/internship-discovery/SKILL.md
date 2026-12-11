---
name: internship-discovery
description: >-
  Discover India-eligible AI, ML, GenAI, Python, Backend, and SWE internships and 2027-batch roles
  from configured Greenhouse, Lever, Ashby, Remotive, and CareerPilot AI sources while respecting
  robots.txt and rate limits. Use when the user asks "Find AI internships matching my profile" or
  wants to discover new openings.
---

# Internship Discovery

Runs Agent 1 (Job Discovery Agent) and Agent 2 (Evaluation) using `$env:AUTOINTERN_HOME`.

## Steps
1. Run discovery: `powershell -File ./scripts/run.ps1 discover --verify`
2. Run evaluation to filter India-only, 2027 batch, INR stipend, and rank AI startups:
   `powershell -File ./scripts/run.ps1 evaluate`
3. Present verified opportunities and manual portal links (Internshala, Wellfound, Cutshort, Instahyre, Naukri, YC, LinkedIn). Never scrape LinkedIn or sites forbidding automation.

## References & Resources
- Sources & compliance rules: [references/sources.md](./references/sources.md)
- Source configuration template: [resources/defaults.json](./resources/defaults.json)
