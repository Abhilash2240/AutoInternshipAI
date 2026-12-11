## Summary
Describe the changes in this pull request.

## Safety & Privacy Checklist
- [ ] No personal data (resume, `.env`, real emails, phone numbers, `profile/*.json`, DB files, local machine paths)
- [ ] No auto-submit, consent ticking, e-signature, CAPTCHA bypass, email guessing, or LinkedIn scraping
- [ ] All tests pass offline using synthetic data (`pytest -v tests`)
- [ ] If plugin files (`plugin.json`, `skills/`, `agents/`) changed, `agy plugin validate --strict .` passed
