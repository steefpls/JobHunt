"""Expanded job sources for JobHunt (Singapore/APAC, Startup/Remote/Tech, Direct ATS, & Custom Unbrowse URLs).

Every site adapter implements the standard JobHunt contract:
  search(ctx, keyword, location, page_no) -> list[Listing]
  fetch(ctx, listing)                     -> Posting

Sites with Cloudflare/SPA protection (NodeFlair, FastJobs, eFinancialCareers,
Glassdoor, Wellfound, YC Work at a Startup, Careers@Gov, foundit) run
Unbrowse-first via ``ctx.unbrowse_do(...)`` (learning the site's own first-party
API route once, then replaying in milliseconds without a browser) and fall back
cleanly to ``ctx.get_html(...)`` when a page needs browser rendering.

Sites with open structured JSON/RSS feeds (Remotive, RemoteOK, Himalayas,
Jobicy, Arbeitnow, We Work Remotely, HN Who is Hiring, Greenhouse, Lever, Ashby)
try any learned Unbrowse route first, then fetch the feed directly so they work
even when the local Unbrowse node isn't running.
"""
from __future__ import annotations

import html as htmlmod
import json
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote, quote_plus, urljoin, urlparse

from bs4 import BeautifulSoup

from . import settings as settings_mod
from . import unbrowse_client
from .extract import (
    Listing,
    Posting,
    clean_whitespace,
    generic_posting,
    html_to_text,
    monthly,
    posted_date,
    salary_top_monthly,
)

# ── shared helpers ────────────────────────────────────────────────────

_SALARY_PERIOD_MAP = {
    "year": "yearly", "yearly": "yearly", "annual": "yearly", "annually": "yearly", "yr": "yearly",
    "month": "monthly", "monthly": "monthly", "mth": "monthly",
    "hour": "hourly", "hourly": "hourly", "hr": "hourly",
    "day": "daily", "daily": "daily", "week": "weekly", "weekly": "weekly",
}


def _kw_tokens(keyword: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9+#.]+", (keyword or "").lower()) if len(w) >= 2]


def _matches_query(keyword: str, location: str, *fields: str, remote_ok: bool = True) -> bool:
    hay = " ".join(str(f or "") for f in fields).lower()
    toks = _kw_tokens(keyword)
    if toks and not all(t in hay for t in toks):
        # Allow partial hit for multi-word titles when at least 60% of tokens match
        hits = sum(1 for t in toks if t in hay)
        if len(toks) < 2 or hits / len(toks) < 0.6:
            return False
    loc = (location or "").strip().lower()
    if loc and not remote_ok:
        loc_toks = [w for w in re.findall(r"[a-z0-9]+", loc) if len(w) >= 2]
        if loc_toks and not any(t in hay for t in loc_toks) and "remote" not in hay and "anywhere" not in hay and "worldwide" not in hay:
            return False
    return True


def _format_salary(lo: Any, hi: Any, currency: str = "USD", period: str = "yearly") -> tuple[str, float]:
    try:
        lo_f = float(lo or 0)
        hi_f = float(hi or lo_f or 0)
    except (TypeError, ValueError):
        return "", 0.0
    if lo_f <= 0 and hi_f <= 0:
        return "", 0.0
    top = max(lo_f, hi_f)
    cur = (currency or "USD").upper().strip()
    per = _SALARY_PERIOD_MAP.get((period or "yearly").lower().strip(), period or "yearly")
    label = f"{cur} {int(lo_f):,}-{int(top):,} {per}" if lo_f and top != lo_f else f"{cur} {int(top):,} {per}"
    # Only compare SGD salaries directly against the user's SGD monthly floor; foreign currency stays display-only
    # unless converted by salary_top_monthly.
    top_monthly = monthly(top, per) if cur == "SGD" else 0.0
    return label.strip(), top_monthly


def _iso_from_epoch(val: Any) -> str:
    try:
        ts = float(val)
        if ts > 1e12:
            ts /= 1000.0
        if ts > 1e8:
            return datetime.fromtimestamp(ts, tz=timezone.utc).date().isoformat()
    except (TypeError, ValueError, OSError):
        pass
    return posted_date(str(val or ""))


def _paginate(items: list[Listing], page_no: int, per_page: int = 20) -> list[Listing]:
    start = max(0, int(page_no)) * per_page
    return items[start:start + per_page]


def _pick_str(rec: dict, *keys: str) -> str:
    for k in keys:
        v = rec.get(k)
        if isinstance(v, str) and v.strip():
            return clean_whitespace(v)
        if isinstance(v, dict):
            for sub in ("name", "title", "label", "text", "formatted", "formattedName", "city"):
                sv = v.get(sub)
                if isinstance(sv, str) and sv.strip():
                    return clean_whitespace(sv)
    return ""


def _listing_from_record(source: str, base_url: str, rec: dict) -> Listing | None:
    """Turn an arbitrary Unbrowse-learned JSON job record into a clean ``Listing``."""
    title = _pick_str(rec, "title", "jobTitle", "position", "role", "name", "displayTitle", "text")
    if not title:
        return None
    raw_url = ""
    for k in ("url", "jobUrl", "absolute_url", "hostedUrl", "applyUrl", "apply_url", "link", "href", "canonicalUrl", "slug"):
        v = rec.get(k)
        if isinstance(v, str) and v.strip():
            raw_url = v.strip()
            break
    if not raw_url:
        jid = rec.get("id") or rec.get("jobId") or rec.get("uuid") or rec.get("job_id")
        if jid:
            raw_url = f"{base_url.rstrip('/')}/{quote(str(jid))}"
    if not raw_url:
        return None
    url = urljoin(base_url, raw_url)
    if urlparse(url).scheme not in ("http", "https"):
        return None
    company = _pick_str(rec, "company", "company_name", "companyName", "employer", "employerName", "organization", "advertiser", "agency")
    location = _pick_str(rec, "location", "formattedLocation", "jobGeo", "city", "country", "workplace", "region", "address")
    sal_raw = rec.get("salary") or rec.get("salaryText") or rec.get("compensation") or ""
    if isinstance(sal_raw, dict):
        salary, sal_max = _format_salary(
            sal_raw.get("min") or sal_raw.get("minimum") or sal_raw.get("minAmount"),
            sal_raw.get("max") or sal_raw.get("maximum") or sal_raw.get("maxAmount"),
            str(sal_raw.get("currency") or sal_raw.get("CurrencyCode") or "SGD"),
            str(sal_raw.get("period") or sal_raw.get("type") or "monthly"),
        )
    else:
        salary = clean_whitespace(str(sal_raw or ""))
        sal_max = salary_top_monthly(salary)
    desc = rec.get("description") or rec.get("descriptionHtml") or rec.get("content") or rec.get("descriptionPlain") or rec.get("body") or ""
    posted = posted_date(str(rec.get("posted") or rec.get("postedAt") or rec.get("publishedAt") or rec.get("createdAt") or rec.get("publication_date") or rec.get("date") or ""))
    extra: dict[str, Any] = {}
    if isinstance(desc, str) and len(desc.strip()) >= 80:
        extra["inline_description"] = desc
    apply_url = ""
    for k in ("applyUrl", "apply_url", "applicationLink"):
        av = rec.get(k)
        if isinstance(av, str) and av.startswith(("http://", "https://")):
            apply_url = av
            break
    if apply_url:
        extra["apply_url"] = apply_url
    return Listing(
        source=source, url=url, title=title, company=company, location=location,
        salary=salary, salary_max_monthly=sal_max, posted=posted, extra=extra,
    )


def _posting_from_unbrowse_data(source: str, listing: Listing, data: Any) -> Posting | None:
    if isinstance(data, list) and data and isinstance(data[0], dict):
        data = data[0]
    if not isinstance(data, dict):
        return None
    for k in ("job", "posting", "data", "result", "item"):
        if isinstance(data.get(k), dict) and any(
            fk in data[k] for fk in ("description", "descriptionHtml", "descriptionPlain", "content", "title", "body")
        ):
            data = data[k]
            break
    raw_desc = (
        data.get("descriptionHtml") or data.get("description") or data.get("content")
        or data.get("descriptionPlain") or data.get("jobDescription") or data.get("body") or ""
    )
    text = html_to_text(raw_desc) if ("<" in str(raw_desc) and ">" in str(raw_desc)) else clean_whitespace(str(raw_desc))
    if len(text) < 80:
        return None
    title = _pick_str(data, "title", "jobTitle", "position", "name") or listing.title
    company = _pick_str(data, "company", "company_name", "companyName", "employer") or listing.company
    location = _pick_str(data, "location", "formattedLocation", "jobGeo", "city") or listing.location
    apply_url = (
        data.get("applyUrl") or data.get("apply_url") or data.get("applicationLink")
        or listing.extra.get("apply_url") or listing.url
    )
    if not isinstance(apply_url, str) or not apply_url.startswith(("http://", "https://")):
        apply_url = listing.url
    return Posting(
        source=source, url=listing.url, title=title, company=company, location=location,
        text=text, apply_url=apply_url, salary=listing.salary,
        salary_max_monthly=listing.salary_max_monthly, posted=listing.posted,
    )


def _posting_from_inline(source: str, listing: Listing) -> Posting | None:
    raw = listing.extra.get("inline_description") or ""
    if not raw:
        return None
    text = html_to_text(raw) if ("<" in raw and ">" in raw) else clean_whitespace(raw)
    if len(text) < 40:
        return None
    extras = listing.extra.get("meta_lines") or []
    if extras:
        text = text + "\n\n" + "\n".join(str(x) for x in extras if x)
    return Posting(
        source=source,
        url=listing.url,
        title=listing.title,
        company=listing.company,
        location=listing.location,
        text=text,
        apply_url=listing.extra.get("apply_url") or listing.url,
        salary=listing.salary,
        salary_max_monthly=listing.salary_max_monthly,
        posted=listing.posted,
    )


# ── base class for Unbrowse-powered job boards ────────────────────────

class UnbrowseBoardSite:
    """Base adapter for boards fetched via Unbrowse route learning with HTML/JobPosting fallback."""

    key: str = ""
    label: str = ""
    base_url: str = ""
    goal_search: str = "search job listings"
    goal_fetch: str = "read job posting details"
    link_pattern: str = r"/job"
    body_selectors: list[str] = ["[itemprop=description]", ".job-description", "#job-description", "article", "main"]
    default_location: str = "Singapore"
    newest_first: bool = True
    direct_html_ok: bool = False  # True when plain HTML embeds structured job JSON without a browser walk

    def search_url(self, keyword: str, location: str, page_no: int) -> str:
        raise NotImplementedError

    def parse_search_html(self, html: str, base_url: str) -> list[Listing]:
        soup = BeautifulSoup(html or "", "html.parser")
        out: list[Listing] = []
        seen: set[str] = set()
        # 1. Check JSON-LD ItemList / JobPosting blocks first
        for sc in soup.find_all("script", attrs={"type": "application/ld+json"}):
            try:
                blob = json.loads(sc.string or "")
            except (ValueError, TypeError):
                continue
            nodes = blob if isinstance(blob, list) else [blob]
            for node in nodes:
                if not isinstance(node, dict):
                    continue
                if node.get("@type") == "ItemList":
                    for el in node.get("itemListElement") or []:
                        item = el.get("item") if isinstance(el, dict) and isinstance(el.get("item"), dict) else el
                        if isinstance(item, dict):
                            lst = _listing_from_record(self.key, base_url, item)
                            if lst and lst.url not in seen:
                                seen.add(lst.url)
                                out.append(lst)
                elif node.get("@type") == "JobPosting":
                    url = urljoin(base_url, str(node.get("url") or ""))
                    title = clean_whitespace(str(node.get("title") or ""))
                    org = node.get("hiringOrganization")
                    co = clean_whitespace(org.get("name", "")) if isinstance(org, dict) else ""
                    if title and url.startswith(("http://", "https://")) and url not in seen:
                        seen.add(url)
                        out.append(Listing(source=self.key, url=url, title=title, company=co,
                                           location=self.default_location,
                                           posted=posted_date(str(node.get("datePosted") or ""))))
        if out:
            return out
        # 2. Check Next.js __NEXT_DATA__ embedded state
        nd = soup.find("script", id="__NEXT_DATA__")
        if nd and nd.string:
            try:
                blob = json.loads(nd.string)
                for rec in unbrowse_client.extract_records((blob.get("props") or {}).get("pageProps") or {}):
                    lst = _listing_from_record(self.key, base_url, rec)
                    if lst and lst.url not in seen:
                        seen.add(lst.url)
                        out.append(lst)
            except (ValueError, TypeError):
                pass
        if out:
            return out
        # 3. Anchor scan fallback matching site's job link pattern
        rx = re.compile(self.link_pattern, re.I)
        for a in soup.find_all("a", href=True):
            href = a["href"]
            if not rx.search(href):
                continue
            title = clean_whitespace(a.get_text(" "))
            if len(title) < 4 or len(title) > 140:
                continue
            url = urljoin(base_url, href.split("#")[0])
            if url in seen or urlparse(url).scheme not in ("http", "https"):
                continue
            seen.add(url)
            card = a.find_parent(["article", "li", "div"])
            card_text = clean_whitespace(card.get_text(" | ")) if card else ""
            out.append(Listing(source=self.key, url=url, title=title,
                               location=self.default_location,
                               salary=self._extract_salary_hint(card_text),
                               salary_max_monthly=salary_top_monthly(self._extract_salary_hint(card_text))))
            if len(out) >= 30:
                break
        return out

    @staticmethod
    def _extract_salary_hint(text: str) -> str:
        m = re.search(r"(?:S\$|SGD|USD|\$)\s*\d[\d,]*(?:\s*[-–to]+\s*(?:S\$|SGD|USD|\$)?\s*\d[\d,]*)?(?:\s*(?:/|per)?\s*(?:mo|month|yr|year|k))?", text or "", re.I)
        return m.group(0).strip() if m else ""

    def search(self, ctx, keyword: str, location: str, page_no: int) -> list[Listing]:
        url = self.search_url(keyword, location or self.default_location, page_no)
        # 1. Try Unbrowse first-party API route (replay-only when direct HTML already carries JSON;
        #    full auto-learn for JS/Cloudflare-gated boards).
        ub = ctx.unbrowse_do(
            self.goal_search, url=url,
            inputs={"keyword": keyword, "location": location or self.default_location, "page": page_no + 1},
            browser="never" if self.direct_html_ok else None,
        )
        if ub.get("ok") and ub.get("data") is not None:
            parsed = [lst for rec in unbrowse_client.extract_records(ub["data"])
                      if (lst := _listing_from_record(self.key, self.base_url, rec))]
            if parsed:
                return parsed
            if ub.get("route_id"):
                ctx.unbrowse_judge_wrong(ub["route_id"], url, f"{self.label}: route returned no job listings")
        # 2. Fall back to HTML (browser or plain text when browser is absent)
        if ctx.browser is not None:
            html = ctx.get_html(url)
        else:
            html = ctx.get_text(url)
        return self.parse_search_html(html, url)

    def fetch(self, ctx, listing: Listing) -> Posting:
        inline = _posting_from_inline(self.key, listing)
        if inline and len(inline.text) >= 120:
            return inline
        ub = ctx.unbrowse_do(self.goal_fetch, url=listing.url)
        if ub.get("ok") and ub.get("data") is not None:
            p = _posting_from_unbrowse_data(self.key, listing, ub["data"])
            if p:
                return p
        html = ctx.get_html(listing.url) if ctx.browser is not None else ctx.get_text(listing.url)
        p = generic_posting(html, self.key, listing.url, body_selectors=self.body_selectors)
        p.title = p.title or listing.title
        p.company = p.company or listing.company
        p.location = p.location or listing.location or self.default_location
        p.posted = p.posted or listing.posted
        p.apply_url = p.apply_url or listing.extra.get("apply_url") or listing.url
        if not p.salary and listing.salary:
            p.salary, p.salary_max_monthly = listing.salary, listing.salary_max_monthly
        return p


# ── Singapore & APAC job boards ───────────────────────────────────────

class GlintsSite(UnbrowseBoardSite):
    key = "glints"
    label = "Glints"
    base_url = "https://glints.com"
    direct_html_ok = True  # embeds initialJobs inside __NEXT_DATA__
    goal_search = "search Glints Singapore jobs"
    goal_fetch = "read Glints job posting details"
    link_pattern = r"/sg/opportunities/jobs/[a-z0-9-]+/[0-9a-f-]+"
    body_selectors = ["[class*='JobDescription']", "[data-testid='job-description']", "main"]

    def search_url(self, keyword: str, location: str, page_no: int) -> str:
        return (f"{self.base_url}/sg/opportunities/jobs/explore?"
                f"keyword={quote_plus(keyword)}&country=SG&locationName={quote_plus(location or 'Singapore')}"
                f"&sortBy=LATEST&page={page_no + 1}")

    def parse_search_html(self, html: str, base_url: str) -> list[Listing]:
        m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html or "", re.S)
        if m:
            try:
                nd = json.loads(m.group(1))
                ij = ((nd.get("props") or {}).get("pageProps") or {}).get("initialJobs") or {}
                jobs = ij.get("jobsInPage") if isinstance(ij, dict) else []
                out = []
                for r in jobs or []:
                    if not isinstance(r, dict) or not r.get("id") or not r.get("title"):
                        continue
                    slug = re.sub(r"[^a-z0-9]+", "-", str(r["title"]).lower()).strip("-") or "job"
                    url = f"{self.base_url}/sg/opportunities/jobs/{slug}/{r['id']}"
                    co = (r.get("company") or {}).get("name", "") if isinstance(r.get("company"), dict) else ""
                    city = (r.get("city") or {}).get("name", "") if isinstance(r.get("city"), dict) else ""
                    country = (r.get("country") or {}).get("name", "") if isinstance(r.get("country"), dict) else "Singapore"
                    loc = ", ".join(x for x in (city, country) if x) or "Singapore"
                    sals = r.get("salaries") or []
                    salary, sal_max = "", 0.0
                    if sals and isinstance(sals[0], dict):
                        s0 = sals[0]
                        salary, sal_max = _format_salary(
                            s0.get("minAmount"), s0.get("maxAmount"),
                            str(s0.get("CurrencyCode") or s0.get("currencyCode") or "SGD"),
                            str(s0.get("salaryType") or "monthly"),
                        )
                    skills = [((sk.get("skill") or {}).get("name") or "") for sk in (r.get("skills") or []) if isinstance(sk, dict)]
                    extra = {
                        "job_id": str(r["id"]),
                        "meta_lines": [
                            x for x in (
                                f"Work arrangement: {r['workArrangementOption']}" if r.get("workArrangementOption") else "",
                                f"Employment type: {r['type']}" if r.get("type") else "",
                                f"Skills listed: {', '.join(s for s in skills if s)}" if any(skills) else "",
                            ) if x
                        ],
                    }
                    out.append(Listing(
                        source=self.key, url=url, title=clean_whitespace(r["title"]),
                        company=clean_whitespace(co), location=loc, salary=salary,
                        salary_max_monthly=sal_max,
                        posted=posted_date(str(r.get("createdAt") or r.get("updatedAt") or "")),
                        extra=extra,
                    ))
                if out:
                    return out
            except (ValueError, TypeError, KeyError):
                pass
        return super().parse_search_html(html, base_url)


class NodeFlairSite(UnbrowseBoardSite):
    key = "nodeflair"
    label = "NodeFlair"
    base_url = "https://www.nodeflair.com"
    goal_search = "search NodeFlair Singapore tech jobs with salaries"
    goal_fetch = "read NodeFlair job posting details"
    link_pattern = r"/jobs/\d+"
    body_selectors = ["[class*='job-description']", ".description", "article", "main"]

    def search_url(self, keyword: str, location: str, page_no: int) -> str:
        return f"{self.base_url}/jobs?query={quote_plus(keyword)}&page={page_no + 1}&sort_by=recent"


class FastJobsSite(UnbrowseBoardSite):
    key = "fastjobs"
    label = "FastJobs"
    base_url = "https://www.fastjobs.sg"
    goal_search = "search FastJobs Singapore job listings"
    goal_fetch = "read FastJobs job posting details"
    link_pattern = r"/singapore-job-ad/\d+"
    body_selectors = [".job-description", "#job-description", "article", "main"]

    def search_url(self, keyword: str, location: str, page_no: int) -> str:
        return f"{self.base_url}/singapore-jobs/en/all-categories-jobs/?q={quote_plus(keyword)}&page={page_no + 1}"


class FounditSite(UnbrowseBoardSite):
    key = "foundit"
    label = "foundit"
    base_url = "https://www.foundit.sg"
    goal_search = "search foundit Singapore jobs"
    goal_fetch = "read foundit job posting details"
    link_pattern = r"/job/[^/?#]+"
    body_selectors = [".job-description", "#jobDescription", "[class*='jobDescription']", "main"]

    def search_url(self, keyword: str, location: str, page_no: int) -> str:
        loc = location or "Singapore"
        return f"{self.base_url}/srp/results?query={quote_plus(keyword)}&locations={quote_plus(loc)}&start={page_no * 15}&sort=2"


class EFinancialCareersSite(UnbrowseBoardSite):
    key = "efinancialcareers"
    label = "eFinancialCareers"
    base_url = "https://www.efinancialcareers.sg"
    goal_search = "search eFinancialCareers jobs"
    goal_fetch = "read eFinancialCareers job posting details"
    link_pattern = r"/jobs-[^/?#]+-id[0-9a-zA-Z]+"
    body_selectors = [".job-description", "[data-testid='job-description']", "article", "main"]

    def search_url(self, keyword: str, location: str, page_no: int) -> str:
        loc = location or "Singapore"
        return f"{self.base_url}/search/?q={quote_plus(keyword)}&location={quote_plus(loc)}&page={page_no + 1}"


class GlassdoorSite(UnbrowseBoardSite):
    key = "glassdoor"
    label = "Glassdoor"
    base_url = "https://www.glassdoor.sg"
    goal_search = "search Glassdoor job listings"
    goal_fetch = "read Glassdoor job posting details"
    link_pattern = r"/(job-listing|partner/jobListing)"
    body_selectors = ["[class*='JobDetails_jobDescription']", ".jobDescriptionContent", "main"]

    def search_url(self, keyword: str, location: str, page_no: int) -> str:
        return f"{self.base_url}/Job/jobs.htm?sc.keyword={quote_plus(keyword)}&p={page_no + 1}"


class CareersGovSite(UnbrowseBoardSite):
    key = "careersgov"
    label = "Careers@Gov"
    base_url = "https://www.careers.gov.sg"
    goal_search = "search Singapore Careers@Gov public service jobs"
    goal_fetch = "read Careers@Gov job posting details"
    link_pattern = r"/jobs?/[^/?#]+"
    body_selectors = [".job-description", "#job-description", "article", "main"]

    def search_url(self, keyword: str, location: str, page_no: int) -> str:
        return f"{self.base_url}/jobs?keyword={quote_plus(keyword)}&page={page_no + 1}"


class WellfoundSite(UnbrowseBoardSite):
    key = "wellfound"
    label = "Wellfound"
    base_url = "https://wellfound.com"
    goal_search = "search Wellfound startup jobs"
    goal_fetch = "read Wellfound startup job posting details"
    link_pattern = r"/jobs/\d+"
    body_selectors = ["[class*='description']", "article", "main"]
    default_location = "Remote"

    def search_url(self, keyword: str, location: str, page_no: int) -> str:
        slug = re.sub(r"[^a-z0-9]+", "-", (keyword or "software-engineer").lower()).strip("-") or "software-engineer"
        return f"{self.base_url}/role/r/{quote(slug)}?page={page_no + 1}"


class YCJobsSite(UnbrowseBoardSite):
    key = "yc_jobs"
    label = "YC Work at a Startup"
    base_url = "https://www.workatastartup.com"
    goal_search = "search Y Combinator Work at a Startup jobs"
    goal_fetch = "read Work at a Startup job posting details"
    link_pattern = r"/jobs/\d+"
    body_selectors = [".job-description", "[class*='description']", "prose", "main"]
    default_location = "Remote"

    def search_url(self, keyword: str, location: str, page_no: int) -> str:
        return f"{self.base_url}/jobs?query={quote_plus(keyword)}&page={page_no + 1}"


# ── Open structured startup / tech / remote feeds ─────────────────────

class RemotiveSite:
    key = "remotive"
    label = "Remotive"
    newest_first = True
    API = "https://remotive.com/api/remote-jobs"

    def search(self, ctx, keyword: str, location: str, page_no: int) -> list[Listing]:
        url = f"{self.API}?search={quote_plus(keyword or '')}"
        data = ctx.get_json(url, goal="search Remotive remote jobs", page_url=f"https://remotive.com/remote-jobs?search={quote_plus(keyword or '')}")
        rows = []
        for r in (data.get("jobs") if isinstance(data, dict) else []) or []:
            if not isinstance(r, dict) or not r.get("url"):
                continue
            title = clean_whitespace(str(r.get("title") or ""))
            co = clean_whitespace(str(r.get("company_name") or ""))
            loc = clean_whitespace(str(r.get("candidate_required_location") or "Remote"))
            sal = clean_whitespace(str(r.get("salary") or ""))
            tags = [str(t) for t in (r.get("tags") or []) if t]
            meta = [
                f"Job type: {r['job_type']}" if r.get("job_type") else "",
                f"Category: {r['category']}" if r.get("category") else "",
                f"Tags: {', '.join(tags[:12])}" if tags else "",
                f"Salary: {sal}" if sal else "",
            ]
            rows.append(Listing(
                source=self.key, url=str(r["url"]), title=title, company=co, location=loc,
                salary=sal, salary_max_monthly=salary_top_monthly(sal),
                posted=posted_date(str(r.get("publication_date") or "")),
                extra={"inline_description": str(r.get("description") or ""), "meta_lines": [m for m in meta if m], "id": r.get("id")},
            ))
        return _paginate(rows, page_no, 20)

    def fetch(self, ctx, listing: Listing) -> Posting:
        p = _posting_from_inline(self.key, listing)
        if p:
            return p
        html = ctx.get_html(listing.url) if ctx.browser is not None else ctx.get_text(listing.url)
        return generic_posting(html, self.key, listing.url)


class RemoteOKSite:
    key = "remoteok"
    label = "RemoteOK"
    newest_first = True
    API = "https://remoteok.com/api"

    def search(self, ctx, keyword: str, location: str, page_no: int) -> list[Listing]:
        data = ctx.get_json(self.API, goal="list RemoteOK remote jobs", page_url="https://remoteok.com/")
        items = data if isinstance(data, list) else unbrowse_client.extract_records(data)
        rows = []
        for r in items:
            if not isinstance(r, dict) or not (r.get("position") and (r.get("url") or r.get("slug"))):
                continue  # skip row 0 legal metadata dict
            title = clean_whitespace(str(r.get("position") or ""))
            co = clean_whitespace(str(r.get("company") or ""))
            loc = clean_whitespace(str(r.get("location") or "Remote"))
            tags = [str(t) for t in (r.get("tags") or []) if t]
            desc = str(r.get("description") or "")
            if not _matches_query(keyword, location, title, co, " ".join(tags), loc, remote_ok=True):
                continue
            url = str(r.get("url") or f"https://remoteok.com/remote-jobs/{r['slug']}")
            if not url.startswith("http"):
                url = urljoin("https://remoteok.com/", url)
            apply_url = str(r.get("apply_url") or url)
            salary, sal_max = _format_salary(r.get("salary_min"), r.get("salary_max"), "USD", "yearly")
            meta = [
                f"Tags: {', '.join(tags[:12])}" if tags else "",
                f"Salary: {salary}" if salary else "",
            ]
            rows.append(Listing(
                source=self.key, url=url, title=title, company=co, location=loc or "Remote",
                salary=salary, salary_max_monthly=sal_max,
                posted=_iso_from_epoch(r.get("epoch") or r.get("date")),
                extra={"inline_description": desc, "apply_url": apply_url, "meta_lines": [m for m in meta if m], "id": r.get("id")},
            ))
        return _paginate(rows, page_no, 20)

    def fetch(self, ctx, listing: Listing) -> Posting:
        p = _posting_from_inline(self.key, listing)
        if p:
            return p
        html = ctx.get_html(listing.url) if ctx.browser is not None else ctx.get_text(listing.url)
        return generic_posting(html, self.key, listing.url)


class HimalayasSite:
    key = "himalayas"
    label = "Himalayas"
    newest_first = True
    API = "https://himalayas.app/jobs/api"

    def search(self, ctx, keyword: str, location: str, page_no: int) -> list[Listing]:
        offset = page_no * 20
        url = f"{self.API}?limit=20&offset={offset}"
        data = ctx.get_json(url, goal="list Himalayas remote jobs", page_url="https://himalayas.app/jobs")
        rows = []
        for r in (data.get("jobs") if isinstance(data, dict) else []) or []:
            if not isinstance(r, dict) or not r.get("title"):
                continue
            title = clean_whitespace(str(r.get("title") or ""))
            co = clean_whitespace(str(r.get("companyName") or ""))
            cats = [str(c) for c in (r.get("categories") or []) if c]
            locs = [str(x) for x in (r.get("locationRestrictions") or []) if x]
            loc = ", ".join(locs[:4]) if locs else "Remote (Worldwide)"
            if keyword and not _matches_query(keyword, location, title, co, " ".join(cats), str(r.get("excerpt") or ""), remote_ok=True):
                continue
            guid = str(r.get("guid") or r.get("applicationLink") or "")
            if not guid.startswith("http"):
                continue
            salary, sal_max = _format_salary(
                r.get("minSalary"), r.get("maxSalary"),
                str(r.get("currency") or "USD"), str(r.get("salaryPeriod") or "yearly"),
            )
            meta = [
                f"Employment type: {r['employmentType']}" if r.get("employmentType") else "",
                f"Seniority: {', '.join(r['seniority'])}" if isinstance(r.get("seniority"), list) and r["seniority"] else "",
                f"Categories: {', '.join(cats[:8])}" if cats else "",
                f"Salary: {salary}" if salary else "",
            ]
            rows.append(Listing(
                source=self.key, url=guid, title=title, company=co, location=loc,
                salary=salary, salary_max_monthly=sal_max,
                posted=_iso_from_epoch(r.get("pubDate")),
                extra={
                    "inline_description": str(r.get("description") or r.get("excerpt") or ""),
                    "apply_url": str(r.get("applicationLink") or guid),
                    "meta_lines": [m for m in meta if m],
                },
            ))
        return rows

    def fetch(self, ctx, listing: Listing) -> Posting:
        p = _posting_from_inline(self.key, listing)
        if p:
            return p
        html = ctx.get_html(listing.url) if ctx.browser is not None else ctx.get_text(listing.url)
        return generic_posting(html, self.key, listing.url)


class JobicySite:
    key = "jobicy"
    label = "Jobicy"
    newest_first = True
    page_limit = 1
    API = "https://jobicy.com/api/v2/remote-jobs"

    def search(self, ctx, keyword: str, location: str, page_no: int) -> list[Listing]:
        if page_no > 0:
            return []
        tag = re.sub(r"[^a-z0-9+-]+", "-", (keyword or "").lower()).strip("-")
        url = f"{self.API}?count=50" + (f"&tag={quote(tag)}" if tag else "")
        data = ctx.get_json(url, goal="search Jobicy remote jobs", page_url="https://jobicy.com/jobs")
        rows = []
        for r in (data.get("jobs") if isinstance(data, dict) else []) or []:
            if not isinstance(r, dict) or not r.get("url"):
                continue
            title = htmlmod.unescape(clean_whitespace(str(r.get("jobTitle") or "")))
            co = htmlmod.unescape(clean_whitespace(str(r.get("companyName") or "")))
            loc = clean_whitespace(str(r.get("jobGeo") or "Remote"))
            salary, sal_max = _format_salary(
                r.get("salaryMin"), r.get("salaryMax"),
                str(r.get("salaryCurrency") or "USD"), str(r.get("salaryPeriod") or "yearly"),
            )
            jtype = ", ".join(r["jobType"]) if isinstance(r.get("jobType"), list) else str(r.get("jobType") or "")
            meta = [
                f"Job type: {jtype}" if jtype else "",
                f"Level: {r['jobLevel']}" if r.get("jobLevel") else "",
                f"Salary: {salary}" if salary else "",
            ]
            rows.append(Listing(
                source=self.key, url=str(r["url"]), title=title, company=co, location=loc,
                salary=salary, salary_max_monthly=sal_max,
                posted=posted_date(str(r.get("pubDate") or "")),
                extra={"inline_description": str(r.get("jobDescription") or r.get("jobExcerpt") or ""),
                       "meta_lines": [m for m in meta if m], "id": r.get("id")},
            ))
        return rows

    def fetch(self, ctx, listing: Listing) -> Posting:
        p = _posting_from_inline(self.key, listing)
        if p:
            return p
        html = ctx.get_html(listing.url) if ctx.browser is not None else ctx.get_text(listing.url)
        return generic_posting(html, self.key, listing.url)


class WeWorkRemotelySite:
    key = "weworkremotely"
    label = "We Work Remotely"
    newest_first = True
    RSS = "https://weworkremotely.com/remote-jobs.rss"

    def search(self, ctx, keyword: str, location: str, page_no: int) -> list[Listing]:
        xml_text = ctx.get_text(self.RSS)
        try:
            root = ET.fromstring(xml_text)
        except ET.ParseError:
            return []
        rows = []
        for item in root.findall(".//item"):
            raw_title = clean_whitespace(item.findtext("title") or "")
            link = (item.findtext("link") or item.findtext("guid") or "").strip()
            if not raw_title or not link.startswith("http"):
                continue
            if ":" in raw_title:
                co, title = (part.strip() for part in raw_title.split(":", 1))
            else:
                co, title = "", raw_title
            region = clean_whitespace(item.findtext("region") or item.findtext("country") or "Remote")
            skills = clean_whitespace(item.findtext("skills") or "")
            cat = clean_whitespace(item.findtext("category") or "")
            jtype = clean_whitespace(item.findtext("type") or "")
            desc = item.findtext("description") or ""
            if not _matches_query(keyword, location, title, co, skills, cat, region, remote_ok=True):
                continue
            meta = [
                f"Category: {cat}" if cat else "",
                f"Type: {jtype}" if jtype else "",
                f"Skills: {skills}" if skills else "",
            ]
            rows.append(Listing(
                source=self.key, url=link, title=title, company=co, location=region or "Remote",
                posted=posted_date(item.findtext("pubDate") or ""),
                extra={"inline_description": desc, "meta_lines": [m for m in meta if m]},
            ))
        return _paginate(rows, page_no, 20)

    def fetch(self, ctx, listing: Listing) -> Posting:
        p = _posting_from_inline(self.key, listing)
        if p:
            return p
        html = ctx.get_html(listing.url) if ctx.browser is not None else ctx.get_text(listing.url)
        return generic_posting(html, self.key, listing.url)


class ArbeitnowSite:
    key = "arbeitnow"
    label = "Arbeitnow"
    newest_first = True
    API = "https://www.arbeitnow.com/api/job-board-api"

    def search(self, ctx, keyword: str, location: str, page_no: int) -> list[Listing]:
        url = f"{self.API}?page={page_no + 1}"
        data = ctx.get_json(url, goal="list Arbeitnow tech jobs", page_url="https://www.arbeitnow.com/")
        rows = []
        for r in (data.get("data") if isinstance(data, dict) else []) or []:
            if not isinstance(r, dict) or not r.get("url"):
                continue
            title = clean_whitespace(str(r.get("title") or ""))
            co = clean_whitespace(str(r.get("company_name") or ""))
            loc = clean_whitespace(str(r.get("location") or ("Remote" if r.get("remote") else "")))
            tags = [str(t) for t in (r.get("tags") or []) if t]
            if not _matches_query(keyword, location, title, co, " ".join(tags), loc, remote_ok=True):
                continue
            meta = [
                f"Remote: {'Yes' if r.get('remote') else 'No'}",
                f"Job types: {', '.join(r['job_types'])}" if isinstance(r.get("job_types"), list) and r["job_types"] else "",
                f"Tags: {', '.join(tags[:10])}" if tags else "",
            ]
            rows.append(Listing(
                source=self.key, url=str(r["url"]), title=title, company=co, location=loc,
                posted=_iso_from_epoch(r.get("created_at")),
                extra={"inline_description": str(r.get("description") or ""), "meta_lines": [m for m in meta if m], "slug": r.get("slug")},
            ))
        return rows[:25]

    def fetch(self, ctx, listing: Listing) -> Posting:
        p = _posting_from_inline(self.key, listing)
        if p:
            return p
        html = ctx.get_html(listing.url) if ctx.browser is not None else ctx.get_text(listing.url)
        return generic_posting(html, self.key, listing.url)


class HNHiringSite:
    """Hacker News monthly 'Ask HN: Who is hiring?' via Algolia API (+ Unbrowse route)."""

    key = "hn_hiring"
    label = "HN Who is Hiring"
    newest_first = True
    API = "https://hn.algolia.com/api/v1"

    def __init__(self):
        self._story_id: str | None = None

    def _latest_story_id(self, ctx) -> str:
        if self._story_id:
            return self._story_id
        url = f"{self.API}/search_by_date?query=Ask+HN:+Who+is+hiring&tags=story,author_whoishiring&hitsPerPage=1"
        data = ctx.get_json(url, pace=False, goal="find latest Ask HN Who is hiring thread",
                            page_url="https://hn.algolia.com/?q=Ask+HN+Who+is+hiring")
        hits = (data.get("hits") if isinstance(data, dict) else None) or []
        if not hits:
            return ""
        self._story_id = str(hits[0].get("objectID") or "")
        return self._story_id

    @staticmethod
    def parse_header(comment_html: str) -> tuple[str, str, str, str, str]:
        """Parse ``Company | Role | Location | Salary | URL`` from a Who is Hiring comment."""
        plain = html_to_text(comment_html or "")
        first_line = next((ln.strip() for ln in plain.splitlines() if ln.strip()), "")
        parts = [p.strip() for p in first_line.split("|") if p.strip()]
        company = parts[0][:80] if parts else "HN Startup"
        role = ""
        location = ""
        salary = ""
        for p in parts[1:]:
            pl = p.lower()
            if not salary and re.search(r"(\$|€|£|sgd|usd)\s*\d", pl):
                salary = p[:60]
            elif not location and re.search(r"\b(remote|onsite|on-site|hybrid|singapore|sf|nyc|london|berlin|europe|us|global|worldwide|apac)\b", pl):
                location = p[:80]
            elif not role and not re.match(r"^https?://", pl) and pl not in ("full-time", "full time", "part-time", "contract", "visa"):
                role = p[:100]
        if not role:
            role = parts[1][:100] if len(parts) > 1 else first_line[:100]
        link_m = re.search(r'href="(https?://[^"]+)"', comment_html or "")
        apply_url = htmlmod.unescape(link_m.group(1)) if link_m else ""
        return company, role, location or "See posting", salary, apply_url

    def search(self, ctx, keyword: str, location: str, page_no: int) -> list[Listing]:
        sid = self._latest_story_id(ctx)
        if not sid:
            return []
        url = f"{self.API}/search?tags=comment,story_{quote(sid)}&query={quote_plus(keyword or '')}&page={page_no}&hitsPerPage=20"
        data = ctx.get_json(url, goal="search Hacker News Who is hiring comments",
                            page_url=f"https://news.ycombinator.com/item?id={sid}")
        rows = []
        for h in (data.get("hits") if isinstance(data, dict) else []) or []:
            if not isinstance(h, dict) or str(h.get("parent_id") or "") != sid:
                continue  # top-level job posts only (skip replies)
            cid = str(h.get("objectID") or "")
            raw = str(h.get("comment_text") or "")
            if not cid or len(raw) < 60:
                continue
            co, role, loc, salary, apply_url = self.parse_header(raw)
            hn_url = f"https://news.ycombinator.com/item?id={cid}"
            rows.append(Listing(
                source=self.key, url=hn_url, title=role, company=co, location=loc,
                salary=salary, salary_max_monthly=salary_top_monthly(salary),
                posted=_iso_from_epoch(h.get("created_at_i") or h.get("created_at")),
                extra={"inline_description": raw, "apply_url": apply_url or hn_url, "comment_id": cid},
            ))
        return rows

    def fetch(self, ctx, listing: Listing) -> Posting:
        p = _posting_from_inline(self.key, listing)
        if p:
            return p
        cid = listing.extra.get("comment_id") or ""
        if cid:
            data = ctx.get_json(f"{self.API}/items/{quote(cid)}")
            raw = str((data or {}).get("text") or "")
            if raw:
                co, role, loc, sal, apply_url = self.parse_header(raw)
                return Posting(source=self.key, url=listing.url, title=listing.title or role,
                               company=listing.company or co, location=listing.location or loc,
                               text=html_to_text(raw), apply_url=apply_url or listing.url,
                               salary=listing.salary or sal, posted=listing.posted)
        html = ctx.get_html(listing.url) if ctx.browser is not None else ctx.get_text(listing.url)
        return generic_posting(html, self.key, listing.url)


# ── Direct Company ATS Boards (Greenhouse, Lever, Ashby) ──────────────

def _slugs_for(settings: dict | None, provider: str) -> list[str]:
    cfg = ((settings or {}).get("ats") or {}).get(provider)
    if cfg is None:
        cfg = settings_mod.DEFAULT_ATS_BOARDS.get(provider, [])
    out = []
    for raw in cfg:
        slug = re.sub(r"[^a-zA-Z0-9._-]", "", str(raw or "").strip().lower())
        if slug and slug not in out:
            out.append(slug)
    return out


class GreenhouseSite:
    key = "greenhouse"
    label = "Greenhouse"
    newest_first = False
    API = "https://boards-api.greenhouse.io/v1/boards"

    def __init__(self, boards: list[str] | None = None):
        self.boards = boards if boards is not None else list(settings_mod.DEFAULT_ATS_BOARDS["greenhouse"])

    def search(self, ctx, keyword: str, location: str, page_no: int) -> list[Listing]:
        if page_no >= len(self.boards):
            return []
        slug = self.boards[page_no]
        url = f"{self.API}/{quote(slug)}/jobs?content=true"
        try:
            data = ctx.get_json(url, goal=f"list {slug} Greenhouse jobs", page_url=f"https://boards.greenhouse.io/{quote(slug)}")
        except Exception:
            return []
        rows = []
        for r in (data.get("jobs") if isinstance(data, dict) else []) or []:
            if not isinstance(r, dict) or not r.get("absolute_url"):
                continue
            title = clean_whitespace(str(r.get("title") or ""))
            co = clean_whitespace(str(r.get("company_name") or slug.replace("-", " ").title()))
            loc = clean_whitespace(str(((r.get("location") or {}).get("name")) or ""))
            depts = [str(d.get("name") or "") for d in (r.get("departments") or []) if isinstance(d, dict)]
            if not _matches_query(keyword, location, title, co, loc, " ".join(depts), remote_ok=True):
                continue
            content = htmlmod.unescape(str(r.get("content") or ""))
            rows.append(Listing(
                source=self.key, url=str(r["absolute_url"]), title=title, company=co, location=loc,
                posted=posted_date(str(r.get("updated_at") or r.get("first_published") or "")),
                extra={
                    "board": slug,
                    "job_id": str(r.get("id") or ""),
                    "inline_description": content,
                    "apply_url": str(r["absolute_url"]),
                    "meta_lines": [f"Department: {', '.join(d for d in depts if d)}"] if any(depts) else [],
                },
            ))
        return rows

    def fetch(self, ctx, listing: Listing) -> Posting:
        p = _posting_from_inline(self.key, listing)
        if p and len(p.text) >= 80:
            return p
        slug, jid = listing.extra.get("board"), listing.extra.get("job_id")
        if slug and jid:
            r = ctx.get_json(f"{self.API}/{quote(slug)}/jobs/{quote(jid)}?questions=false")
            content = htmlmod.unescape(str((r or {}).get("content") or ""))
            loc = clean_whitespace(str((((r or {}).get("location") or {}).get("name")) or listing.location))
            return Posting(
                source=self.key, url=listing.url,
                title=clean_whitespace(str((r or {}).get("title") or listing.title)),
                company=clean_whitespace(str((r or {}).get("company_name") or listing.company or slug.title())),
                location=loc, text=html_to_text(content), apply_url=listing.url,
                posted=posted_date(str((r or {}).get("updated_at") or "")) or listing.posted,
            )
        html = ctx.get_html(listing.url) if ctx.browser is not None else ctx.get_text(listing.url)
        return generic_posting(html, self.key, listing.url, body_selectors=["#content .job-post", ".job-post-content", "main"])


class LeverSite:
    key = "lever"
    label = "Lever"
    newest_first = False
    API = "https://api.lever.co/v0/postings"

    def __init__(self, boards: list[str] | None = None):
        self.boards = boards if boards is not None else list(settings_mod.DEFAULT_ATS_BOARDS["lever"])

    def search(self, ctx, keyword: str, location: str, page_no: int) -> list[Listing]:
        if page_no >= len(self.boards):
            return []
        slug = self.boards[page_no]
        url = f"{self.API}/{quote(slug)}?mode=json"
        try:
            data = ctx.get_json(url, goal=f"list {slug} Lever jobs", page_url=f"https://jobs.lever.co/{quote(slug)}")
        except Exception:
            return []
        rows = []
        for r in (data if isinstance(data, list) else []) or []:
            if not isinstance(r, dict) or not r.get("hostedUrl"):
                continue
            title = clean_whitespace(str(r.get("text") or ""))
            co = slug.replace("-", " ").title()
            cats = r.get("categories") if isinstance(r.get("categories"), dict) else {}
            loc = clean_whitespace(str(cats.get("location") or r.get("country") or ""))
            team = clean_whitespace(str(cats.get("team") or cats.get("department") or ""))
            if not _matches_query(keyword, location, title, co, loc, team, remote_ok=True):
                continue
            parts = [str(r.get("descriptionPlain") or html_to_text(str(r.get("description") or "")))]
            for lst in r.get("lists") or []:
                if isinstance(lst, dict):
                    parts.append(f"{lst.get('text', '')}\n{html_to_text(str(lst.get('content') or ''))}")
            if r.get("additionalPlain"):
                parts.append(str(r["additionalPlain"]))
            meta = [
                f"Team: {team}" if team else "",
                f"Commitment: {cats['commitment']}" if cats.get("commitment") else "",
                f"Workplace: {r['workplaceType']}" if r.get("workplaceType") else "",
            ]
            rows.append(Listing(
                source=self.key, url=str(r["hostedUrl"]), title=title, company=co, location=loc,
                posted=_iso_from_epoch(r.get("createdAt")),
                extra={
                    "board": slug,
                    "job_id": str(r.get("id") or ""),
                    "inline_description": "\n\n".join(p for p in parts if p.strip()),
                    "apply_url": str(r.get("applyUrl") or r["hostedUrl"]),
                    "meta_lines": [m for m in meta if m],
                },
            ))
        return rows

    def fetch(self, ctx, listing: Listing) -> Posting:
        p = _posting_from_inline(self.key, listing)
        if p and len(p.text) >= 80:
            return p
        slug, jid = listing.extra.get("board"), listing.extra.get("job_id")
        if slug and jid:
            r = ctx.get_json(f"{self.API}/{quote(slug)}/{quote(jid)}?mode=json")
            if isinstance(r, dict):
                cats = r.get("categories") if isinstance(r.get("categories"), dict) else {}
                parts = [str(r.get("descriptionPlain") or html_to_text(str(r.get("description") or "")))]
                for lst in r.get("lists") or []:
                    if isinstance(lst, dict):
                        parts.append(f"{lst.get('text', '')}\n{html_to_text(str(lst.get('content') or ''))}")
                return Posting(
                    source=self.key, url=listing.url,
                    title=clean_whitespace(str(r.get("text") or listing.title)),
                    company=listing.company or slug.replace("-", " ").title(),
                    location=clean_whitespace(str(cats.get("location") or listing.location)),
                    text="\n\n".join(x for x in parts if x.strip()),
                    apply_url=str(r.get("applyUrl") or listing.url),
                    posted=_iso_from_epoch(r.get("createdAt")) or listing.posted,
                )
        html = ctx.get_html(listing.url) if ctx.browser is not None else ctx.get_text(listing.url)
        return generic_posting(html, self.key, listing.url, body_selectors=[".posting-page .section-wrapper", "main"])


class AshbySite:
    key = "ashby"
    label = "Ashby"
    newest_first = False
    API = "https://api.ashbyhq.com/posting-api/job-board"

    def __init__(self, boards: list[str] | None = None):
        self.boards = boards if boards is not None else list(settings_mod.DEFAULT_ATS_BOARDS["ashby"])

    def search(self, ctx, keyword: str, location: str, page_no: int) -> list[Listing]:
        if page_no >= len(self.boards):
            return []
        slug = self.boards[page_no]
        url = f"{self.API}/{quote(slug)}"
        try:
            data = ctx.get_json(url, goal=f"list {slug} Ashby jobs", page_url=f"https://jobs.ashbyhq.com/{quote(slug)}")
        except Exception:
            return []
        rows = []
        for r in (data.get("jobs") if isinstance(data, dict) else []) or []:
            if not isinstance(r, dict) or not r.get("jobUrl"):
                continue
            if r.get("isListed") is False:
                continue
            title = clean_whitespace(str(r.get("title") or ""))
            co = slug.replace("-", " ").title()
            loc = clean_whitespace(str(r.get("location") or ("Remote" if r.get("isRemote") else "")))
            dept = clean_whitespace(str(r.get("department") or r.get("team") or ""))
            if not _matches_query(keyword, location, title, co, loc, dept, remote_ok=True):
                continue
            desc = str(r.get("descriptionPlain") or r.get("descriptionHtml") or "")
            meta = [
                f"Department: {dept}" if dept else "",
                f"Employment type: {r['employmentType']}" if r.get("employmentType") else "",
                f"Workplace: {r['workplaceType']}" if r.get("workplaceType") else "",
            ]
            rows.append(Listing(
                source=self.key, url=str(r["jobUrl"]), title=title, company=co, location=loc,
                posted=posted_date(str(r.get("publishedAt") or "")),
                extra={
                    "board": slug,
                    "inline_description": desc,
                    "apply_url": str(r.get("applyUrl") or r["jobUrl"]),
                    "meta_lines": [m for m in meta if m],
                },
            ))
        return rows

    def fetch(self, ctx, listing: Listing) -> Posting:
        p = _posting_from_inline(self.key, listing)
        if p and len(p.text) >= 80:
            return p
        html = ctx.get_html(listing.url) if ctx.browser is not None else ctx.get_text(listing.url)
        return generic_posting(html, self.key, listing.url)


# ── Universal Custom Unbrowse Job Board Source ────────────────────────

class UnbrowseCustomSite(UnbrowseBoardSite):
    """Searches any user-added job board or careers URL using Unbrowse route learning."""

    key = "unbrowse_custom"
    label = "Custom Unbrowse boards"
    base_url = "https://example.com"
    goal_search = "search job postings"
    goal_fetch = "read job posting details"
    link_pattern = r"/(job|jobs|careers|position|opening|role|apply)/"
    newest_first = False

    def __init__(self, sources: list[dict] | None = None):
        self.sources = [
            s for s in (sources or [])
            if isinstance(s, dict) and s.get("enabled", True) and str(s.get("url") or "").startswith(("http://", "https://"))
        ]

    @property
    def page_limit(self) -> int:
        return max(1, len(self.sources))

    def search(self, ctx, keyword: str, location: str, page_no: int) -> list[Listing]:
        if page_no >= len(self.sources):
            return []
        src = self.sources[page_no]
        name = clean_whitespace(str(src.get("name") or urlparse(src["url"]).hostname or "Custom board"))
        tmpl = str(src["url"]).strip()
        url = (
            tmpl.replace("{query}", quote_plus(keyword or ""))
            .replace("{keyword}", quote_plus(keyword or ""))
            .replace("{location}", quote_plus(location or ""))
            .replace("{page}", "1")
        )
        # SSRF guard: custom user URLs must still resolve to public addresses
        from . import company as company_mod
        if not company_mod.public_address(url):
            return []
        origin = f"{urlparse(url).scheme}://{urlparse(url).netloc}"
        ub = ctx.unbrowse_do(f"list job postings on {name}", url=url, inputs={"q": keyword, "location": location})
        if ub.get("ok") and ub.get("data") is not None:
            parsed = [lst for rec in unbrowse_client.extract_records(ub["data"])
                      if (lst := _listing_from_record(self.key, origin, rec))]
            if parsed:
                return parsed
        html = (
            ctx.get_html(url, isolated=True, allow=lambda u: bool(company_mod.public_address(u)))
            if ctx.browser is not None else ctx.get_text(url)
        )
        return self.parse_search_html(html, url)


# ── Registry specs for all 20 added sources ───────────────────────────

def register_all() -> dict[str, dict]:
    """Return registry descriptors for all expanded job sources."""
    return {
        "glints": {
            "label": "Glints",
            "group": "Singapore & APAC",
            "domains": ("glints.com",),
            "login_url": "https://glints.com/sg/login",
            "status": "SG & SEA startup, tech and business jobs. Reads embedded job data and Unbrowse routes.",
            "factory": lambda s: GlintsSite(),
        },
        "nodeflair": {
            "label": "NodeFlair",
            "group": "Singapore & APAC",
            "domains": ("nodeflair.com",),
            "login_url": "https://www.nodeflair.com/users/sign_in",
            "status": "Singapore tech jobs with verified salary ranges. Powered by Unbrowse route learning.",
            "factory": lambda s: NodeFlairSite(),
        },
        "fastjobs": {
            "label": "FastJobs",
            "group": "Singapore & APAC",
            "domains": ("fastjobs.sg",),
            "login_url": "https://www.fastjobs.sg/login/",
            "status": "Singapore local job board. Powered by Unbrowse route learning.",
            "factory": lambda s: FastJobsSite(),
        },
        "foundit": {
            "label": "foundit",
            "group": "Singapore & APAC",
            "domains": ("foundit.sg",),
            "login_url": "https://www.foundit.sg/rio/login",
            "status": "Singapore & APAC board (formerly Monster SG). Powered by Unbrowse route learning.",
            "factory": lambda s: FounditSite(),
        },
        "efinancialcareers": {
            "label": "eFinancialCareers",
            "group": "Singapore & APAC",
            "domains": ("efinancialcareers.sg", "efinancialcareers.com"),
            "login_url": "https://www.efinancialcareers.sg/login",
            "status": "Banking, quant, fintech and technology roles in Singapore & global hubs (via Unbrowse).",
            "factory": lambda s: EFinancialCareersSite(),
        },
        "glassdoor": {
            "label": "Glassdoor",
            "group": "Singapore & APAC",
            "domains": ("glassdoor.sg", "glassdoor.com"),
            "login_url": "https://www.glassdoor.sg/profile/login_input.htm",
            "status": "Jobs and salary estimates via Unbrowse (import your Glassdoor session on Connections for best results).",
            "factory": lambda s: GlassdoorSite(),
        },
        "careersgov": {
            "label": "Careers@Gov",
            "group": "Singapore & APAC",
            "domains": ("careers.gov.sg",),
            "login_url": "",
            "status": "Singapore public service & statutory board openings (via Unbrowse).",
            "factory": lambda s: CareersGovSite(),
        },
        "wellfound": {
            "label": "Wellfound",
            "group": "Startups, Tech & Remote",
            "domains": ("wellfound.com", "angel.co"),
            "login_url": "https://wellfound.com/login",
            "status": "Startup roles with equity & salary ranges via Unbrowse.",
            "factory": lambda s: WellfoundSite(),
        },
        "yc_jobs": {
            "label": "YC Work at a Startup",
            "group": "Startups, Tech & Remote",
            "domains": ("workatastartup.com",),
            "login_url": "https://account.ycombinator.com/",
            "status": "Y Combinator startup jobs via Unbrowse.",
            "factory": lambda s: YCJobsSite(),
        },
        "hn_hiring": {
            "label": "HN Who is Hiring",
            "group": "Startups, Tech & Remote",
            "domains": ("news.ycombinator.com",),
            "login_url": "",
            "status": "Latest monthly Hacker News 'Who is hiring?' thread via Algolia API & Unbrowse.",
            "factory": lambda s: HNHiringSite(),
        },
        "remotive": {
            "label": "Remotive",
            "group": "Startups, Tech & Remote",
            "domains": ("remotive.com",),
            "login_url": "",
            "status": "Curated remote software, product, design and ops roles (structured API + Unbrowse).",
            "factory": lambda s: RemotiveSite(),
        },
        "remoteok": {
            "label": "RemoteOK",
            "group": "Startups, Tech & Remote",
            "domains": ("remoteok.com",),
            "login_url": "",
            "status": "Global remote tech & startup jobs with salary bands (structured API + Unbrowse).",
            "factory": lambda s: RemoteOKSite(),
        },
        "himalayas": {
            "label": "Himalayas",
            "group": "Startups, Tech & Remote",
            "domains": ("himalayas.app",),
            "login_url": "",
            "status": "Remote jobs with timezone and location filters (structured API + Unbrowse).",
            "factory": lambda s: HimalayasSite(),
        },
        "jobicy": {
            "label": "Jobicy",
            "group": "Startups, Tech & Remote",
            "domains": ("jobicy.com",),
            "login_url": "",
            "status": "Remote jobs feed filtered by keyword tag (structured API + Unbrowse).",
            "factory": lambda s: JobicySite(),
        },
        "weworkremotely": {
            "label": "We Work Remotely",
            "group": "Startups, Tech & Remote",
            "domains": ("weworkremotely.com",),
            "login_url": "",
            "status": "Remote engineering, design and product feed (RSS + Unbrowse).",
            "factory": lambda s: WeWorkRemotelySite(),
        },
        "arbeitnow": {
            "label": "Arbeitnow",
            "group": "Startups, Tech & Remote",
            "domains": ("arbeitnow.com",),
            "login_url": "",
            "status": "Tech, remote and visa-sponsored roles (structured API + Unbrowse).",
            "factory": lambda s: ArbeitnowSite(),
        },
        "greenhouse": {
            "label": "Greenhouse",
            "group": "Direct Company ATS & Custom",
            "domains": ("greenhouse.io",),
            "login_url": "",
            "status": "Reads company Greenhouse boards directly (configure company slugs in Preferences).",
            "factory": lambda s: GreenhouseSite(_slugs_for(s, "greenhouse")),
        },
        "lever": {
            "label": "Lever",
            "group": "Direct Company ATS & Custom",
            "domains": ("lever.co",),
            "login_url": "",
            "status": "Reads company Lever boards directly (configure company slugs in Preferences).",
            "factory": lambda s: LeverSite(_slugs_for(s, "lever")),
        },
        "ashby": {
            "label": "Ashby",
            "group": "Direct Company ATS & Custom",
            "domains": ("ashbyhq.com",),
            "login_url": "",
            "status": "Reads company Ashby boards directly (configure company slugs in Preferences).",
            "factory": lambda s: AshbySite(_slugs_for(s, "ashby")),
        },
        "unbrowse_custom": {
            "label": "Custom job boards",
            "group": "Direct Company ATS & Custom",
            "domains": (),
            "login_url": "",
            "status": "Any job board or careers search URL you add in Preferences — Unbrowse learns its API automatically.",
            "factory": lambda s: UnbrowseCustomSite((s or {}).get("custom_sources")),
        },
    }
