"""Phase 3 tests: budgets, (job_id, prompt_hash) caching, malformed retry-once, JSONL traces, and classic fallback."""

from __future__ import annotations

import json
from pathlib import Path

from autointernship.agentic.control import AgenticController
from autointernship.agentic.schemas import BudgetConfig, FitVerdict
from autointernship.daily import render_daily_reports, run_daily
from autointernship.llm import LLMResponse
from autointernship.models import JobEvaluation, JobPosting


def _seed_elig(db):
    with db.session() as sess:
        j = JobPosting(
            title="Python Backend Intern",
            company="Sarvam AI",
            location="Bengaluru, India",
            job_type="internship",
            description="Build FastAPI REST APIs, Python services, and SQL schemas. 2027 batch. Stipend ₹35,000/month.",
            compensation_raw="₹35,000/month",
            compensation_inr_display="₹35,000/month",
            compensation_status="ok",
            apply_url="https://jobs.ashbyhq.com/sarvam/3001",
            normalized_url="jobs.ashbyhq.com/sarvam/3001",
            source="ashby:sarvam",
            company_tier="startup",
            ai_focus=True,
            is_active=True,
        )
        sess.add(j)
        sess.flush()
        sess.add(JobEvaluation(job_id=j.id, eligible=True, recommendation="APPLY", match_score=81.0, recommended_track="backend"))
        return j.id


class _CountingMockLLM:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0

    def generate(self, prompt: str, system: str = "", expect_json: bool = False, max_retries: int = 2) -> LLMResponse:
        self.calls += 1
        item = self.responses[min(self.calls - 1, len(self.responses) - 1)]
        if isinstance(item, LLMResponse):
            return item
        return LLMResponse(ok=True, provider="mock", model="m1", text=json.dumps(item), data=item)


def test_malformed_retry_once_caching_and_budget_cap(tmp_env):
    _, settings, db = tmp_env

    # 1. Malformed JSON triggers exactly 1 retry (2 LLM calls total) and succeeds on 2nd
    mock = _CountingMockLLM(
        [
            LLMResponse(ok=True, provider="mock", model="m1", text="{bad_schema", data={"fit_score": "NOT_A_FLOAT"}),
            {
                "fit_score": 77.0,
                "reasons": ["Python and FastAPI match"],
                "red_flags": [],
                "batch_evidence_quote": "2027 batch",
                "experience_requirement_quote": "not stated",
                "flag_verify_manually": False,
            },
        ]
    )
    ctrl = AgenticController(settings=settings, llm=mock, budget=BudgetConfig(max_llm_calls_per_run=5, daily_llm_call_cap=10))
    parsed, meta = ctrl.call_structured("fit_judge", 101, "gsk_leak_test_secret_1234", "Evaluate job 101", FitVerdict)
    assert parsed is not None and parsed.fit_score == 77.0
    assert mock.calls == 2 and meta["attempts"] == 2

    # 2. Repeat call hits (job_id, prompt_hash) cache -> 0 new LLM calls!
    parsed2, meta2 = ctrl.call_structured("fit_judge", 101, "gsk_leak_test_secret_1234", "Evaluate job 101", FitVerdict)
    assert parsed2 is not None and meta2["cached"] is True and ctrl.cache_hits == 1
    assert mock.calls == 2

    # 3. Budget cap stops calls cleanly without crashing when exhausted
    ctrl_tight = AgenticController(settings=settings, llm=mock, budget=BudgetConfig(max_llm_calls_per_run=1))
    from autointernship.agentic.control import BudgetExhaustedError
    import pytest
    ctrl_tight.call_structured("fit_judge", 102, "sys", "p1", FitVerdict, use_cache=False)
    with pytest.raises(BudgetExhaustedError):
        ctrl_tight.call_structured("fit_judge", 103, "sys", "p2", FitVerdict, use_cache=False)

    # 4. JSONL trace exists and NEVER contains secret keys
    assert ctrl.trace_path.is_file()
    trace_txt = ctrl.trace_path.read_text(encoding="utf-8")
    assert "gsk_leak_test_secret_1234" not in trace_txt


def test_daily_mode_classic_default_and_agentic_fallback_and_report(tmp_env, monkeypatch):
    _, settings, db = tmp_env
    _seed_elig(db)

    from autointernship.agents.base import AgentResult
    from autointernship.agents.discovery import JobDiscoveryAgent
    monkeypatch.setattr(
        JobDiscoveryAgent,
        "run",
        lambda self, **kw: AgentResult(
            agent="discovery",
            ok=True,
            summary="0",
            data={"raw_count": 0, "inserted": 0, "deduped": 0, "flagged_suspicious": 0, "new_job_ids": [], "source_health": [], "manual_sources": []},
        ),
    )

    # 1. Classic mode stays default
    classic_res = run_daily(settings=settings, max_companies=0, max_retries=1, notify_on_failure=False)
    assert classic_res["ok"] is True and classic_res["mode"] == "classic"

    # 2. Agentic mode with failing LLM degrades gracefully to classic & logs in report
    fail_llm = _CountingMockLLM([LLMResponse(ok=False, provider="none", model="none", error="429 rate limit exhausted")])
    ag_res = run_daily(settings=settings, max_companies=0, max_retries=1, notify_on_failure=False, mode="agentic", llm=fail_llm)
    assert ag_res["ok"] is True
    assert ag_res["agentic"]["degraded_to_classic"] is True
    md_txt = Path(ag_res["report_md"]).read_text(encoding="utf-8")
    html_txt = Path(ag_res["report_html"]).read_text(encoding="utf-8")
    assert "## What the Agents Decided and Why" in md_txt
    assert "## Decisions Needed From You (Human Gates)" in md_txt
    assert "What the Agents Decided and Why" in html_txt


def test_gold_set_template_and_agreement_harness(tmp_env):
    import pytest
    from autointernship.config import load_json, save_json
    from autointernship.eval_gold import (
        build_unlabeled_gold_template,
        evaluate_gold_set,
        expand_gold_set_with_borderline,
        render_gold_charts,
    )

    tmp_path, settings, db = tmp_env
    jid = _seed_elig(db)
    with db.session() as sess:
        j_rej = JobPosting(
            title="Senior Staff Engineer",
            company="USOnlyCo",
            location="US Remote",
            job_type="full_time",
            description="US citizens only. 8+ years.",
            apply_url="https://example.com/rej-gold",
            normalized_url="example.com/rej-gold",
            source="test",
            is_active=True,
        )
        j_bord1 = JobPosting(
            title="Associate Software Engineer",
            company="BorderCo1",
            location="Bengaluru, India",
            job_type="full_time",
            description="Great role for developers with 1-3 years experience building APIs.",
            apply_url="https://example.com/bord1",
            normalized_url="example.com/bord1",
            source="test",
            is_active=True,
        )
        j_bord2 = JobPosting(
            title="QA Intern",
            company="BorderCo2",
            location="Hyderabad, India",
            job_type="internship",
            description="Manual and automated QA testing internship.",
            apply_url="https://example.com/bord2",
            normalized_url="example.com/bord2",
            source="test",
            is_active=True,
        )
        sess.add_all([j_rej, j_bord1, j_bord2])
        sess.flush()
        sess.add(JobEvaluation(job_id=j_rej.id, eligible=False, recommendation="REJECT", match_score=0.0))

    tpl_path = build_unlabeled_gold_template(settings=settings, db=db, out_path=tmp_path / "gold.json")
    tpl = load_json(tpl_path)
    assert tpl["count"] == 2
    assert all(it["expected_label"] == "TODO" for it in tpl["items"])

    # Unlabeled template must fail before evaluation
    with pytest.raises(ValueError, match="No labeled entries"):
        evaluate_gold_set(tpl_path, settings=settings, db=db, run_agentic=False)

    # Simulate user labeling first 2 and expanding with borderline DB jobs
    for it in tpl["items"]:
        it["expected_label"] = "APPLY" if it["job_id"] == jid else "REJECT"
    save_json(tpl_path, tpl)

    expand_gold_set_with_borderline(settings=settings, db=db, gold_path=tpl_path, add_count=2, seed=42)
    expanded = load_json(tpl_path)
    assert expanded["count"] == 4
    assert expanded["split_seed"] == 42
    splits = [it["split"] for it in expanded["items"]]
    assert set(splits) == {"dev", "holdout"}
    assert sum(1 for s_val in splits if s_val == "holdout") == 1
    # Preserves earlier labeled items and marks newly expanded items as TODO
    assert sum(1 for it in expanded["items"] if it["expected_label"] == "TODO") == 2
    assert any(it["job_id"] == jid and it["expected_label"] == "APPLY" for it in expanded["items"])

    # Deterministic split check: expanding again with 0 more keeps identical splits
    expand_gold_set_with_borderline(settings=settings, db=db, gold_path=tpl_path, add_count=0, seed=42)
    assert [it["split"] for it in load_json(tpl_path)["items"]] == splits

    mock = _CountingMockLLM(
        [
            {
                "fit_score": 79.0,
                "reasons": ["Matches FastAPI"],
                "red_flags": [],
                "batch_evidence_quote": "2027 batch",
                "experience_requirement_quote": "not stated",
                "flag_verify_manually": False,
            }
        ]
    )
    cmp_res = evaluate_gold_set(tpl_path, settings=settings, db=db, llm=mock, run_agentic=True, use_cache=False, repeats=2)
    assert cmp_res["total_labeled"] == 2
    assert cmp_res["repeats"] == 2
    assert cmp_res["use_cache"] is False
    assert cmp_res["classic_agreement"] == 100.0
    assert cmp_res["agentic_agreement"] == 100.0
    assert cmp_res["revived_rejected_count"] == 0
    assert cmp_res["invented_quotes_count"] == 0
    assert cmp_res["views"]["all_jobs"]["count"] == 2
    assert cmp_res["views"]["hard_subset"]["count"] == 1  # excludes REJECT
    assert cmp_res["views"]["hard_subset"]["agentic_agreement"] == 100.0
    assert cmp_res["safety"]["all_jobs"]["passed"] is True
    assert cmp_res["safety"]["all_jobs"]["run_to_run_agreement"] == 100.0
    assert mock.calls >= 2  # uncached 2 runs for the 1 eligible job
    assert "holdout_split" in cmp_res["views"]
    charts = render_gold_charts(cmp_res, tmp_path / "charts")
    assert len(charts) == 2
    assert all(p.exists() and p.stat().st_size > 100 for p in charts)

