"""Agent 1: Job Discovery Agent (India-first, public feeds + CareerPilot adapter, robots.txt & rate-limit aware)."""

from __future__ import annotations

import html
import re
import threading
import time
import urllib.parse
import urllib.robotparser
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

import httpx
from sqlalchemy import select

from autointernship.adapters.careerpilot import CareerPilotAdapter
from autointernship.agents.base import AgentResult, BaseAgent
from autointernship.models import JobPosting, utcnow
from autointernship.utils.dedupe import is_near_duplicate, norm_text, normalize_url, posting_keys

USER_AGENT = "AutoInternshipAI/1.0 (+https://github.com/Abhilash2240/AutoInternshipAI; public ATS job discovery)"

COMP_PATTERNS = [
    (re.compile(r"(?:₹|(?<![a-z0-9])(?:rs\.?|inr))\s*([\d,]+(?:\.\d+)?)\s*(k)?\s*(?:(?:-|to|–)\s*(?:₹|(?<![a-z0-9])(?:rs\.?|inr))?\s*([\d,]+(?:\.\d+)?)\s*(k)?)?\s*(lpa|lakhs?|/month|/mo|per\s+month|monthly|p\.m\.|/year|per\s+annum|annually|annum|ctc)?", re.I), "INR"),
    (re.compile(r"(?:ctc\s*(?:of|:|-)?\s*)?([\d,]+(?:\.\d+)?)\s*(?:(?:-|to|–)\s*([\d,]+(?:\.\d+)?))?\s*(lpa|lakhs?\s+per\s+annum)\b", re.I), "INR_LPA"),
    (re.compile(r"\bstipend\s*(?:of|:|-|is)?\s*(?:₹|rs\.?|inr)?\s*([\d,]+(?:\.\d+)?)\s*(k)?\s*(?:(?:-|to|–)\s*([\d,]+(?:\.\d+)?)\s*(k)?)?\s*(/month|/mo|per\s+month|p\.m\.|monthly)?", re.I), "INR_STIPEND"),
    (re.compile(r"\$\s*([\d,]+(?:\.\d+)?)\s*(k)?\s*(?:(?:-|to|–)\s*\$?\s*([\d,]+(?:\.\d+)?)\s*(k)?)?\s*(/hr|/hour|/month|/mo|/year|per\s+hour|per\s+month|monthly|per\s+year|annually)?", re.I), "USD"),
    (re.compile(r"(?:\busd\b)\s*([\d,]+(?:\.\d+)?)\s*(k)?\s*(?:(?:-|to|–)\s*([\d,]+(?:\.\d+)?)\s*(k)?)?\s*(/hr|/hour|/month|/mo|/year|per\s+hour|per\s+month|monthly|per\s+year|annually)?", re.I), "USD"),
    (re.compile(r"(?:€|\beur\b)\s*([\d,]+(?:\.\d+)?)\s*(k)?\s*(?:(?:-|to|–)\s*(?:€|\beur\b)?\s*([\d,]+(?:\.\d+)?)\s*(k)?)?\s*(/month|/mo|/year|per\s+month|monthly|per\s+year|annually)?", re.I), "EUR"),
]
EXP_RE = re.compile(
    r"(?:\b(?:minimum|min\.?|at least)\s+)?\d+\s*(?:\+|(?:-|to|–)\s*\d+)?\s*(?:\+\s*)?(?:years?|yrs?)\s+(?:of\s+)?(?:relevant\s+|industry\s+|software\s+|professional\s+|work\s+)?experience\b"
    r"|\b\d+\s*(?:\+|(?:-|to|–)\s*\d+)\s*(?:years?|yrs?)\b",
    re.I,
)
BATCH_RE = re.compile(r"\b(?:batch\s+of\s+|class\s+of\s+|graduating\s+(?:in\s+)?|graduates?\s+of\s+)?(202[3-9])(?:\s*(?:/|or|,|-|&)\s*(202[3-9]))?\b|\bfreshers?\b|\bany\s+batch\b", re.I)
MONTHS = r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
INTERN_DATE_RE = re.compile(
    rf"(?:from\s+)?\b{MONTHS}\s*(?:\d{{1,2}},?\s*)?(?:202\d)?\s*(?:-|to|–|through)\s*{MONTHS}\s*(?:\d{{1,2}},?\s*)?202\d\b"
    rf"|\b(?:start(?:ing)?\s+(?:date|in|from)?\s*:?\s*{MONTHS}\s*202\d)"
    rf"|\b(?:winter|summer|spring|fall)\s+202\d\b",
    re.I,
)
DEADLINE_RE = re.compile(
    r"(?:application\s+deadline|apply\s+by|last\s+date(?:\s+to\s+apply)?|applications?\s+close(?:\s+on)?|closing\s+date)\s*[:\-]?\s*([A-Za-z0-9,\-\s/]{4,40})",
    re.I,
)


def clean_html(raw: str | None) -> str:
    if not raw:
        return ""
    s = html.unescape(raw)
    s = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", s)
    s = re.sub(r"(?i)<(?:br|/?p|/?div|/?li|/?h[1-6]|/?tr)\b[^>]*>", "\n", s)
    s = html.unescape(re.sub(r"<[^>]+>", " ", s))
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in s.splitlines()]
    return "\n".join(ln for ln in lines if ln)


def infer_job_type(title: str, description: str) -> str:
    tl = title.lower()
    if re.search(r"\b(contract|contractor|freelance|consultant|temporary)\b", tl):
        return "contract"
    t = f"{title} {description[:500]}".lower()
    if re.search(r"\b(intern|internship|co-?op|trainee)\b", t):
        return "internship"
    if re.search(r"\b(full[- ]?time|sde|software engineer|developer|engineer)\b", t):
        return "full_time"
    return "unknown"


def _parse_num_with_k(num_s: str, k_flag: str | None) -> float:
    val = float(num_s.replace(",", ""))
    return val * 1000.0 if k_flag and "k" in k_flag.lower() else val


def parse_compensation(text: str, job_type: str, filters: dict[str, Any]) -> tuple[str, str, str]:
    """Return (raw_snippet, inr_display, status: ok|low|unpaid|unknown)."""
    low = text.lower()
    if re.search(r"\bunpaid\b|\bno stipend\b|\bwithout stipend\b|\b0\s*(?:inr|₹|rs)\b", low):
        return ("Unpaid", "Unpaid (₹0)", "unpaid")

    comp_cfg = filters.get("compensation", {})
    rates = filters.get("currency", {}).get("exchange_rates", {"USD_TO_INR": 85.0, "EUR_TO_INR": 92.0})
    min_intern = float(comp_cfg.get("internship_min_monthly_inr", 25000))
    min_ft_lpa = float(comp_cfg.get("full_time_min_annual_lpa", 7.0))

    for pat, kind in COMP_PATTERNS:
        for m in pat.finditer(text):
            snippet = re.sub(r"\s+", " ", m.group(0)).strip()
            after = text[m.end():m.end() + 18].lower()
            if re.match(r"^\s*(?:m\b|b\b|mn\b|bn\b|million\b|billion\b)", after):
                continue  # funding / revenue figures, not salary
            if kind == "USD" and snippet.lower().endswith("k") and "401k" in text[max(0, m.start() - 4):m.end()].lower():
                continue

            try:
                if kind == "INR_LPA":
                    v1 = float(m.group(1).replace(",", ""))
                    v2 = float(m.group(2).replace(",", "")) if m.group(2) else None
                    unit = (m.group(3) or "lpa").lower()
                    k1 = k2 = None
                elif kind == "EUR":
                    v1 = _parse_num_with_k(m.group(1), m.group(2))
                    v2 = _parse_num_with_k(m.group(3), m.group(4)) if m.group(3) else None
                    unit = (m.group(5) or "").lower()
                else:
                    v1 = _parse_num_with_k(m.group(1), m.group(2))
                    v2 = _parse_num_with_k(m.group(3), m.group(4)) if m.group(3) else None
                    unit = (m.group(5) or "").lower()
            except ValueError:
                continue

            if v1 <= 0:
                continue
            cmp_val = max(v1, v2) if v2 is not None else v1

            if kind == "INR_LPA" or "lpa" in unit or "lakh" in unit:
                lpa1 = v1 if v1 < 200 else v1 / 100000.0
                lpa2 = (v2 if v2 < 200 else v2 / 100000.0) if v2 is not None else None
                cmp_lpa = max(lpa1, lpa2) if lpa2 is not None else lpa1
                status = "ok" if cmp_lpa >= min_ft_lpa else "low"
                disp = f"₹{lpa1:.1f}-{lpa2:.1f} LPA" if lpa2 is not None else f"₹{lpa1:.1f} LPA"
                return (snippet, disp, status)

            if kind in ("INR", "INR_STIPEND"):
                if "k" not in unit and "lpa" not in unit and "lakh" not in unit and v1 < 500:
                    continue  # ignore stray ₹1 / Rs. 20 mentions unrelated to compensation
                if kind == "INR_STIPEND" and v1 < 1000 and not m.group(2):
                    continue  # skip stray small numbers near word stipend
                ctx_low = text[max(0, m.start() - 25):m.end() + 25].lower()
                is_monthly = kind == "INR_STIPEND" or any(w in unit for w in ("per month", "/month", "monthly", "/mo", "p.m")) or "stipend" in ctx_low
                if is_monthly:
                    if v1 < 1000 and v2 is None:
                        continue
                    status = "ok" if cmp_val >= min_intern else "low"
                    disp = f"₹{v1:,.0f}-₹{v2:,.0f}/month" if v2 is not None else f"₹{v1:,.0f}/month"
                    return (snippet, disp, status)
                if any(w in unit for w in ("/year", "per annum", "annually", "annum", "ctc")) or v1 >= 100000:
                    lpa1 = v1 / 100000.0 if v1 >= 1000 else v1
                    lpa2 = (v2 / 100000.0 if v2 >= 1000 else v2) if v2 is not None else None
                    cmp_lpa = max(lpa1, lpa2) if lpa2 is not None else lpa1
                    status = "ok" if cmp_lpa >= min_ft_lpa else "low"
                    disp = f"₹{lpa1:.1f}-{lpa2:.1f} LPA" if lpa2 is not None else f"₹{lpa1:.1f} LPA"
                    return (snippet, disp, status)
                return (snippet, f"{snippet} (pay period unknown)", "unknown")

            rate = float(rates.get("USD_TO_INR", 85.0)) if kind == "USD" else float(rates.get("EUR_TO_INR", 92.0))
            inr1 = v1 * rate
            inr2 = v2 * rate if v2 is not None else None
            cmp_inr = max(inr1, inr2) if inr2 is not None else inr1
            ctx_low = text[max(0, m.start() - 25):m.end() + 25].lower()
            if "/hr" in unit or "hour" in unit:
                m1 = inr1 * 160
                cmpm = cmp_inr * 160
                status = "ok" if (job_type != "internship" or cmpm >= min_intern) else "low"
                return (snippet, f"{snippet} (~₹{m1:,.0f}/month)", status)
            if any(w in unit for w in ("per month", "/month", "monthly", "/mo")) or "stipend" in ctx_low:
                status = "ok" if cmp_inr >= min_intern else "low"
                return (snippet, f"{snippet} (~₹{inr1:,.0f}/month)", status)
            if any(w in unit for w in ("/year", "per year", "annually")):
                lpa1 = inr1 / 100000.0
                cmpl = cmp_inr / 100000.0
                status = "ok" if cmpl >= min_ft_lpa else "low"
                return (snippet, f"{snippet} (~₹{lpa1:.1f} LPA)", status)
            # USD/EUR without an explicit pay period: never guess monthly or annual
            return (snippet, f"{snippet} (pay period unknown)", "unknown")

    return ("", "unknown", "unknown")


def extract_internship_dates(text: str) -> str:
    hits = [re.sub(r"\s+", " ", m.group(0)).strip() for m in INTERN_DATE_RE.finditer(text)]
    return "; ".join(dict.fromkeys(hits))[:190]


def extract_work_mode(location: str, description: str) -> str:
    loc_low = (location or "").lower()
    desc_low = (description or "").lower()
    if re.search(r"\b(?:no remote|in[- ]office|in[- ]person|onsite|on[- ]site)\b", f"{loc_low} {desc_low}"):
        if "hybrid" in f"{loc_low} {desc_low}":
            return "hybrid"
        return "onsite"
    if "hybrid" in loc_low or "hybrid" in desc_low[:600]:
        return "hybrid"
    if "remote" in loc_low or re.search(r"\b(?:fully remote|100% remote|work from home|wfh)\b", desc_low[:1200]):
        return "remote"
    if location.strip():
        return "onsite"
    return "unknown"


def extract_deadline(text: str) -> str:
    m = DEADLINE_RE.search(text)
    if not m:
        return ""
    raw = re.split(r"[\n.;]", m.group(1))[0].strip()
    return raw[:60]


def detect_suspicious(text: str, markers: list[str]) -> list[str]:
    low = text.lower()
    return [m for m in markers if m.lower() in low]


def extract_experience(text: str) -> str:
    m = EXP_RE.search(text)
    return m.group(0) if m else ""


def extract_batch(text: str) -> str:
    hits = [m.group(0) for m in BATCH_RE.finditer(text)]
    return ", ".join(dict.fromkeys(hits))[:180]


class JobDiscoveryAgent(BaseAgent):
    name = "discovery"

    def __init__(self, *args: Any, http_client: httpx.Client | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._http = http_client
        self._robots_cache: dict[str, urllib.robotparser.RobotFileParser | None] = {}
        self._last_req: dict[str, float] = {}
        self._lock = threading.Lock()

    def _get_client(self) -> httpx.Client:
        if self._http is not None:
            return self._http
        return httpx.Client(timeout=15.0, headers={"User-Agent": USER_AGENT}, follow_redirects=True)

    def _rate_limit(self, host: str, delay: float) -> None:
        with self._lock:
            now = time.monotonic()
            prev = self._last_req.get(host, 0.0)
            wait_for = max(0.0, delay - (now - prev))
            self._last_req[host] = now + wait_for
        if wait_for > 0:
            time.sleep(wait_for)

    def _allowed_by_robots(self, client: httpx.Client, url: str) -> bool:
        if any(h in url for h in ("greenhouse.io", "lever.co", "ashbyhq.com", "remotive.com", "smartrecruiters.com", "workable.com")):
            return True  # Official public job board JSON APIs
        parsed = urllib.parse.urlparse(url)
        base = f"{parsed.scheme}://{parsed.netloc}"
        with self._lock:
            cached = base in self._robots_cache
        if not cached:
            rp = urllib.robotparser.RobotFileParser()
            try:
                r = client.get(f"{base}/robots.txt", timeout=5.0)
                if r.status_code == 200:
                    rp.parse(r.text.splitlines())
                    val: urllib.robotparser.RobotFileParser | None = rp
                else:
                    val = None
            except Exception:
                val = None
            with self._lock:
                self._robots_cache[base] = val
        with self._lock:
            rp = self._robots_cache[base]
        return True if rp is None else rp.can_fetch(USER_AGENT, url)

    def _fetch_greenhouse(self, client: httpx.Client, company: dict[str, Any], delay: float) -> list[dict[str, Any]]:
        token = company["token"]
        url = f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs?content=true"
        self._rate_limit("boards-api.greenhouse.io", delay)
        r = client.get(url)
        if r.status_code != 200:
            return []
        jobs = r.json().get("jobs", [])
        out: list[dict[str, Any]] = []
        for j in jobs:
            loc = (j.get("location") or {}).get("name") or ""
            desc = clean_html(j.get("content"))
            out.append(
                {
                    "external_id": f"gh:{token}:{j.get('id')}",
                    "title": j.get("title") or "",
                    "company": company["name"],
                    "location": loc,
                    "description": desc,
                    "apply_url": j.get("absolute_url") or "",
                    "source": f"greenhouse:{token}",
                    "company_tier": company.get("tier", "unknown"),
                    "ai_focus": bool(company.get("ai_focus", False)),
                    "posted_at": str(j.get("updated_at") or "")[:10],
                    "is_active": True,
                }
            )
        return out

    def _fetch_lever(self, client: httpx.Client, company: dict[str, Any], delay: float) -> list[dict[str, Any]]:
        token = company["token"]
        url = f"https://api.lever.co/v0/postings/{token}?mode=json"
        self._rate_limit("api.lever.co", delay)
        r = client.get(url)
        if r.status_code != 200:
            return []
        items = r.json()
        if not isinstance(items, list):
            return []
        out: list[dict[str, Any]] = []
        for j in items:
            cats = j.get("categories") or {}
            loc = cats.get("location") or " / ".join(cats.get("allLocations") or [])
            workplace = j.get("workplaceType") or ""
            if workplace and workplace.lower() not in loc.lower():
                loc = f"{loc} ({workplace})".strip()
            parts = [clean_html(j.get("description")), clean_html(j.get("additional"))]
            for lst in j.get("lists") or []:
                parts.append(f"{lst.get('text', '')}\n{clean_html(lst.get('content'))}")
            sal = j.get("salaryRange") or {}
            comp_raw = ""
            if sal.get("min") is not None:
                comp_raw = f"{sal.get('currency', 'USD')} {sal['min']}"
                if sal.get("max"):
                    comp_raw += f"-{sal['max']}"
                if sal.get("interval"):
                    comp_raw += f" {sal['interval']}"
            out.append(
                {
                    "external_id": f"lever:{token}:{j.get('id')}",
                    "title": j.get("text") or "",
                    "company": company["name"],
                    "location": loc,
                    "description": "\n\n".join(p for p in parts if p),
                    "compensation_raw": comp_raw,
                    "apply_url": j.get("hostedUrl") or j.get("applyUrl") or "",
                    "source": f"lever:{token}",
                    "company_tier": company.get("tier", "unknown"),
                    "ai_focus": bool(company.get("ai_focus", False)),
                    "is_active": True,
                }
            )
        return out

    def _fetch_ashby(self, client: httpx.Client, company: dict[str, Any], delay: float) -> list[dict[str, Any]]:
        token = company["token"]
        url = f"https://api.ashbyhq.com/posting-api/job-board/{token}?includeCompensation=true"
        self._rate_limit("api.ashbyhq.com", delay)
        r = client.get(url)
        if r.status_code != 200:
            return []
        jobs = r.json().get("jobs", [])
        out: list[dict[str, Any]] = []
        for j in jobs:
            locs = [j.get("location")] + [s.get("location") for s in j.get("secondaryLocations") or []]
            loc = "; ".join(dict.fromkeys(x for x in locs if x))
            if j.get("workplaceType"):
                loc = f"{loc} ({j['workplaceType']})".strip()
            comp = j.get("compensation") or {}
            comp_raw = comp.get("compensationTierSummary") or comp.get("scrapeableCompensationSalarySummary") or ""
            out.append(
                {
                    "external_id": f"ashby:{token}:{j.get('id')}",
                    "title": j.get("title") or "",
                    "company": company["name"],
                    "location": loc,
                    "description": clean_html(j.get("descriptionHtml")) or j.get("descriptionPlain") or "",
                    "compensation_raw": comp_raw,
                    "apply_url": j.get("jobUrl") or j.get("applyUrl") or "",
                    "source": f"ashby:{token}",
                    "company_tier": company.get("tier", "unknown"),
                    "ai_focus": bool(company.get("ai_focus", False)),
                    "posted_at": str(j.get("publishedAt") or "")[:10],
                    "is_active": bool(j.get("isListed", True)),
                }
            )
        return out

    def _fetch_remotive(self, client: httpx.Client, feed: dict[str, Any], delay: float) -> list[dict[str, Any]]:
        url = feed["url"]
        if not self._allowed_by_robots(client, url):
            return []
        self._rate_limit("remotive.com", delay)
        r = client.get(url)
        if r.status_code != 200:
            return []
        out: list[dict[str, Any]] = []
        for j in r.json().get("jobs", []):
            loc = j.get("candidate_required_location") or "Worldwide"
            out.append(
                {
                    "external_id": f"remotive:{j.get('id')}",
                    "title": j.get("title") or "",
                    "company": j.get("company_name") or "",
                    "location": f"Remote ({loc})",
                    "description": clean_html(j.get("description")),
                    "compensation_raw": j.get("salary") or "",
                    "apply_url": j.get("url") or "",
                    "source": "remotive",
                    "company_tier": "startup",
                    "ai_focus": any(k in (j.get("title", "") + j.get("description", "")).lower() for k in ("ai", "ml", "llm", "genai", "python")),
                    "posted_at": str(j.get("publication_date") or "")[:10],
                    "is_active": True,
                }
            )
        return out

    def _fetch_smartrecruiters(self, client: httpx.Client, company: dict[str, Any], delay: float) -> list[dict[str, Any]]:
        token = company["token"]
        url = f"https://api.smartrecruiters.com/v1/companies/{token}/postings?limit=100"
        self._rate_limit("api.smartrecruiters.com", delay)
        r = client.get(url)
        if r.status_code != 200:
            raise RuntimeError(f"HTTP {r.status_code}")
        items = r.json().get("content", [])
        out: list[dict[str, Any]] = []
        for j in items:
            loc_obj = j.get("location") or {}
            loc_parts = [loc_obj.get("city"), loc_obj.get("region"), loc_obj.get("country")]
            loc = ", ".join(p for p in loc_parts if p)
            if loc_obj.get("remote"):
                loc = f"{loc} (Remote)".strip()
            pid = j.get("id") or ""
            dept = (j.get("department") or {}).get("label") or ""
            exp = (j.get("experienceLevel") or {}).get("label") or ""
            desc = f"Department: {dept}\nExperience level: {exp}".strip()
            out.append(
                {
                    "external_id": f"sr:{token}:{pid}",
                    "title": j.get("name") or "",
                    "company": company["name"],
                    "location": loc,
                    "description": desc,
                    "apply_url": f"https://jobs.smartrecruiters.com/{token}/{pid}" if pid else (j.get("ref") or ""),
                    "source": f"smartrecruiters:{token}",
                    "company_tier": company.get("tier", "unknown"),
                    "ai_focus": bool(company.get("ai_focus", False)),
                    "posted_at": str(j.get("releasedDate") or "")[:10],
                    "is_active": True,
                }
            )
        return out

    def _fetch_workable(self, client: httpx.Client, company: dict[str, Any], delay: float) -> list[dict[str, Any]]:
        token = company["token"]
        url = f"https://apply.workable.com/api/v3/accounts/{token}/jobs"
        self._rate_limit("apply.workable.com", delay)
        r = client.post(url, json={"query": "", "location": [], "department": [], "worktype": [], "remote": []})
        if r.status_code != 200:
            raise RuntimeError(f"HTTP {r.status_code}")
        items = r.json().get("results", [])
        out: list[dict[str, Any]] = []
        for j in items:
            loc_obj = j.get("location") or {}
            loc_parts = [loc_obj.get("city"), loc_obj.get("region"), loc_obj.get("country")]
            loc = ", ".join(p for p in loc_parts if p)
            workplace = j.get("workplace") or ("remote" if j.get("remote") else "")
            if workplace and workplace.lower() not in loc.lower():
                loc = f"{loc} ({workplace})".strip()
            sc = j.get("shortcode") or ""
            dept = ", ".join(j.get("department") or [])
            desc = "\n".join(p for p in [dept, j.get("type") or "", workplace] if p)
            out.append(
                {
                    "external_id": f"workable:{token}:{sc}",
                    "title": j.get("title") or "",
                    "company": company["name"],
                    "location": loc,
                    "description": desc,
                    "apply_url": j.get("url") or (f"https://apply.workable.com/{token}/j/{sc}/" if sc else ""),
                    "source": f"workable:{token}",
                    "company_tier": company.get("tier", "unknown"),
                    "ai_focus": bool(company.get("ai_focus", False)),
                    "posted_at": str(j.get("published") or "")[:10],
                    "is_active": True,
                }
            )
        return out

    def verify_posting_active(self, url: str, timeout: float = 8.0) -> bool:
        """Check that a posting URL is still live (non-404/410 and non-closed)."""
        if not url or "linkedin.com" in url.lower():
            return False
        try:
            with self._get_client() as client:
                if not self._allowed_by_robots(client, url):
                    return True  # Cannot probe due to robots.txt; keep as unverified-active
                r = client.head(url, timeout=timeout)
                if r.status_code in (404, 410):
                    return False
                if r.status_code == 405:
                    r = client.get(url, timeout=timeout)
                    return r.status_code not in (404, 410)
                return True
        except Exception:
            return True

    def run(
        self,
        max_companies: int | None = None,
        include_remote_apis: bool = True,
        include_careerpilot: bool = True,
        verify_urls: bool = False,
    ) -> AgentResult:
        sources = self.sources()
        filters = self.filters()
        delay = float(sources.get("rate_limit_seconds", 0.5))
        suspicious_markers = filters.get("suspicious_markers", [])

        companies = list(sources.get("companies", []))
        if max_companies is not None:
            companies = companies[:max_companies]

        raw_jobs: list[dict[str, Any]] = []
        errors: list[str] = []
        source_health: list[dict[str, Any]] = []

        def _fetch_one(c: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]], str]:
            plat = c.get("platform", "").lower()
            try:
                if plat == "greenhouse":
                    jobs = self._fetch_greenhouse(client, c, delay)
                elif plat == "lever":
                    jobs = self._fetch_lever(client, c, delay)
                elif plat == "ashby":
                    jobs = self._fetch_ashby(client, c, delay)
                elif plat == "smartrecruiters":
                    jobs = self._fetch_smartrecruiters(client, c, delay)
                elif plat == "workable":
                    jobs = self._fetch_workable(client, c, delay)
                else:
                    return (c, [], f"unsupported platform: {plat}")
                return (c, jobs, "")
            except Exception as exc:
                return (c, [], str(exc)[:180])

        own_client = self._http is None
        client = self._get_client()
        try:
            workers = 6 if (self._http is None and len(companies) > 10) else 1
            if workers > 1:
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    futures = [pool.submit(_fetch_one, c) for c in companies]
                    for fut in as_completed(futures):
                        c, jobs, err = fut.result()
                        plat = c.get("platform", "").lower()
                        src_name = f"{c.get('name')} ({plat}:{c.get('token')})"
                        if err:
                            errors.append(f"{plat}:{c.get('token')}: {err}")
                            source_health.append({"source": src_name, "platform": plat, "fetched": 0, "status": "error", "error": err})
                        else:
                            raw_jobs.extend(jobs)
                            source_health.append({"source": src_name, "platform": plat, "fetched": len(jobs), "status": "ok" if jobs else "empty", "error": ""})
            else:
                for c in companies:
                    c, jobs, err = _fetch_one(c)
                    plat = c.get("platform", "").lower()
                    src_name = f"{c.get('name')} ({plat}:{c.get('token')})"
                    if err:
                        errors.append(f"{plat}:{c.get('token')}: {err}")
                        source_health.append({"source": src_name, "platform": plat, "fetched": 0, "status": "error", "error": err})
                    else:
                        raw_jobs.extend(jobs)
                        source_health.append({"source": src_name, "platform": plat, "fetched": len(jobs), "status": "ok" if jobs else "empty", "error": ""})

            if include_remote_apis:
                for feed in sources.get("remote_apis", []):
                    if not feed.get("enabled", True):
                        continue
                    fname = feed.get("name") or feed.get("type", "remote")
                    try:
                        if feed.get("type") == "remotive":
                            fjobs = self._fetch_remotive(client, feed, delay)
                            raw_jobs.extend(fjobs)
                            source_health.append({"source": fname, "platform": "remotive", "fetched": len(fjobs), "status": "ok" if fjobs else "empty", "error": ""})
                    except Exception as exc:
                        err_s = str(exc)[:180]
                        errors.append(f"{fname}: {err_s}")
                        source_health.append({"source": fname, "platform": "remotive", "fetched": 0, "status": "error", "error": err_s})
        finally:
            if own_client:
                client.close()

        if include_careerpilot:
            adapter = CareerPilotAdapter(self.settings)
            if adapter.is_available():
                cp_jobs = adapter.fetch_jobs()
                raw_jobs.extend(cp_jobs)
                source_health.append({"source": "CareerPilot AI (local DB)", "platform": "careerpilot", "fetched": len(cp_jobs), "status": "ok" if cp_jobs else "empty", "error": ""})

        inserted = 0
        deduped = 0
        flagged_suspicious = 0
        new_job_ids: list[int] = []

        with self.db.session() as sess:
            existing = sess.execute(select(JobPosting.company, JobPosting.title, JobPosting.apply_url, JobPosting.normalized_url)).all()
            existing_urls = {e.normalized_url for e in existing}
            existing_keys: set[str] = set()
            existing_by_company: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
            for ec, et, eu, _ in existing:
                existing_keys |= posting_keys(eu, ec, et)
                existing_by_company[norm_text(ec)].append((ec, et, eu))

            for item in raw_jobs:
                apply_url = (item.get("apply_url") or "").strip()
                title = (item.get("title") or "").strip()
                company = (item.get("company") or "").strip()
                if not apply_url or not title or not company:
                    continue
                if "linkedin.com" in apply_url.lower():
                    continue
                nurl = normalize_url(apply_url)
                if nurl in existing_urls:
                    deduped += 1
                    continue
                pkeys = posting_keys(apply_url, company, title)
                if pkeys & existing_keys:
                    deduped += 1
                    continue
                co_key = norm_text(company)
                title_bucket = existing_by_company.get(co_key, [])
                # Fast exact title check before SequenceMatcher; cap fuzzy window to recent 40 titles per company
                if any(is_near_duplicate(company, title, apply_url, ec, et, eu) for ec, et, eu in title_bucket[-40:]):
                    deduped += 1
                    continue

                desc = item.get("description") or ""
                full_text = f"{title}\n{item.get('location', '')}\n{desc}"
                job_type = infer_job_type(title, desc)
                comp_src = f"{item.get('compensation_raw', '')}\n{title}\n{desc}".strip()
                comp_raw, comp_display, comp_status = parse_compensation(comp_src, job_type, filters)
                suspicious = detect_suspicious(full_text, suspicious_markers)
                if suspicious:
                    flagged_suspicious += 1
                is_active = bool(item.get("is_active", True))
                if verify_urls and is_active:
                    is_active = self.verify_posting_active(apply_url)

                posting = JobPosting(
                    external_id=item.get("external_id", ""),
                    title=title[:300],
                    company=company[:200],
                    location=(item.get("location") or "")[:300],
                    job_type=job_type,
                    description=desc,
                    experience_required=extract_experience(desc),
                    batch_eligibility=extract_batch(full_text),
                    compensation_raw=comp_raw[:200],
                    compensation_inr_display=comp_display[:200],
                    compensation_status=comp_status,
                    apply_url=apply_url[:1000],
                    normalized_url=nurl[:1000],
                    source=(item.get("source") or "unknown")[:100],
                    company_tier=item.get("company_tier", "unknown"),
                    ai_focus=bool(item.get("ai_focus", False)),
                    is_active=is_active,
                    suspicious_flags=suspicious,
                    deadline=(item.get("deadline") or extract_deadline(desc))[:64],
                    internship_dates=extract_internship_dates(full_text),
                    work_mode=extract_work_mode(item.get("location") or "", desc),
                    posted_at=item.get("posted_at", ""),
                    verified_at=utcnow() if verify_urls else None,
                )
                sess.add(posting)
                sess.flush()
                new_job_ids.append(posting.id)
                existing_urls.add(nurl)
                existing_keys |= pkeys
                existing_by_company[co_key].append((company, title, apply_url))
                inserted += 1

        manual_sources = sources.get("manual_sources", [])
        return AgentResult(
            agent=self.name,
            ok=True,
            summary=f"Discovered {len(raw_jobs)} raw postings; saved {inserted} new, skipped {deduped} duplicates, flagged {flagged_suspicious} suspicious.",
            data={
                "raw_count": len(raw_jobs),
                "inserted": inserted,
                "deduped": deduped,
                "flagged_suspicious": flagged_suspicious,
                "new_job_ids": new_job_ids,
                "manual_sources": manual_sources,
                "source_health": sorted(source_health, key=lambda x: (-x["fetched"], x["source"])),
            },
            errors=errors,
        )
