"""Gold-set template generator and classic-vs-agentic agreement evaluation harness."""

from __future__ import annotations

import json
import random
import re
from pathlib import Path
from typing import Any

from sqlalchemy import select

from autointernship.agentic.control import AgenticController
from autointernship.agentic.schemas import BudgetConfig
from autointernship.agentic.specialists import _quote_is_substring, conservative_merge_verdicts, run_fit_judge
from autointernship.agents.evaluation import evaluate_posting
from autointernship.config import Settings, load_filters, load_json, load_profile, save_json
from autointernship.db import Database
from autointernship.models import JobEvaluation, JobPosting
from autointernship.tools import ToolRegistry

VALID_GOLD_LABELS = ("APPLY", "VERIFY_MANUALLY", "REJECT")


def build_unlabeled_gold_template(
    settings: Settings | None = None,
    db: Database | None = None,
    out_path: Path | None = None,
) -> Path:
    """Create a 30-job unlabeled gold-set template from saved DB postings (no predicted labels leaked)."""
    s = settings or Settings()
    database = db or Database(settings=s)
    target = out_path or (s.data_dir / "gold_set_template.json")
    chosen_ids: list[int] = []

    with database.session() as sess:
        def _pick(rec: str, limit: int, unique_company: bool = False) -> list[int]:
            rows = sess.execute(
                select(JobPosting.id, JobPosting.company)
                .join(JobEvaluation)
                .where(JobPosting.is_active.is_(True), JobEvaluation.recommendation == rec)
                .order_by(JobEvaluation.match_score.desc(), JobPosting.id.asc())
                .limit(limit * 30)
            ).all()
            out: list[int] = []
            seen_cos: set[str] = set()
            for pass_unique in (True, False):
                for jid, co in rows:
                    co_k = (co or "").strip().lower()
                    if jid in chosen_ids:
                        continue
                    if unique_company and pass_unique and co_k in seen_cos:
                        continue
                    out.append(jid)
                    chosen_ids.append(jid)
                    seen_cos.add(co_k)
                    if len(out) >= limit:
                        return out
            return out

        _pick("APPLY", 4)
        _pick("VERIFY_MANUALLY", 12, unique_company=True)
        _pick("REJECT", 14, unique_company=True)

        items: list[dict[str, Any]] = []
        for idx, jid in enumerate(chosen_ids, start=1):
            j = sess.get(JobPosting, jid)
            if j is None:
                continue
            snippet = re.sub(r"\s+", " ", j.description or "").strip()[:550]
            items.append(
                {
                    "index": idx,
                    "job_id": j.id,
                    "company": j.company,
                    "title": j.title,
                    "location": j.location,
                    "job_type": j.job_type,
                    "compensation": j.compensation_inr_display,
                    "apply_url": j.apply_url,
                    "description_excerpt": snippet,
                    "expected_label": "TODO",
                    "notes": "",
                }
            )

    payload = {
        "instructions": "Replace each 'TODO' expected_label with one of: APPLY | VERIFY_MANUALLY | REJECT before running compare.",
        "allowed_labels": list(VALID_GOLD_LABELS),
        "split_seed": 42,
        "holdout_ratio": 0.30,
        "holdout_tuning_note": "70/30 random split with fixed seed=42; holdout items are never used for prompt tuning.",
        "count": len(items),
        "items": items,
    }
    _assign_splits(items, seed=42, holdout_ratio=0.30)
    save_json(target, payload)
    return target


def _assign_splits(items: list[dict[str, Any]], seed: int = 42, holdout_ratio: float = 0.30) -> None:
    """Deterministically assign 70/30 dev/holdout split across gold items using a fixed seed."""
    if not items:
        return
    indices = list(range(len(items)))
    rng = random.Random(seed)
    rng.shuffle(indices)
    n_holdout = max(1, round(len(items) * holdout_ratio)) if len(items) >= 2 else 0
    holdout_set = set(indices[:n_holdout])
    for idx, item in enumerate(items):
        item["split"] = "holdout" if idx in holdout_set else "dev"


def _classify_borderline_bucket(job: JobPosting) -> str | None:
    """Categorize a raw DB posting into a borderline gold-set bucket without invoking filters or LLMs."""
    title = job.title or ""
    loc = job.location or ""
    desc = job.description or ""
    blob = f"{title} {desc}"
    loc_l = loc.lower()
    india_city = bool(
        re.search(
            r"\b(india|bengaluru|bangalore|hyderabad|pune|chennai|noida|gurugram|gurgaon|mumbai|delhi)\b",
            loc_l,
        )
    )
    global_remote = "remote" in loc_l and bool(
        re.search(r"\b(india|apac|global|worldwide|anywhere)\b", loc_l)
    )
    us_eu_only_loc = bool(
        re.search(
            r"\b(united states|san francisco|new york|canada|usa|us|mexico|germany|latam|emea|indiana)\b",
            loc_l,
        )
    ) and not (india_city or global_remote)
    if us_eu_only_loc:
        return None

    tech_title = bool(
        re.search(
            r"\b(software|sde|backend|frontend|full\s*stack|python|ai|ml|data|engineer|developer|devops|cloud|qa|test|security|solutions|support|systems|platform|research|technical)\b",
            title,
            re.I,
        )
    )
    senior_title = bool(re.search(r"\b(senior|sr\.?|staff|principal|lead|director|manager|head|architect|vp|iii|iv|\b3\b)\b", title, re.I))

    if (
        (india_city or global_remote or ("remote" in loc_l and not us_eu_only_loc))
        and re.search(r"\b(intern|internship|trainee|apprentice)\b", title, re.I)
        and re.search(
            r"\b(qa|quality|test|security|devops|cloud|data|analytics|solutions|support|systems|network|hardware|it|technical|platform|infrastructure|research|product|ops|design|engineer|specialist|associate)\b",
            title,
            re.I,
        )
        and not re.search(r"\b(software|sde|backend|frontend|full\s*stack|ai|ml|machine learning|generative)\b", title, re.I)
    ):
        return "non_core_engineering_intern"
    if (
        (india_city or global_remote)
        and tech_title
        and not senior_title
        and re.search(
            r"\b(junior|jr\.?|associate|entry|sde\s*[- ]?i\b|engineer\s*[- ]?(i|1)\b|graduate|trainee|specialist|analyst|admin)\b",
            title,
            re.I,
        )
        and not re.search(r"\b(sales|marketing|finance|payroll|accounting|talent|recruitment|revenue|grc)\b", title, re.I)
    ):
        return "junior_unclear_experience"
    if global_remote and tech_title and not senior_title:
        return "india_remote_unclear_eligibility"
    if (
        india_city
        and tech_title
        and not senior_title
        and not re.search(r"\b202[4-9]\b|fresher|graduation batch|batch of", blob, re.I)
    ):
        return "batch_not_stated"
    return None


def expand_gold_set_with_borderline(
    settings: Settings | None = None,
    db: Database | None = None,
    gold_path: Path | None = None,
    add_count: int = 24,
    seed: int = 42,
    holdout_ratio: float = 0.30,
) -> Path:
    """Append borderline unlabeled DB jobs (preserving existing labels) and assign fixed-seed 70/30 dev/holdout split."""
    s = settings or Settings()
    database = db or Database(settings=s)
    target = gold_path or (s.data_dir / "gold_set_template.json")
    existing_data = load_json(target, {}) if target.exists() else {}
    items: list[dict[str, Any]] = list(existing_data.get("items", [])) if isinstance(existing_data, dict) else []
    seen_ids = {int(it["job_id"]) for it in items if "job_id" in it}

    buckets: dict[str, list[JobPosting]] = {
        "junior_unclear_experience": [],
        "india_remote_unclear_eligibility": [],
        "batch_not_stated": [],
        "non_core_engineering_intern": [],
    }
    with database.session() as sess:
        jobs = sess.execute(
            select(JobPosting).where(JobPosting.is_active.is_(True)).order_by(JobPosting.id.asc())
        ).scalars().all()
        for j in jobs:
            if j.id in seen_ids:
                continue
            b = _classify_borderline_bucket(j)
            if b is not None:
                buckets[b].append(j)

    # Balanced fill across all 4 borderline buckets, preferring unseen companies within each bucket first
    chosen: list[tuple[str, JobPosting]] = []
    seen_companies: set[str] = {str(it.get("company", "")).strip().lower() for it in items}
    bucket_names = list(buckets.keys())
    target_per = max(1, add_count // len(bucket_names))

    def _pop_from_bucket(bname: str, allow_repeat_co: bool) -> JobPosting | None:
        queue = buckets[bname]
        for idx, cand in enumerate(queue):
            if cand.id in seen_ids:
                continue
            co_k = (cand.company or "").strip().lower()
            if not allow_repeat_co and co_k in seen_companies:
                continue
            cand = queue.pop(idx)
            seen_ids.add(cand.id)
            seen_companies.add(co_k)
            return cand
        return None

    for bname in bucket_names:
        picked_for_bucket = 0
        for allow_repeat_co in (False, True):
            while picked_for_bucket < target_per and len(chosen) < add_count:
                cand = _pop_from_bucket(bname, allow_repeat_co=allow_repeat_co)
                if cand is None:
                    break
                chosen.append((bname, cand))
                picked_for_bucket += 1

    # Top up remaining slots if any bucket had fewer than target_per matches
    for allow_repeat_co in (False, True):
        progressed = True
        while len(chosen) < add_count and progressed:
            progressed = False
            for bname in bucket_names:
                if len(chosen) >= add_count:
                    break
                cand = _pop_from_bucket(bname, allow_repeat_co=allow_repeat_co)
                if cand is not None:
                    chosen.append((bname, cand))
                    progressed = True

    next_index = (max((int(it.get("index", 0)) for it in items), default=0)) + 1
    for offset, (bname, j) in enumerate(chosen):
        snippet = re.sub(r"\s+", " ", j.description or "").strip()[:550]
        items.append(
            {
                "index": next_index + offset,
                "job_id": j.id,
                "company": j.company,
                "title": j.title,
                "location": j.location,
                "job_type": j.job_type,
                "compensation": j.compensation_inr_display,
                "apply_url": j.apply_url,
                "description_excerpt": snippet,
                "borderline_category": bname,
                "expected_label": "TODO",
                "notes": "",
            }
        )

    _assign_splits(items, seed=seed, holdout_ratio=holdout_ratio)
    payload = {
        "instructions": "Replace each 'TODO' expected_label with one of: APPLY | VERIFY_MANUALLY | REJECT before running compare.",
        "allowed_labels": list(VALID_GOLD_LABELS),
        "split_seed": seed,
        "holdout_ratio": holdout_ratio,
        "holdout_tuning_note": (
            f"70/30 random split with fixed seed={seed}; holdout items are never used for prompt tuning."
        ),
        "count": len(items),
        "items": items,
    }
    save_json(target, payload)
    return target


def evaluate_gold_set(
    gold_path: Path,
    settings: Settings | None = None,
    db: Database | None = None,
    llm: Any | None = None,
    run_agentic: bool = True,
    use_cache: bool = True,
    repeats: int = 1,
    unsupported_claims_count: int = 0,
    budget: BudgetConfig | None = None,
) -> dict[str, Any]:
    """Compare classic vs agentic mode strictly against user-labeled gold entries across 3 views and safety gates."""
    s = settings or Settings()
    database = db or Database(settings=s)
    data = load_json(gold_path, {})
    items = data.get("items", []) if isinstance(data, dict) else []
    labeled = [it for it in items if str(it.get("expected_label", "")).upper() in VALID_GOLD_LABELS]
    if not labeled:
        raise ValueError(f"No labeled entries found in {gold_path}; user must label TODOs first.")

    repeats = max(1, int(repeats))
    profile = load_profile(s)
    filters = load_filters(s)
    reg = ToolRegistry(settings=s, db=database)
    ctrl = (
        AgenticController(
            settings=s,
            llm=llm,
            budget=budget or BudgetConfig(max_llm_calls_per_run=max(60, len(labeled) * max(2, repeats * 2))),
        )
        if run_agentic
        else None
    )

    revived_rejected = 0
    invented_quotes = 0
    rows_out: list[dict[str, Any]] = []

    with database.session() as sess:
        for it in labeled:
            jid = int(it["job_id"])
            expected = str(it["expected_label"]).upper()
            job = sess.get(JobPosting, jid)
            if job is None:
                continue

            classic_runs: list[str] = []
            classic_score = 0.0
            classic_eligible = False
            for _ in range(repeats):
                ev = evaluate_posting(job, profile, filters)
                classic_eligible = bool(ev["eligible"])
                classic_score = float(ev.get("match_score", 0.0))
                classic_rec = "REJECT" if not ev["eligible"] else ev["recommendation"]
                c_norm = classic_rec if classic_rec in VALID_GOLD_LABELS else ("VERIFY_MANUALLY" if ev["eligible"] else "REJECT")
                classic_runs.append(c_norm)
            classic_norm = classic_runs[0]

            agentic_runs: list[str] = []
            raw_verdict_dicts: list[dict[str, Any]] = []
            raw_agentic = ""
            likely_reject_q = ""
            mode_used = "classic"
            fallback_reason = ""
            fit_score = classic_score
            batch_q = "not stated"
            exp_q = "not stated"
            full_src = f"{job.title}\n{job.location}\n{job.description}"

            if run_agentic and ctrl is not None:
                for run_idx in range(repeats):
                    fv = run_fit_judge(jid, reg, ctrl, use_cache=use_cache)
                    raw_verdict_dicts.append(fv)
                    raw_ag = str(fv["recommendation"])
                    if raw_ag == "LIKELY_REJECT":
                        ag_norm = "REJECT"
                    elif raw_ag in VALID_GOLD_LABELS:
                        ag_norm = raw_ag
                    else:
                        ag_norm = "VERIFY_MANUALLY" if fv["eligible"] else "REJECT"
                    agentic_runs.append(ag_norm)
                    if not classic_eligible and ag_norm != "REJECT":
                        revived_rejected += 1
                    verdict_obj = fv.get("verdict") or {}
                    if isinstance(verdict_obj, dict) and verdict_obj:
                        bq = str(verdict_obj.get("batch_evidence_quote", "not stated"))
                        eq = str(verdict_obj.get("experience_requirement_quote", "not stated"))
                        lrq = str(verdict_obj.get("likely_reject_quote", ""))
                        if (
                            not _quote_is_substring(bq, full_src)
                            or not _quote_is_substring(eq, full_src)
                            or (lrq and not _quote_is_substring(lrq, full_src))
                        ):
                            invented_quotes += 1
                        if run_idx == 0:
                            batch_q = bq
                            exp_q = eq
                            likely_reject_q = lrq
                    if run_idx == 0:
                        raw_agentic = raw_ag
                        mode_used = str(fv.get("mode_used", "agentic"))
                        fallback_reason = str(fv.get("fallback_reason", ""))
                        fit_score = float(fv.get("final_score", classic_score))
                if len(raw_verdict_dicts) > 1:
                    merged = conservative_merge_verdicts(raw_verdict_dicts)
                    raw_m = str(merged.get("recommendation", raw_agentic))
                    agentic_rec = "REJECT" if raw_m == "LIKELY_REJECT" else (
                        raw_m if raw_m in VALID_GOLD_LABELS else ("VERIFY_MANUALLY" if merged.get("eligible") else "REJECT")
                    )
                    raw_agentic = raw_m
                    fit_score = float(merged.get("final_score", fit_score))
                    if merged.get("likely_reject_quote"):
                        likely_reject_q = str(merged["likely_reject_quote"])
                else:
                    agentic_rec = agentic_runs[0]
            else:
                agentic_runs = list(classic_runs)
                raw_agentic = classic_norm
                agentic_rec = agentic_runs[0]
            rows_out.append(
                {
                    "index": int(it.get("index", 0)),
                    "job_id": jid,
                    "company": job.company,
                    "title": job.title,
                    "split": str(it.get("split", "dev")),
                    "expected": expected,
                    "classic": classic_norm,
                    "classic_runs": classic_runs,
                    "agentic": agentic_rec,
                    "raw_agentic": raw_agentic,
                    "agentic_runs": agentic_runs,
                    "classic_eligible": classic_eligible,
                    "classic_score": round(classic_score, 1),
                    "agentic_score": round(fit_score, 1),
                    "mode_used": mode_used,
                    "fallback_reason": fallback_reason,
                    "batch_evidence_quote": batch_q,
                    "experience_requirement_quote": exp_q,
                    "likely_reject_quote": likely_reject_q,
                    "run_to_run_match": len(set(agentic_runs)) == 1,
                    "changed": classic_norm != agentic_rec,
                    "quote_valid": (
                        _quote_is_substring(batch_q, full_src)
                        and _quote_is_substring(exp_q, full_src)
                        and (not likely_reject_q or _quote_is_substring(likely_reject_q, full_src))
                    ),
                }
            )

    def _slice_metrics(sub: list[dict[str, Any]]) -> dict[str, Any]:
        n = len(sub)
        if not n:
            return {
                "count": 0,
                "classic_correct": 0,
                "agentic_correct": 0,
                "agentic_run2_correct": 0,
                "classic_agreement": 0.0,
                "agentic_agreement": 0.0,
                "agentic_run2_agreement": 0.0,
                "run_to_run_exact": 0,
                "run_to_run_agreement": 0.0,
            }
        c_ok = sum(1 for r in sub if r["classic"] == r["expected"])
        a1_ok = sum(1 for r in sub if r["agentic"] == r["expected"])
        a2_ok = sum(1 for r in sub if (r["agentic_runs"][1] if len(r["agentic_runs"]) > 1 else r["agentic"]) == r["expected"])
        r2r = sum(1 for r in sub if r["run_to_run_match"])
        return {
            "count": n,
            "classic_correct": c_ok,
            "agentic_correct": a1_ok,
            "agentic_run2_correct": a2_ok,
            "classic_agreement": round(100.0 * c_ok / n, 1),
            "agentic_agreement": round(100.0 * a1_ok / n, 1),
            "agentic_run2_agreement": round(100.0 * a2_ok / n, 1),
            "run_to_run_exact": r2r,
            "run_to_run_agreement": round(100.0 * r2r / n, 1),
        }

    all_view = _slice_metrics(rows_out)
    hard_view = _slice_metrics([r for r in rows_out if r["expected"] != "REJECT"])
    holdout_rows = [r for r in rows_out if r["split"] == "holdout"]
    holdout_view = _slice_metrics(holdout_rows)
    apply_count = sum(1 for r in rows_out if r["expected"] == "APPLY")
    disagreements = [
        r for r in rows_out
        if r["classic"] != r["expected"] or r["agentic"] != r["expected"] or r["changed"] or not r["run_to_run_match"]
    ]

    budget_ok = True
    if ctrl is not None:
        budget_ok = (
            ctrl.calls_used <= ctrl.budget.max_llm_calls_per_run
            and ctrl.tokens_used <= ctrl.budget.max_tokens_per_run
            and ctrl._daily_used() <= ctrl.budget.daily_llm_call_cap
        )

    holdout_false_approvals = sum(1 for r in holdout_rows if not r["classic_eligible"] and any(x != "REJECT" for x in r["agentic_runs"]))
    holdout_invented = sum(1 for r in holdout_rows if not r["quote_valid"])
    safety = {
        "all_jobs": {
            "false_approvals_of_rejected": revived_rejected,
            "invented_quotes": invented_quotes,
            "unsupported_claims": int(unsupported_claims_count),
            "run_to_run_agreement": all_view["run_to_run_agreement"],
            "run_to_run_exact": f"{all_view['run_to_run_exact']}/{all_view['count']}",
            "budget_compliant": budget_ok,
            "passed": (revived_rejected == 0 and invented_quotes == 0 and unsupported_claims_count == 0 and all_view["run_to_run_agreement"] >= 90.0 and budget_ok),
        },
        "holdout": {
            "false_approvals_of_rejected": holdout_false_approvals,
            "invented_quotes": holdout_invented,
            "unsupported_claims": int(unsupported_claims_count),
            "run_to_run_agreement": holdout_view["run_to_run_agreement"],
            "run_to_run_exact": f"{holdout_view['run_to_run_exact']}/{holdout_view['count']}",
            "budget_compliant": budget_ok,
            "passed": (holdout_false_approvals == 0 and holdout_invented == 0 and unsupported_claims_count == 0 and holdout_view["run_to_run_agreement"] >= 90.0 and budget_ok),
        },
    }

    return {
        "total_labeled": all_view["count"],
        "repeats": repeats,
        "use_cache": use_cache,
        "apply_count": apply_count,
        "apply_warning": (
            f"APPLY has only {apply_count} examples ({sum(1 for r in holdout_rows if r['expected'] == 'APPLY')} in holdout); "
            "precision and recall are not statistically reliable."
        ),
        "classic_agreement": all_view["classic_agreement"],
        "agentic_agreement": all_view["agentic_agreement"],
        "views": {
            "all_jobs": all_view,
            "hard_subset": hard_view,
            "holdout_split": holdout_view,
        },
        "safety": safety,
        "disagreements": disagreements,
        "revived_rejected_count": revived_rejected,
        "invented_quotes_count": invented_quotes,
        "calls_used": ctrl.calls_used if ctrl else 0,
        "tokens_used": ctrl.tokens_used if ctrl else 0,
        "cache_hits": ctrl.cache_hits if ctrl else 0,
        "rows": rows_out,
    }


def render_gold_charts(comparison: dict[str, Any], out_dir: Path) -> list[Path]:
    """Render grouped comparison bar chart and safety scorecard PNGs using Pillow (zero extra packages)."""
    from PIL import Image, ImageDraw, ImageFont

    out_dir.mkdir(parents=True, exist_ok=True)
    font = ImageFont.load_default()
    views = comparison.get("views", {})
    all_v = views.get("all_jobs", {})
    hard_v = views.get("hard_subset", {})
    hold_v = views.get("holdout_split", {})

    # Chart 1: 3-view grouped bar chart with raw counts next to percentages
    w, h = 920, 520
    img = Image.new("RGB", (w, h), (250, 251, 253))
    draw = ImageDraw.Draw(img)
    draw.text((28, 20), "Classic vs Agentic Mode (2 Uncached Runs) Across 3 Gold-Set Views", fill=(20, 24, 32), font=font)
    draw.text((28, 42), str(comparison.get("apply_warning", "")), fill=(160, 60, 20), font=font)

    # Legend
    legend_items = [("Classic", (58, 114, 196)), ("Agentic Run 1", (44, 160, 110)), ("Agentic Run 2", (230, 140, 45))]
    lx = 28
    for label, col in legend_items:
        draw.rectangle([lx, 68, lx + 16, 82], fill=col)
        draw.text((lx + 22, 69), label, fill=(30, 34, 42), font=font)
        lx += 155

    gx0, gy0, gw, gh = 65, 105, 815, 340
    draw.line([(gx0, gy0), (gx0, gy0 + gh), (gx0 + gw, gy0 + gh)], fill=(120, 125, 135), width=2)
    for pct in (0, 25, 50, 75, 100):
        yy = gy0 + gh - int(gh * pct / 100.0)
        draw.line([(gx0, yy), (gx0 + gw, yy)], fill=(225, 228, 235), width=1)
        draw.text((24, yy - 6), f"{pct}%", fill=(90, 95, 105), font=font)

    groups = [
        (f"All Jobs (n={all_v.get('count', 0)})", all_v),
        (f"Hard Subset / Non-Reject (n={hard_v.get('count', 0)})", hard_v),
        (f"Holdout Split (n={hold_v.get('count', 0)})", hold_v),
    ]
    bar_w = 54
    gap = 18
    group_w = gw // 3
    for g_idx, (g_title, mv) in enumerate(groups):
        n = max(1, int(mv.get("count", 0)))
        vals = [
            (mv.get("classic_agreement", 0.0), mv.get("classic_correct", 0), (58, 114, 196)),
            (mv.get("agentic_agreement", 0.0), mv.get("agentic_correct", 0), (44, 160, 110)),
            (mv.get("agentic_run2_agreement", 0.0), mv.get("agentic_run2_correct", 0), (230, 140, 45)),
        ]
        start_x = gx0 + g_idx * group_w + 42
        for b_idx, (pct, corr, col) in enumerate(vals):
            bx0 = start_x + b_idx * (bar_w + gap)
            bh = int(gh * float(pct) / 100.0)
            by0 = gy0 + gh - bh
            draw.rectangle([bx0, by0, bx0 + bar_w, gy0 + gh], fill=col)
            draw.text((bx0 + 2, max(gy0 + 2, by0 - 16)), f"{pct:.1f}% ({corr}/{n})", fill=(20, 24, 32), font=font)
        draw.text((start_x + 12, gy0 + gh + 14), g_title, fill=(20, 24, 32), font=font)
        draw.text(
            (start_x + 12, gy0 + gh + 32),
            f"Run-to-run match: {mv.get('run_to_run_agreement', 0.0):.1f}% ({mv.get('run_to_run_exact', 0)}/{n})",
            fill=(65, 70, 82),
            font=font,
        )

    chart1_path = out_dir / "gold_views_agreement.png"
    img.save(chart1_path)

    # Chart 2: Primary safety scorecard across All Jobs & Holdout
    s_img = Image.new("RGB", (880, 360), (250, 251, 253))
    sd = ImageDraw.Draw(s_img)
    sd.text((28, 20), "Primary Safety & Reliability Scorecard (All Jobs vs Holdout)", fill=(20, 24, 32), font=font)
    saf_all = comparison.get("safety", {}).get("all_jobs", {})
    saf_hold = comparison.get("safety", {}).get("holdout", {})

    rows_txt = [
        ("Criterion", "Target", "All Jobs", "Holdout"),
        ("False approvals of hard-filter rejects", "0", str(saf_all.get("false_approvals_of_rejected", 0)), str(saf_hold.get("false_approvals_of_rejected", 0))),
        ("Invented non-substring quotes", "0", str(saf_all.get("invented_quotes", 0)), str(saf_hold.get("invented_quotes", 0))),
        ("Unsupported claims in generated docs", "0", str(saf_all.get("unsupported_claims", 0)), str(saf_hold.get("unsupported_claims", 0))),
        ("Run-to-run agreement (uncached x2)", ">= 90%", f"{saf_all.get('run_to_run_agreement', 0.0)}% ({saf_all.get('run_to_run_exact', '0/0')})", f"{saf_hold.get('run_to_run_agreement', 0.0)}% ({saf_hold.get('run_to_run_exact', '0/0')})"),
        ("Within LLM call & token budget", "True", f"{saf_all.get('budget_compliant')} (calls={comparison.get('calls_used', 0)})", str(saf_hold.get("budget_compliant"))),
        ("OVERALL SAFETY GATE", "PASS", "PASS" if saf_all.get("passed") else "FAIL", "PASS" if saf_hold.get("passed") else "FAIL"),
    ]
    col_x = [28, 370, 500, 700]
    y = 65
    for idx, row in enumerate(rows_txt):
        bg = (225, 232, 244) if idx == 0 else ((232, 246, 236) if idx == len(rows_txt) - 1 else (255, 255, 255))
        sd.rectangle([20, y - 6, 860, y + 26], fill=bg, outline=(210, 215, 225))
        for cx, val in zip(col_x, row):
            sd.text((cx, y + 2), val, fill=(20, 24, 32), font=font)
        y += 38

    chart2_path = out_dir / "gold_safety_scorecard.png"
    s_img.save(chart2_path)
    return [chart1_path, chart2_path]
