# Contributing to AutoInternshipAI

Contributions that improve job source reliability, eligibility filtering, LaTeX tailoring, test coverage, or documentation are welcome!

## Ground Rules
1. **Never commit personal data:** Never commit `.env`, resumes, `profile/profile.json`, `profile/filters.json`, `profile/master_resume_facts.json`, databases, reports, or real recruiter contacts. Use synthetic data (`"Your Name"`, `@example.invalid`, `"Sample University"`) in all tests and examples.
2. **Preserve human-in-the-loop guarantees:** Pull requests that add auto-submit, consent ticking, CAPTCHA bypass, email guessing, or LinkedIn scraping will not be accepted.
3. **Follow existing terms & `robots.txt`:** Only add public ATS feeds (Greenhouse, Lever, Ashby, SmartRecruiters, Workable) or official APIs/RSS feeds verified to exist and respond cleanly.

## Local Development Setup
```bash
python -m venv .venv
# Windows:
.venv\Scripts\activate
# macOS / Linux:
# source .venv/bin/activate

pip install -r requirements.txt
pip install -e .
python scripts/setup.py
```

## Running Tests
All tests run offline against temporary directories and synthetic facts:
```bash
pytest -v tests
```

## Plugin Validation
If you modify `plugin.json`, `skills/`, or `agents/`, validate strictly before opening a PR:
```bash
agy plugin validate --strict .
```
