"""JD-aware keyword extraction, synonym resolution, honest tailoring classification, and ATS coverage metric."""

from __future__ import annotations

import re
from typing import Any

# Canonical skill -> accepted variants (aliases)
SYNONYM_GROUPS: list[tuple[str, list[str]]] = [
    ("Python", ["python"]),
    ("Java", ["java"]),
    ("SQL", ["sql"]),
    ("JavaScript", ["javascript", "js"]),
    ("TypeScript", ["typescript", "ts"]),
    ("FastAPI", ["fastapi"]),
    ("REST APIs", ["rest api", "rest apis", "restful", "restful api", "restful apis", "rest"]),
    ("SQLAlchemy", ["sqlalchemy", "orm"]),
    ("PostgreSQL", ["postgresql", "postgres"]),
    ("SQLite", ["sqlite"]),
    ("React", ["react", "react.js", "reactjs"]),
    ("React Native", ["react native"]),
    ("Node.js", ["node.js", "nodejs", "node"]),
    ("Docker", ["docker", "docker compose", "containers", "containerization"]),
    ("Git", ["git", "github", "version control"]),
    ("Pytest", ["pytest", "automated testing", "unit testing"]),
    ("Linux", ["linux", "bash", "shell"]),
    ("Machine Learning", ["machine learning", "ml", "applied ml", "ai/ml"]),
    ("Generative AI", ["generative ai", "genai"]),
    ("LLMs", ["llms", "llm", "large language model", "large language models", "llm integration", "llm api integration"]),
    ("AI Agents", ["ai agent", "ai agents", "agentic", "agentic ai", "agentic workflows"]),
    ("RAG", ["rag", "retrieval augmented generation", "semantic retrieval"]),
    ("Vector Databases", ["vector database", "vector databases", "vector db", "vector dbs", "vector store", "embeddings"]),
    ("LangGraph", ["langgraph"]),
    ("Prompt Engineering", ["prompt engineering"]),
    ("Playwright", ["playwright", "browser automation"]),
    ("Pydantic", ["pydantic"]),
    ("MLflow", ["mlflow"]),
    ("Prometheus", ["prometheus"]),
    ("Grafana", ["grafana"]),
    ("NetworkX", ["networkx"]),
    ("Sentence-BERT", ["sentence-bert"]),
    ("Supabase", ["supabase"]),
    ("Gradio", ["gradio"]),
    ("AWS", ["aws", "amazon web services"]),
    ("Azure", ["azure", "microsoft azure"]),
    ("DSA", ["dsa", "data structures", "algorithms"]),
    ("OOP", ["oop", "object-oriented", "object oriented"]),
    ("ETL", ["etl", "data pipeline", "data pipelines"]),
    # Common external tech tracked cleanly as MISSING unless in fact store / self-assessed
    ("Kubernetes", ["kubernetes", "k8s"]),
    ("Redis", ["redis"]),
    ("MongoDB", ["mongodb"]),
    ("MySQL", ["mysql"]),
    ("GraphQL", ["graphql"]),
    ("Kafka", ["kafka"]),
    ("Spark", ["spark", "pyspark"]),
    ("Next.js", ["next.js", "nextjs"]),
    ("Django", ["django"]),
    ("Flask", ["flask"]),
    ("Go", ["golang"]),
    ("C++", ["c++"]),
    ("HTML", ["html", "html5"]),
    ("CSS", ["css", "css3", "tailwind"]),
    ("Angular", ["angular"]),
    ("Vue", ["vue", "vue.js", "vuejs"]),
    ("PyTorch", ["pytorch"]),
    ("TensorFlow", ["tensorflow"]),
    ("Terraform", ["terraform"]),
    ("CI/CD", ["ci/cd", "github actions", "jenkins"]),
    ("Spring Boot", ["spring boot"]),
]

_REQ_RE = re.compile(r"\b(required|must have|qualifications|what you['’]ll bring|responsibilities|minimum|skills|requirements)\b", re.I)
_NICE_RE = re.compile(r"\b(nice to have|preferred|bonus|plus|optional|good to have|about us|about the company)\b", re.I)


def _find_variant(variants: list[str], text_low: str) -> str | None:
    for v in variants:
        if re.search(r"(?<![a-z0-9+#])" + re.escape(v) + r"(?![a-z0-9+#])", text_low):
            return v
    return None


def _verified_fact_blob(master_facts: dict[str, Any], profile: dict[str, Any]) -> str:
    parts = [
        str(master_facts.get("skills", {})),
        str(master_facts.get("profile_additional_skills", [])),
        str(profile.get("skills", [])),
        str(master_facts.get("certifications", [])),
    ]
    for p in master_facts.get("projects", []):
        parts.extend(p.get("stack", []))
        parts.extend(p.get("overleaf_stack", []))
        parts.extend(p.get("bullets", []))
    return " ".join(parts).lower()


def verified_synonym_aliases(master_facts: dict[str, Any], profile: dict[str, Any]) -> set[str]:
    """Return all lowercase spellings/aliases that correspond to skills genuinely present in facts."""
    blob = _verified_fact_blob(master_facts, profile)
    aliases: set[str] = set()
    for canon, vars_list in SYNONYM_GROUPS:
        if _find_variant([canon.lower()] + vars_list, blob):
            aliases.add(canon.lower())
            aliases.update(vars_list)
    return aliases


def extract_jd_keywords(title: str, description: str) -> list[dict[str, Any]]:
    """Extract weighted JD keywords (title=3.0, required=1.5, general=1.0, nice=0.5) preserving JD spelling."""
    title_low = (title or "").lower()
    sec_lines: list[tuple[float, str]] = []
    cur_w = 1.0
    for line in (description or "").splitlines():
        ln = line.strip()
        if not ln:
            continue
        low = ln.lower()
        if _NICE_RE.search(low[:80]):
            cur_w = 0.5
        elif _REQ_RE.search(low[:80]):
            cur_w = 1.5
        sec_lines.append((cur_w, ln))

    found: list[dict[str, Any]] = []
    for canon, variants in SYNONYM_GROUPS:
        # Check title first, then highest-weight description section
        best_w = 0.0
        best_spell = canon
        section = ""

        tv = _find_variant(variants, title_low)
        if tv:
            best_w = 3.0
            m_case = re.search(re.escape(tv), title or "", re.I)
            best_spell = m_case.group(0) if m_case else canon
            section = "title"

        for w, orig_ln in sec_lines:
            dv = _find_variant(variants, orig_ln.lower())
            if dv and w > best_w:
                best_w = w
                m_case = re.search(re.escape(dv), orig_ln, re.I)
                best_spell = m_case.group(0) if m_case else canon
                section = "required" if w >= 1.5 else ("nice_to_have" if w <= 0.5 else "description")

        if best_w > 0.0:
            found.append({"canonical": canon, "jd_spelling": best_spell, "weight": best_w, "section": section})

    found.sort(key=lambda x: (-x["weight"], x["canonical"]))
    return found


def classify_jd_keywords(
    title: str,
    description: str,
    master_facts: dict[str, Any],
    profile: dict[str, Any],
    self_assessed: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Classify every JD keyword as SUPPORTED, SYNONYM, SELF_ASSESSED, or MISSING."""
    jd_kws = extract_jd_keywords(title, description)
    fact_blob = _verified_fact_blob(master_facts, profile)
    sa_entries = self_assessed or []
    sa_map: dict[str, dict[str, str]] = {}
    for e in sa_entries:
        sa_map[e["skill"].strip().lower()] = e

    variant_lookup = {canon: vars_list for canon, vars_list in SYNONYM_GROUPS}
    items: list[dict[str, Any]] = []
    supported: list[str] = []
    synonym: list[str] = []
    self_cov: list[str] = []
    missing: list[str] = []
    spelling_overrides: dict[str, str] = {}
    surfaced_skills: list[str] = []

    for kw in jd_kws:
        canon = kw["canonical"]
        jd_sp = kw["jd_spelling"]
        vars_list = variant_lookup.get(canon, [canon.lower()])
        exact_in_facts = bool(re.search(r"(?<![a-z0-9+#])" + re.escape(jd_sp.lower()) + r"(?![a-z0-9+#])", fact_blob))
        canon_in_facts = bool(_find_variant([canon.lower()] + vars_list, fact_blob))

        if exact_in_facts:
            status = "SUPPORTED"
            supported.append(jd_sp)
            surfaced_skills.append(canon)
        elif canon_in_facts:
            status = "SYNONYM"
            synonym.append(f"{jd_sp} (-> {canon})")
            spelling_overrides[canon] = jd_sp
            surfaced_skills.append(jd_sp)
        elif jd_sp.lower() in sa_map or canon.lower() in sa_map or any(v in sa_map for v in vars_list):
            status = "SELF_ASSESSED"
            self_cov.append(jd_sp)
        else:
            status = "MISSING"
            missing.append(jd_sp)

        items.append({**kw, "status": status})

    return {
        "keywords": items,
        "supported": supported,
        "synonym": synonym,
        "self_assessed": self_cov,
        "missing": missing,
        "surfaced_skills": surfaced_skills,
        "spelling_overrides": spelling_overrides,
    }


def compute_ats_coverage(pdf_text: str, classified: dict[str, Any]) -> dict[str, Any]:
    """Compute weighted ATS keyword coverage strictly from text appearing in compiled PDF/resume text."""
    text_low = (pdf_text or "").lower()
    variant_lookup = {canon: vars_list for canon, vars_list in SYNONYM_GROUPS}
    total_w = 0.0
    matched_w = 0.0
    strong_matched: list[str] = []
    sa_matched: list[str] = []
    missing: list[str] = []

    for item in classified.get("keywords", []):
        w = float(item.get("weight", 1.0))
        total_w += w
        canon = item["canonical"]
        jd_sp = item["jd_spelling"]
        status = item["status"]
        vars_list = variant_lookup.get(canon, [canon.lower()])
        present = bool(_find_variant([jd_sp.lower(), canon.lower()] + vars_list, text_low))
        if status in ("SUPPORTED", "SYNONYM") and present:
            matched_w += w
            strong_matched.append(jd_sp)
        elif status == "SELF_ASSESSED" and present:
            matched_w += w
            sa_matched.append(jd_sp)
        else:
            missing.append(jd_sp)

    pct = round((100.0 * matched_w / total_w), 1) if total_w > 0 else 100.0
    return {
        "coverage_percent": pct,
        "weak_fit": pct < 60.0,
        "matched_strong": strong_matched,
        "matched_self_assessed": sa_matched,
        "missing": missing,
    }
