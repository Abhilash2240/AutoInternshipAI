"""Agent 3: Resume Tailoring Agent (7 tracks + per-job tailoring, Jinja2/pdfLaTeX 1-page PDF + auto page-fill, strict fact check)."""

from __future__ import annotations

import copy
import re
import shutil
from pathlib import Path
from typing import Any

from autointernship.agents.base import AgentResult, BaseAgent
from autointernship.jd_tailoring import classify_jd_keywords, compute_ats_coverage, verified_synonym_aliases
from autointernship.latex_renderer import (
    check_pdf_parse,
    compile_latex_to_pdf,
    extract_pdf_text_pymupdf,
    measure_pdf_layout,
    render_jinja_tex,
    resolve_pdflatex,
)
from autointernship.models import JobPosting, ResumeArtifact
from autointernship.self_assessed import generate_self_assessed_questions, load_self_assessed
from autointernship.utils.naming import resolve_job_paths

TRACKS = ("swe", "backend", "python", "aiml", "genai", "fullstack", "ai_evaluation_content")

TRACK_META = {
    "swe": {
        "label": "Software Development Engineer",
        "focus": "Python backend systems, data structures and algorithms, SQL databases, and automated testing",
        "skill_order": ["Languages", "Backend and Databases", "Tools", "AI/ML"],
    },
    "backend": {
        "label": "Backend Developer",
        "focus": "FastAPI REST APIs, relational database design, ETL pipelines, and reliable service orchestration",
        "skill_order": ["Backend and Databases", "Languages", "Tools", "AI/ML"],
    },
    "python": {
        "label": "Python Developer",
        "focus": "Python engineering, AST tooling, SQLAlchemy persistence, data pipelines, and Pytest verification",
        "skill_order": ["Languages", "Backend and Databases", "Tools", "AI/ML"],
    },
    "aiml": {
        "label": "AI/ML Engineer",
        "focus": "applied machine learning, ML lifecycle reliability, drift monitoring, and semantic embeddings",
        "skill_order": ["AI/ML", "Languages", "Backend and Databases", "Tools"],
    },
    "genai": {
        "label": "Generative AI and Agentic AI Developer",
        "focus": "LLM API integration, agentic workflows, semantic retrieval, and bounded human-approved automation",
        "skill_order": ["AI/ML", "Backend and Databases", "Languages", "Tools"],
    },
    "fullstack": {
        "label": "Full Stack Developer",
        "focus": "React frontends paired with FastAPI backends, SQL databases, and containerized deployment",
        "skill_order": ["Backend and Databases", "Languages", "Tools", "AI/ML"],
    },
    "ai_evaluation_content": {
        "label": "AI Evaluation and Content Quality",
        "focus": "AI systems, content quality, LLM evaluation, structured output validation, and analytical problem-solving",
        "skill_order": ["Communication", "Analytical Skills", "AI/ML", "Evaluation and Quality", "Tools"],
        "use_overleaf_headings": True,
    },
}

TECH_TOKEN_RE = re.compile(r"\b(?:[A-Z]{2,}[A-Za-z0-9+#.-]*|[A-Za-z]+[0-9+#.]+[A-Za-z0-9+#.]*)\b")
NUM_TOKEN_RE = re.compile(r"(?<![\w.])\d+(?:\.\d+)?%?\+?(?![\w])")
PLACEHOLDER_RE = re.compile(r"\[(?:company|role|insert[^\]]*|your [^\]]*)\]|\bTODO\b|\bTBD\b|\bXXX+\b", re.I)
FORBIDDEN_CLAIM_RULES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bhands[- ]on\s+experience\b", re.I), "forbidden unsupported phrase 'hands-on experience'"),
    (re.compile(r"\bled\b", re.I), "forbidden leadership claim 'led' (no team-lead role in facts)"),
    (re.compile(r"\bproduction\b", re.I), "forbidden claim 'production'"),
    (re.compile(r"\bdeployed\b", re.I), "forbidden claim 'deployed'"),
    (re.compile(r"\bimproved\b", re.I), "forbidden unverified metric/claim 'improved'"),
    (re.compile(r"\bspearheaded\b|\barchitected\b", re.I), "forbidden exaggerated verb"),
    (re.compile(r"\b(?:worked\s+extensively|extensive\s+experience|deep\s+expertise|proven\s+track\s+record|seasoned|mastered|expert\s+in|pioneered)\b", re.I), "forbidden overclaim phrase"),
]
COMMON_TECH_TERMS = [
    "python", "java", "javascript", "typescript", "c++", "golang", "rust", "ruby", "php", "scala", "kotlin",
    "sql", "postgresql", "sqlite", "mysql", "mongodb", "redis", "cassandra", "dynamodb",
    "fastapi", "django", "flask", "spring boot", "express", "react", "angular", "vue", "next.js", "node.js",
    "docker", "kubernetes", "terraform", "ansible", "jenkins", "aws", "gcp", "azure", "kafka", "spark",
    "pytorch", "tensorflow", "keras", "mlflow", "prometheus", "grafana", "pandera", "networkx",
    "sqlalchemy", "alembic", "sentence-bert", "langgraph", "langchain", "playwright", "pytest", "graphql",
]


def _split_sentences(text: str) -> list[str]:
    """Split text into sentences without breaking decimals (8.9/10), Node.js, or B.Tech."""
    sentences: list[str] = []
    for raw_para in text.splitlines():
        para = re.sub(r"\s+", " ", raw_para).strip()
        if not para:
            continue
        if re.match(r"^(?:Dear\b|Sincerely\b|Best\s+regards\b)", para, re.I) or len(para.split()) <= 3:
            sentences.append(para)
            continue
        parts = re.split(r"(?<!\d)(?<!\bB)(?<!\bRs)(?<!\bDr)(?<!\bMr)\.(?=\s+[A-Z0-9]|\s*$)|[!?]+(?=\s|$)", para)
        for p in parts:
            cleaned = p.strip()
            if cleaned:
                sentences.append(cleaned if cleaned.endswith((".", "!", "?", ",")) else f"{cleaned}.")
    return sentences


def _build_fact_catalog(master_facts: dict[str, Any], profile: dict[str, Any]) -> list[str]:
    """Flatten master_resume_facts.json and verified profile facts into auditable fact strings."""
    facts: list[str] = []
    hdr = master_facts.get("header", {})
    if hdr:
        facts.append(f"Header: {hdr.get('name', '')}, {hdr.get('location', '')}, {hdr.get('leetcode_note', '')}")
    for ed in master_facts.get("education", []):
        facts.append(f"Education: {ed.get('school', '')} — {ed.get('degree', '')} ({ed.get('period', '')}) CGPA {ed.get('cgpa', '')}")
    for p in master_facts.get("projects", []):
        all_bullets = list(p.get("bullets", [])) + list(p.get("overleaf_bullets", []))
        all_stack = list(p.get("stack", [])) + list(p.get("overleaf_stack", []))
        facts.append(f"Project {p.get('name', '')} ({p.get('year', '')}) stack {', '.join(all_stack)}: {' '.join(all_bullets)}")
    for ach in master_facts.get("achievements", []):
        facts.append(f"Achievement: {ach}")
    for cat, items in master_facts.get("skills", {}).items():
        facts.append(f"Skills ({cat}): {', '.join(items)}")
    if master_facts.get("profile_additional_skills"):
        facts.append("Profile skills: " + ", ".join(master_facts["profile_additional_skills"]))
    for cert in master_facts.get("certifications", []):
        facts.append(f"Certification: {cert}")
    if master_facts.get("summary"):
        facts.append(f"Master summary: {master_facts['summary']}")
    ev_sum = master_facts.get("summaries", {}).get("ai_evaluation_content", {}).get("text")
    if ev_sum:
        facts.append(f"Overleaf summary: {ev_sum}")
    avail = profile.get("availability", {})
    if avail:
        facts.append(
            "Availability: "
            f"{avail.get('internship_start', '')} {avail.get('internship_duration', '')} {avail.get('full_time_availability', '')}"
        )
    if profile.get("workAuthDetails"):
        facts.append(f"Work authorization: {profile['workAuthDetails']}")
    return facts


def verify_claims(
    text: str,
    master_facts: dict[str, Any],
    profile: dict[str, Any],
    llm: Any | None = None,
    target_company: str = "",
    target_title: str = "",
    allow_user_verbatim_summary: bool = False,
) -> dict[str, Any]:
    """Sentence-level claim verifier + strict rules + optional LLM-as-judge."""
    sentences = _split_sentences(text)
    fact_catalog = _build_fact_catalog(master_facts, profile)
    allowed_blob = " ".join(fact_catalog + [str(profile.get("skills", [])), str(profile.get("email", "")), str(profile.get("fullName", ""))]).lower()
    company_tokens = {tok: tok for tok in re.findall(r"[A-Za-z0-9]+", target_company or "")}
    facts_with_company = {**master_facts, **({"_target_company": list(company_tokens.keys())} if company_tokens else {})}

    rows: list[dict[str, Any]] = []
    for sent in sentences:
        low = sent.lower()
        sent_for_check = sent
        if target_title:
            sent_for_check = re.sub(re.escape(target_title), "target role", sent_for_check, flags=re.I)
        low_for_check = sent_for_check.lower()
        reasons: list[str] = []

        cand_name_low = str(profile.get("fullName", "")).strip().lower()
        name_rev = " ".join(reversed(cand_name_low.split())) if cand_name_low else ""
        is_salutation = bool(
            re.match(r"^(?:\[?add a personal sentence\]?|dear\b.*hiring team|sincerely|best regards)\b", low)
            or (cand_name_low and (low == cand_name_low or low == name_rev))
        )
        is_closing_interest = bool(
            target_company
            and target_company.lower() in low
            and any(k in low for k in ("look forward", "welcome the opportunity", "thank you", "excited to", "eager to", "applying for"))
        )
        if PLACEHOLDER_RE.search(sent):
            reasons.append("contains unresolved placeholder")

        if not is_salutation:
            for pat, msg in FORBIDDEN_CLAIM_RULES:
                if allow_user_verbatim_summary and "hands-on experience" in msg:
                    continue
                if pat.search(sent_for_check):
                    reasons.append(msg)

            fc = fact_check_text(f"{profile.get('email', '')} {sent_for_check}", facts_with_company, profile)
            if fc["new_numbers"]:
                reasons.append(f"unsupported numbers: {', '.join(fc['new_numbers'])}")
            if fc["new_terms"]:
                reasons.append(f"unsupported terms: {', '.join(fc['new_terms'])}")

            for tech in COMMON_TECH_TERMS:
                if re.search(r"(?<![a-z0-9])" + re.escape(tech) + r"(?![a-z0-9])", low_for_check):
                    if not re.search(r"(?<![a-z0-9])" + re.escape(tech) + r"(?![a-z0-9])", allowed_blob):
                        reasons.append(f"unsupported skill '{tech}'")

        sent_words = {
            w for w in re.findall(r"[a-z0-9+#-]+", low)
            if len(w) >= 3 and w not in {"the", "and", "for", "with", "this", "that", "from", "role", "team", "are", "was", "have"}
        }
        best_fact = "Target company/role salutation" if is_salutation else ("Target company closing/interest (no technical claim)" if is_closing_interest else "NO MATCHING FACT")
        best_hits = 0
        if not is_salutation and not is_closing_interest:
            for fact in fact_catalog:
                f_low = fact.lower()
                hits = sum(1 for w in sent_words if w in f_low)
                if hits > best_hits:
                    best_hits = hits
                    best_fact = fact[:220]
            if best_hits < 2 and len(sent.split()) >= 5:
                reasons.append("no matching supporting fact in master_resume_facts.json")

        rows.append(
            {
                "sentence": sent,
                "supporting_fact": best_fact,
                "passed": len(reasons) == 0,
                "status": "PASS" if len(reasons) == 0 else "FAIL",
                "reason": "; ".join(reasons) if reasons else "Verified against master_resume_facts.json",
            }
        )

    llm_judge_used = False
    llm_judge_error = ""
    if llm is not None and rows:
        numbered = "\n".join(f"{i+1}. {r['sentence']}" for i, r in enumerate(rows))
        facts_str = "\n".join(f"- {f}" for f in fact_catalog)
        judge_prompt = (
            "You are a strict resume/cover-letter fact auditor. Verify EVERY numbered sentence ONLY against the verified facts below.\n"
            f"Target company & role being applied for (expressing interest in or seeking this role/company is allowed): {target_company or 'N/A'} | {target_title or 'N/A'}\n\n"
            f"VERIFIED FACTS:\n{facts_str}\n\n"
            f"SENTENCES TO AUDIT:\n{numbered}\n\n"
            "Mark supported=false if a sentence asserts ANY skill, employer, past internship, metric, tool, leadership ('led'), "
            "'hands-on experience', 'production', 'deployed', or 'improved' not explicitly proven by the VERIFIED FACTS.\n"
            f"Greeting/closing lines like 'Dear <Company> Hiring Team,' and 'Sincerely, {profile.get('fullName', 'Candidate')}' are supported=true.\n"
            'Return JSON: {"results": [{"index": 1, "supported": true, "supporting_fact": "...", "reason": "..."}]}'
        )
        jresp = llm.generate(judge_prompt, expect_json=True)
        if jresp.ok and isinstance(jresp.data, dict) and isinstance(jresp.data.get("results"), list):
            llm_judge_used = True
            by_idx = {int(item.get("index", 0)): item for item in jresp.data["results"] if isinstance(item, dict) and str(item.get("index", "")).isdigit()}
            for i, row in enumerate(rows, start=1):
                jitem = by_idx.get(i)
                if jitem is not None and not bool(jitem.get("supported", True)):
                    row["passed"] = False
                    row["status"] = "FAIL"
                    jreason = str(jitem.get("reason") or "LLM judge marked sentence unsupported")
                    row["reason"] = f"{row['reason']}; LLM judge: {jreason}" if row["reason"] != "Verified against master_resume_facts.json" else f"LLM judge: {jreason}"
        elif not jresp.ok:
            llm_judge_error = jresp.error or "LLM judge unavailable"

    return {
        "passed": all(r["passed"] for r in rows) if rows else False,
        "claims_table": rows,
        "flagged_sentences": [r["sentence"] for r in rows if not r["passed"]],
        "llm_judge_used": llm_judge_used,
        "llm_judge_error": llm_judge_error,
    }


def format_claims_table_markdown(claims: dict[str, Any], title: str = "Claims Verification Table") -> str:
    lines = [
        f"### {title} (`{'PASS' if claims.get('passed') else 'FAIL'}`)",
        "",
        "| # | Sentence | Supporting Fact | Result | Notes |",
        "|---:|---|---|---|---|",
    ]
    for idx, r in enumerate(claims.get("claims_table", []), start=1):
        s = r["sentence"].replace("|", "/").replace("\n", " ")
        f = r["supporting_fact"].replace("|", "/").replace("\n", " ")
        n = r["reason"].replace("|", "/").replace("\n", " ")
        lines.append(f"| {idx} | {s} | {f} | {r['status']} | {n} |")
    lines.append("")
    return "\n".join(lines)


def fact_check_text(
    candidate_text: str,
    master_facts: dict[str, Any],
    profile: dict[str, Any],
    self_assessed: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Verify every number, technical term, contact detail, and placeholder against master facts + profile."""
    sa_names = [e.get("skill", "") for e in (self_assessed or []) if e.get("skill")]
    syn_aliases = sorted(verified_synonym_aliases(master_facts, profile))
    allowed_blob = " ".join(
        [
            str(master_facts),
            str(profile.get("skills", [])),
            str(profile.get("email", "")),
            str(profile.get("phone", "")),
            str(profile.get("github", "")),
            str(profile.get("leetcode", "")),
            str(profile.get("linkedin", "")),
            str(profile.get("education", [])),
            " ".join(syn_aliases),
            " ".join(sa_names),
        ]
    ).lower()

    allowed_nums = set(NUM_TOKEN_RE.findall(allowed_blob))
    cand_nums = set(NUM_TOKEN_RE.findall(candidate_text.lower()))
    new_numbers = sorted(n for n in (cand_nums - allowed_nums) if len(n) > 1 or n.endswith(("%", "+")))

    new_terms: list[str] = []
    for tok in set(TECH_TOKEN_RE.findall(candidate_text)):
        if tok.lower() not in allowed_blob and len(tok) >= 2:
            new_terms.append(tok)

    cand_low = candidate_text.lower()
    for tech in COMMON_TECH_TERMS:
        if re.search(r"(?<![a-z0-9])" + re.escape(tech) + r"(?![a-z0-9])", cand_low):
            if not re.search(r"(?<![a-z0-9])" + re.escape(tech) + r"(?![a-z0-9])", allowed_blob):
                new_terms.append(tech)

    placeholders = sorted(set(PLACEHOLDER_RE.findall(candidate_text)))
    email = str(profile.get("email", "")).lower()
    missing_contact = []
    if email and email not in candidate_text.lower():
        missing_contact.append("email")

    passed = not new_numbers and not new_terms and not placeholders and not missing_contact
    return {
        "passed": passed,
        "new_numbers": new_numbers,
        "new_terms": sorted(new_terms),
        "placeholders": placeholders,
        "missing_contact": missing_contact,
    }


def _safe_filename(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "_", text).strip("_")[:60] or "role"


def _split_achievement(text: str) -> dict[str, str]:
    if ":" in text:
        t, d = text.split(":", 1)
        return {"title": t.strip(), "detail": d.strip()}
    return {"title": "Achievement", "detail": text.strip()}


def _build_achievement_entries(master_facts: dict[str, Any], track: str, jd_low: str = "") -> list[dict[str, str]]:
    meta = master_facts.get("achievements_meta")
    if meta:
        entries = []
        for item in meta:
            raw_text = item.get("overleaf_text") if (track == "ai_evaluation_content" and item.get("overleaf_text")) else item.get("text", "")
            detail = raw_text.split(":", 1)[1].strip() if ":" in raw_text else raw_text
            entries.append({"title": item.get("title", "Achievement"), "detail": detail, "raw": raw_text})
        if jd_low:
            entries.sort(key=lambda a: sum(1 for w in a["raw"].lower().split() if len(w) > 3 and w in jd_low), reverse=True)
        return entries
    return [{**_split_achievement(a), "raw": a} for a in master_facts.get("achievements", [])]


def _build_cert_entries(master_facts: dict[str, Any], track: str) -> list[dict[str, str]]:
    meta = master_facts.get("certifications_meta")
    if meta:
        out = []
        for c in meta:
            nm = c.get("overleaf_name") if (track == "ai_evaluation_content" and c.get("overleaf_name")) else c.get("name", "")
            out.append({"name": nm, "url": c.get("url", "")})
        return out
    return [{"name": c, "url": ""} for c in master_facts.get("certifications", [])]


def _select_content(
    track: str,
    master_facts: dict[str, Any],
    job: JobPosting | None = None,
    custom_summary: str | None = None,
    profile: dict[str, Any] | None = None,
    self_assessed: list[dict[str, str]] | None = None,
    classified_jd: dict[str, Any] | None = None,
    jd_aware: bool = True,
) -> dict[str, Any]:
    t = track if track in TRACK_META else "swe"
    meta = TRACK_META[t]
    all_projects = copy.deepcopy(master_facts.get("projects", []))
    ordered = sorted(all_projects, key=lambda p: (1 if t in p.get("tags", []) else 0), reverse=True)

    jd_low = f"{job.title} {job.description}".lower() if job else ""
    jd_kw_terms = [k["jd_spelling"].lower() for k in (classified_jd or {}).get("keywords", [])]
    if jd_low:
        ordered.sort(
            key=lambda p: (
                sum(3 for s in (list(p.get("stack", [])) + list(p.get("overleaf_stack", []))) if s.lower() in jd_low)
                + (sum(1 for kw in jd_kw_terms if kw in " ".join(p.get("bullets", [])).lower()) if jd_aware else 0)
                + (2 if t in p.get("tags", []) else 0)
            ),
            reverse=True,
        )

    # Pick 4 most relevant projects, keeping verbatim bullets & stacks from merged fact store
    selected_projects: list[dict[str, Any]] = []
    for p in ordered[:4]:
        use_overleaf = (t == "ai_evaluation_content") and bool(p.get("overleaf_bullets"))
        title = p.get("overleaf_title") if (use_overleaf and p.get("overleaf_title")) else p["name"]
        stack = list(p.get("overleaf_stack") if (use_overleaf and p.get("overleaf_stack")) else p.get("stack", []))
        bullets = list(p.get("overleaf_bullets") if use_overleaf else p.get("bullets", []))
        if jd_aware and jd_kw_terms and len(bullets) > 1:
            bullets.sort(key=lambda b: sum(1 for kw in jd_kw_terms if kw in b.lower()), reverse=True)
        selected_projects.append(
            {
                "id": p.get("id", ""),
                "title": title,
                "stack": stack,
                "year": str(p.get("year", "")),
                "all_bullets": bullets,
                "bullets": bullets[:3],  # default 3 bullets/project initially; auto-tuner can expand to all_bullets
            }
        )

    # Order skill categories: track categories first; keep Office tools strictly in ai_evaluation_content
    content_only_skills = {"google workspace", "microsoft office"}
    raw_skills = master_facts.get("skills", {})
    skills_dict = {
        cat: [item for item in items if t == "ai_evaluation_content" or item.lower() not in content_only_skills]
        for cat, items in raw_skills.items()
    }

    # JD-aware honest surfacing: add supported skills from fact store & profile, using JD spelling if supported under synonym
    spelling_overrides = (classified_jd or {}).get("spelling_overrides", {}) if jd_aware else {}
    if jd_aware and spelling_overrides:
        for cat, items in skills_dict.items():
            skills_dict[cat] = [spelling_overrides.get(it, it) for it in items]

    if jd_aware and classified_jd:
        # Map verified profile/additional skills to clean engineering categories
        cat_hints = {
            "Languages": {"javascript", "js", "python", "java", "sql"},
            "Backend and Databases": {"fastapi", "rest", "restful", "rest apis", "postgresql", "postgres", "sqlalchemy", "sqlite", "node.js", "supabase"},
            "AI/ML": {"generative ai", "genai", "llm", "llms", "rag", "langgraph", "prompt engineering", "vector databases", "vector db", "ai agents", "embeddings", "mlflow", "sentence-bert", "machine learning"},
            "Tools": {"docker", "git", "github", "pytest", "playwright", "pydantic", "aws", "azure", "linux", "react", "prometheus", "grafana", "networkx", "gradio", "browser-use"},
        }
        already_lower = {it.lower() for cat in meta["skill_order"] for it in skills_dict.get(cat, [])}
        for kw_item in classified_jd.get("keywords", []):
            if kw_item["status"] not in ("SUPPORTED", "SYNONYM"):
                continue
            sp = kw_item["jd_spelling"]
            canon = kw_item["canonical"]
            if sp.lower() in content_only_skills or sp.lower() in already_lower or canon.lower() in already_lower:
                continue
            target_cat = next((c for c, keys in cat_hints.items() if canon.lower() in keys or sp.lower() in keys), "Tools")
            if target_cat in skills_dict:
                skills_dict[target_cat].append(sp)
                already_lower.add(sp.lower())

    primary_skill_cats = [cat for cat in meta["skill_order"] if cat in skills_dict]
    eng_extra_pool = [cat for cat in ("Languages", "Backend and Databases", "AI/ML", "Tools") if cat in skills_dict] if t != "ai_evaluation_content" else list(skills_dict)
    extra_skill_cats = [cat for cat in eng_extra_pool if cat not in primary_skill_cats]
    ordered_skills = [(cat, skills_dict[cat]) for cat in primary_skill_cats]
    if jd_low:
        ordered_skills.sort(key=lambda ci: sum(1 for item in ci[1] if item.lower() in jd_low), reverse=True)
    extra_skills = [(cat, skills_dict[cat]) for cat in extra_skill_cats]

    # Self-assessed skills go ONLY on separate "Familiar with:" / "Currently learning:" lines inside Skills
    familiar_skills: list[str] = []
    learning_skills: list[str] = []
    shown_sa_entries: list[dict[str, str]] = []
    if self_assessed:
        jd_cov_sa = {s.lower() for s in (classified_jd or {}).get("self_assessed", [])}
        for entry in self_assessed:
            if jd_low and jd_cov_sa and entry["skill"].lower() not in jd_cov_sa and entry["skill"].lower() not in jd_low:
                continue
            shown_sa_entries.append(entry)
            if entry["level"] == "Familiar":
                familiar_skills.append(entry["skill"])
            elif entry["level"] == "Learning":
                learning_skills.append(entry["skill"])

    all_achievements = _build_achievement_entries(master_facts, t, jd_low=jd_low)
    certifications = _build_cert_entries(master_facts, t)

    if t == "ai_evaluation_content":
        summary = master_facts.get("summaries", {}).get("ai_evaluation_content", {}).get("text") or master_facts.get("summary", "")
        projects_heading = "Relevant AI and Technical Projects"
        skills_heading = "Core Skills"
    else:
        ed0 = (master_facts.get("education") or [{}])[0]
        ed_school = ed0.get("school", "Your University")
        ed_deg = ed0.get("degree", "B.Tech in Computer Science")
        ed_cgpa = ed0.get("cgpa", "")
        grad_yr = (profile or {}).get("graduationYear", "2027")
        cgpa_seg = f", CGPA: {ed_cgpa}" if ed_cgpa else ""
        default_sum = master_facts.get("summary") or (
            f"Final-year undergraduate at {ed_school} ({ed_deg}, {grad_yr}{cgpa_seg}) focused on {meta['focus']}."
        )
        summary = custom_summary or default_sum
        projects_heading = "Projects"
        skills_heading = "Technical Skills"

    return {
        "header": master_facts.get("header", {}),
        "summary": summary,
        "education": master_facts.get("education", []),
        "projects": selected_projects,
        "all_projects_pool": ordered,
        "achievements": all_achievements,
        "skills": ordered_skills,
        "extra_skills": extra_skills,
        "familiar_skills": familiar_skills,
        "learning_skills": learning_skills,
        "shown_self_assessed": shown_sa_entries,
        "certifications": certifications,
        "projects_heading": projects_heading,
        "skills_heading": skills_heading,
        "achievements_heading": "Achievements",
    }


def _default_layout() -> dict[str, Any]:
    return {
        "doc_font_option": "10pt",
        "use_half_pt": False,
        "body_size_cmd": r"\small",
        "top_margin": 0.42,
        "bottom_margin": 0.42,
        "left_margin": 0.55,
        "right_margin": 0.55,
        "linespread": 1.03,
        "sec_before": 7.0,
        "sec_after": 4.0,
        "itemsep": 1.5,
        "topsep": 2.0,
        "proj_vspace": 3.0,
        "skill_sep": 2.5,
    }


def _tune_and_compile_latex(
    content: dict[str, Any],
    template_path: Path,
    pdf_path: Path,
    tex_path: Path,
    pdflatex_exe: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Iteratively fill page to 1 page with <= ~0.5in bottom gap: (a) real content -> (b) spacing -> (c) font <=11pt."""
    work = copy.deepcopy(content)
    layout = _default_layout()

    def try_compile(state_content: dict[str, Any], state_layout: dict[str, Any]) -> tuple[dict[str, Any], str]:
        ctx = {**state_content, **state_layout}
        tex = render_jinja_tex(template_path, ctx)
        compile_latex_to_pdf(tex, pdf_path, tex_out=tex_path, pdflatex_exe=pdflatex_exe, timeout_seconds=60)
        metrics = measure_pdf_layout(pdf_path, bottom_margin_in=state_layout["bottom_margin"])
        return metrics, tex

    def within_bounds(m: dict[str, Any]) -> bool:
        return (
            m["pages"] == 1
            and m.get("bottom_edge_gap_in", 1.0) >= 0.35
            and m.get("right_edge_gap_in", 1.0) >= 0.25
        )

    best_content = copy.deepcopy(work)
    best_layout = copy.deepcopy(layout)
    metrics, best_tex = try_compile(best_content, best_layout)

    # Guard if base state spilled onto page 2 or came within 0.35in of bottom edge: reduce bullets cleanly
    if not within_bounds(metrics):
        for trim_projs in (4, 3):
            for cap in (3, 2, 1):
                cand = copy.deepcopy(work)
                cand["projects"] = cand["projects"][:trim_projs]
                for idx, p in enumerate(cand["projects"]):
                    p["bullets"] = p["all_bullets"][: (cap if idx >= 1 or trim_projs == 3 else min(3, cap + 1))]
                m, t = try_compile(cand, best_layout)
                if within_bounds(m):
                    best_content, metrics, best_tex = cand, m, t
                    break
            if within_bounds(metrics):
                break

    # Step (a): add more real bullets / remaining achievements / extra verified skill categories while staying within bounds
    if within_bounds(metrics) and metrics["bottom_gap_in"] > 0.50:
        for idx, _ in enumerate(best_content["projects"]):
            if len(best_content["projects"][idx]["bullets"]) < len(best_content["projects"][idx]["all_bullets"]):
                cand = copy.deepcopy(best_content)
                cand["projects"][idx]["bullets"] = list(cand["projects"][idx]["all_bullets"])
                m, t = try_compile(cand, best_layout)
                if within_bounds(m):
                    best_content, metrics, best_tex = cand, m, t
                    if metrics["bottom_gap_in"] <= 0.50:
                        break

        if metrics["bottom_gap_in"] > 0.50 and best_content.get("extra_skills"):
            for extra_cat in best_content["extra_skills"]:
                cand = copy.deepcopy(best_content)
                cand["skills"].append(extra_cat)
                m, t = try_compile(cand, best_layout)
                if within_bounds(m):
                    best_content, metrics, best_tex = cand, m, t
                    if metrics["bottom_gap_in"] <= 0.50:
                        break

    # Step (b): increase spacing & linespread (capped at 1.10) if bottom gap still > 0.50in
    spacing_ladder = [
        {"itemsep": 2.2, "sec_before": 8.0, "sec_after": 4.5, "proj_vspace": 4.0, "skill_sep": 3.0, "linespread": 1.05},
        {"itemsep": 2.8, "sec_before": 9.5, "sec_after": 5.0, "proj_vspace": 5.0, "skill_sep": 3.5, "linespread": 1.08},
        {"itemsep": 3.5, "sec_before": 11.0, "sec_after": 5.5, "proj_vspace": 6.0, "skill_sep": 4.0, "linespread": 1.10},
    ]
    for step in spacing_ladder:
        if within_bounds(metrics) and metrics["bottom_gap_in"] <= 0.50 and metrics["fill_ratio"] >= 0.90:
            break
        cand_layout = {**best_layout, **step}
        m, t = try_compile(best_content, cand_layout)
        if within_bounds(m):
            best_layout, metrics, best_tex = cand_layout, m, t
        else:
            break

    # Step (c): raise font size 10pt -> 10.5pt -> 11pt (max 11pt) if gap still > 0.50in
    if within_bounds(metrics) and (metrics["bottom_gap_in"] > 0.50 or metrics["fill_ratio"] < 0.90):
        font_ladder = [
            {"doc_font_option": "10pt", "use_half_pt": True},
            {"doc_font_option": "11pt", "use_half_pt": False},
        ]
        for fl in font_ladder:
            cand_layout = {**best_layout, **fl}
            m, t = try_compile(best_content, cand_layout)
            if within_bounds(m):
                best_layout, metrics, best_tex = cand_layout, m, t
                if metrics["bottom_gap_in"] <= 0.50 and metrics["fill_ratio"] >= 0.90:
                    break
            else:
                break

    # Guarantee final files on disk match the winning 1-page configuration
    tex_path.write_text(best_tex, encoding="utf-8")
    compile_latex_to_pdf(best_tex, pdf_path, tex_out=tex_path, pdflatex_exe=pdflatex_exe, timeout_seconds=60)
    final_metrics = measure_pdf_layout(pdf_path, bottom_margin_in=best_layout["bottom_margin"])
    final_metrics["font_pt"] = 10.5 if best_layout["use_half_pt"] else int(best_layout["doc_font_option"].replace("pt", ""))
    final_metrics["linespread"] = best_layout["linespread"]
    return best_content, final_metrics


def content_to_plain_text(content: dict[str, Any]) -> str:
    hdr = content["header"]
    lines = [
        hdr.get("name", ""),
        f"{hdr.get('location', '')} {hdr.get('phone', '')} {hdr.get('email', '')}",
        content["summary"],
    ]
    for ed in content["education"]:
        lines.append(f"{ed['school']} {ed['degree']} {ed['period']} {ed['cgpa']}")
    for proj in content["projects"]:
        lines.append(f"{proj['title']} {proj['year']} {' '.join(proj['stack'])}")
        lines.extend(proj["bullets"])
    for ach in content["achievements"]:
        lines.append(f"{ach['title']}: {ach['detail']}")
    for cat, items in content["skills"]:
        lines.append(f"{cat}: {', '.join(items)}")
    if content.get("familiar_skills"):
        lines.append(f"Familiar with: {', '.join(content['familiar_skills'])}")
    if content.get("learning_skills"):
        lines.append(f"Currently learning: {', '.join(content['learning_skills'])}")
    for cert in content["certifications"]:
        lines.append(cert["name"])
    return "\n".join(lines)


class ResumeTailoringAgent(BaseAgent):
    name = "resume"

    def _llm_summary(self, track: str, master_facts: dict[str, Any], profile: dict[str, Any], job: JobPosting | None) -> tuple[str | None, dict[str, Any]]:
        target_desc = f"for {job.title} at {job.company}" if job else f"for a {TRACK_META.get(track, TRACK_META['swe'])['label']} role"
        allowed_skills = ", ".join(
            [s for items in master_facts.get("skills", {}).values() for s in items]
            + master_facts.get("profile_additional_skills", [])
        )
        proj_names = ", ".join(p["name"].split("–")[0].strip() for p in master_facts.get("projects", []))
        ed0 = (master_facts.get("education") or [{}])[0]
        ed_str = f"{ed0.get('school', 'Your University')}, {ed0.get('degree', 'B.Tech')} ({ed0.get('period', '2027')}, CGPA: {ed0.get('cgpa', 'N/A')})"
        ach_str = "; ".join(master_facts.get("achievements", [])[:3]) or "none listed"
        prompt = (
            f"Write a crisp 2-3 sentence Professional Summary (max 55 words) {target_desc}. "
            f"STRICT GROUNDING RULES: Use ONLY facts, numbers, tools, and project names from this list: "
            f"{ed_str}; "
            f"Projects: {proj_names}; "
            f"Skills: {allowed_skills}; "
            f"Achievements: {ach_str}. "
            f"EXACT TOKENS & WORD RULES: Use exact numbers and tokens as written above (preserve '+' if present). "
            f"NEVER use hyphenated compounds like 'AI-driven', 'ML-powered', or 'full-stack'. "
            f"NEVER use the words 'hands-on experience', 'led', 'production', 'deployed', 'improved', 'spearheaded', or 'architected'. "
            f"Do NOT mention the target company name or introduce ANY new tool, framework, or number not in the list above. "
            f"Return ONLY the plain-text summary paragraph."
        )
        resp = self.llm.generate(prompt)
        meta = {"llm_ok": resp.ok, "provider": resp.provider, "model": resp.model, "error": resp.error, "guard_passed": False}
        if not resp.ok or not resp.text.strip():
            return (None, meta)
        candidate = " ".join(resp.text.strip().splitlines()).strip()
        test_blob = f"{profile.get('email', '')} {candidate}"
        fc = fact_check_text(test_blob, master_facts, profile)
        claims = verify_claims(candidate, master_facts, profile, llm=self.llm)
        meta["guard_passed"] = fc["passed"] and claims["passed"]
        meta["guard_details"] = fc
        meta["claims_check"] = claims
        if meta["guard_passed"]:
            return (candidate, meta)
        return (None, meta)

    def build_track_version(self, track: str, job: JobPosting | None = None, use_llm: bool = False) -> dict[str, Any]:
        if track not in TRACKS:
            track = "swe"
        profile = self.profile()
        master_facts = self.master_facts()
        self_assessed = load_self_assessed(self.settings)
        llm_meta: dict[str, Any] = {}
        custom_summary: str | None = None
        if use_llm and track != "ai_evaluation_content":
            custom_summary, llm_meta = self._llm_summary(track, master_facts, profile, job)

        classified_jd: dict[str, Any] | None = None
        coverage_before: dict[str, Any] | None = None
        if job is not None:
            classified_jd = classify_jd_keywords(job.title, job.description, master_facts, profile, self_assessed)
            baseline_content = _select_content(
                track, master_facts, job=None, custom_summary=custom_summary, profile=profile, self_assessed=[], jd_aware=False
            )
            coverage_before = compute_ats_coverage(content_to_plain_text(baseline_content), classified_jd)

        content = _select_content(
            track,
            master_facts,
            job=job,
            custom_summary=custom_summary,
            profile=profile,
            self_assessed=self_assessed,
            classified_jd=classified_jd,
            jd_aware=True,
        )
        summary_claims = verify_claims(
            content["summary"],
            master_facts,
            profile,
            llm=None,
            allow_user_verbatim_summary=(track == "ai_evaluation_content"),
        )
        if not summary_claims["passed"]:
            raise ValueError(f"Resume summary claim verification failed for track={track}: {summary_claims}")

        tpl_candidates = [
            self.settings.templates_dir / "resume.tex.j2",
            self.settings.templates_dir / "resume_overleaf.tex.j2",
            self.settings.project_root / "templates" / "resume.tex.j2",
        ]
        template_path = next((p for p in tpl_candidates if p.is_file()), tpl_candidates[0])
        if not template_path.is_file():
            raise FileNotFoundError(f"LaTeX Jinja2 template missing at {template_path}")
        pdflatex_exe = resolve_pdflatex(self.settings)

        if job is not None:
            paths = resolve_job_paths(self.settings, job.company, job.title, job_id=job.id)
            paths["job_dir"].mkdir(parents=True, exist_ok=True)
            (paths["job_dir"] / ".job_id").write_text(str(job.id), encoding="utf-8")
            version_name = f"{paths['file_stem']}_resume"
            pdf_path = paths["resume_pdf"]
            tex_path = paths["resume_tex"]
            claims_md_path = paths["resume_claims"]
            job_dir_str = str(paths["job_dir"])
        else:
            cand_slug = re.sub(r"[^A-Za-z0-9]+", "_", str(profile.get("fullName", "Candidate"))).strip("_") or "Candidate"
            version_name = f"{cand_slug}_Resume_{track}"
            out_dir = self.settings.resumes_dir / "tracks"
            out_dir.mkdir(parents=True, exist_ok=True)
            pdf_path = out_dir / f"{version_name}.pdf"
            tex_path = out_dir / f"{version_name}.tex"
            claims_md_path = out_dir / f"{version_name}_claims.md"
            job_dir_str = ""

        claims_md_path.write_text(
            format_claims_table_markdown(summary_claims, title=f"Resume Summary Claims ({version_name})"),
            encoding="utf-8",
        )

        # Compile with real pdfLaTeX & page-fill tuner (no silent ReportLab/docx fallback!)
        final_content, layout_metrics = _tune_and_compile_latex(content, template_path, pdf_path, tex_path, pdflatex_exe)

        # Run fact-check guard and parse check on text extracted from the final compiled PDF
        extracted_pdf_text = extract_pdf_text_pymupdf(pdf_path)
        check = fact_check_text(extracted_pdf_text, master_facts, profile, self_assessed=final_content.get("shown_self_assessed"))
        parse_check = check_pdf_parse(pdf_path)
        coverage_after = compute_ats_coverage(extracted_pdf_text, classified_jd) if classified_jd else None
        if not check["passed"] or layout_metrics["pages"] != 1:
            raise ValueError(
                f"Final compiled resume PDF failed verification for track={track}: "
                f"pages={layout_metrics['pages']}, fact_check={check}"
            )

        sa_qa_path = ""
        sa_qa_items = generate_self_assessed_questions(final_content.get("shown_self_assessed") or [])
        if job is not None and sa_qa_items:
            qa_lines = [f"# Self-Assessed Skill Interview Q&A ({job.company} — {job.title})", ""]
            for grp in sa_qa_items:
                qa_lines.append(f"## {grp['skill']} ({grp['level']} — Evidence: {grp['evidence']})")
                for idx, qa in enumerate(grp["questions"], start=1):
                    qa_lines.append(f"{idx}. **{qa['question']}**  \n   *Outline:* {qa['answer_outline']}")
                qa_lines.append("")
            paths["self_assessed_qa"].write_text("\n".join(qa_lines), encoding="utf-8")
            sa_qa_path = str(paths["self_assessed_qa"])

        with self.db.session() as sess:
            art = ResumeArtifact(
                job_id=job.id if job else None,
                version_name=version_name,
                track=track,
                pdf_path=str(pdf_path),
                tex_path=str(tex_path),
                docx_path="",
                fact_check_passed=check["passed"] and summary_claims["passed"] and layout_metrics["pages"] == 1 and parse_check["passed"],
                fact_check_notes={
                    **layout_metrics,
                    **check,
                    "parse_check": parse_check,
                    "claims_check": summary_claims,
                    "job_dir": job_dir_str,
                    **({"coverage_before": coverage_before, "coverage_after": coverage_after, "keyword_classification": classified_jd} if classified_jd else {}),
                    **({"self_assessed_qa": sa_qa_path} if sa_qa_path else {}),
                    **({"llm": llm_meta} if llm_meta else {}),
                },
            )
            sess.add(art)
            sess.flush()
            art_id = art.id

        return {
            "artifact_id": art_id,
            "version_name": version_name,
            "track": track,
            "job_dir": job_dir_str,
            "pdf_path": str(pdf_path),
            "tex_path": str(tex_path),
            "claims_path": str(claims_md_path),
            "pages": layout_metrics["pages"],
            "fill_ratio": layout_metrics["fill_ratio"],
            "bottom_gap_in": layout_metrics["bottom_gap_in"],
            "bottom_edge_gap_in": layout_metrics.get("bottom_edge_gap_in", 0.0),
            "bottom_margin_gap_in": layout_metrics.get("bottom_margin_gap_in", 0.0),
            "right_edge_gap_in": layout_metrics.get("right_edge_gap_in", 0.0),
            "layout": layout_metrics,
            "parse_check": parse_check,
            "ats_keyword_coverage": coverage_after.get("coverage_percent") if coverage_after else None,
            "coverage_before": coverage_before,
            "coverage_after": coverage_after,
            "weak_fit": coverage_after.get("weak_fit", False) if coverage_after else False,
            "keyword_classification": classified_jd,
            "self_assessed_qa_path": sa_qa_path,
            "self_assessed_qa_count": sum(len(g["questions"]) for g in sa_qa_items),
            "summary_used": final_content["summary"],
            "fact_check": check,
            "claims_check": summary_claims,
            "llm": llm_meta,
        }

    def run(self, job_id: int | None = None, track: str | None = None, build_all_tracks: bool = False, use_llm: bool = False) -> AgentResult:
        built: list[dict[str, Any]] = []
        if build_all_tracks or (job_id is None and track is None):
            for t in TRACKS:
                built.append(self.build_track_version(t, use_llm=use_llm))
            return AgentResult(
                agent=self.name,
                ok=True,
                summary=f"Built {len(built)} LaTeX 1-page ATS resume tracks.",
                data={"artifacts": built},
            )

        job: JobPosting | None = None
        if job_id is not None:
            with self.db.session() as sess:
                job = sess.get(JobPosting, job_id)
                if job is None:
                    return AgentResult(agent=self.name, ok=False, summary=f"Job {job_id} not found.", errors=[f"Job {job_id} not found"])
                chosen_track = track or (job.evaluation.recommended_track if job.evaluation else "swe")
        else:
            chosen_track = track or "swe"

        art = self.build_track_version(chosen_track, job=job, use_llm=use_llm)
        built.append(art)
        return AgentResult(
            agent=self.name,
            ok=True,
            summary=f"Tailored 1-page LaTeX resume {art['version_name']} (fill={art['fill_ratio']*100:.1f}%, gap={art['bottom_gap_in']}in).",
            data={"artifacts": built},
        )
