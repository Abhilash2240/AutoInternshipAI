"""URL normalization, posting key extraction, and near-duplicate detection."""

from __future__ import annotations

import difflib
import re
import urllib.parse

TRACKING_PARAMS = {
    "gh_src", "source", "src", "ref", "referrer", "lever-source", "lever-origin",
    "embed", "in_iframe", "mode", "lang", "locale", "mobile", "needsredirect",
}
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
REQ_NUM_RE = re.compile(r"\b(?:req|jr|r)[-_]?\d{3,}\b", re.I)


def norm_text(text: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip()


def normalize_url(url: str | None) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    parsed = urllib.parse.urlparse(raw)
    host = parsed.netloc.lower().removeprefix("www.")
    path = re.sub(r"/(application|apply)$", "", parsed.path.rstrip("/"))
    q = urllib.parse.parse_qsl(parsed.query, keep_blank_values=False)
    kept = sorted((k, v) for k, v in q if not k.lower().startswith("utm_") and k.lower() not in TRACKING_PARAMS)
    query = urllib.parse.urlencode(kept)
    return f"{host}{path}" + (f"?{query}" if query else "")


def posting_keys(url: str | None, company: str = "", title: str = "") -> set[str]:
    keys: set[str] = set()
    nurl = normalize_url(url)
    if nurl:
        keys.add(f"url:{nurl}")
        gh = re.search(r"greenhouse\.io/.*/jobs/(\d+)", nurl) or re.search(r"gh_jid=(\d+)", nurl)
        if gh:
            keys.add(f"greenhouse:{gh.group(1)}")
        if "lever.co" in nurl or "ashbyhq.com" in nurl:
            u = UUID_RE.search(nurl)
            if u:
                keys.add(f"uuid:{u.group(0)}")
    nc = norm_text(company)
    nt = norm_title(title)
    if nc and nt:
        keys.add(f"role:{nc}|{nt}")
    return keys


def norm_title(title: str | None) -> str:
    t = norm_text(title)
    t = REQ_NUM_RE.sub(" ", t)
    words = [w for w in t.split() if w not in {"intern", "internship", "interns"} or True]
    # Canonicalize intern/internship to intern for near-duplicate matching
    canon = [{"internship": "intern", "internships": "intern", "interns": "intern"}.get(w, w) for w in words]
    return " ".join(canon)


def is_near_duplicate(company_a: str, title_a: str, url_a: str, company_b: str, title_b: str, url_b: str) -> bool:
    if posting_keys(url_a, company_a, title_a) & posting_keys(url_b, company_b, title_b):
        return True
    ca, cb = norm_text(company_a), norm_text(company_b)
    if not ca or not cb:
        return False
    if ca != cb and not (ca.startswith(cb + " ") or cb.startswith(ca + " ")):
        return False
    ta, tb = norm_title(title_a), norm_title(title_b)
    if not ta or not tb:
        return False
    return difflib.SequenceMatcher(None, ta, tb).ratio() >= 0.88
