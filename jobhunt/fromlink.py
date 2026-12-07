"""Build a package for one job you found yourself (the Hunt page's "Build from a link").

You paste a job's link; JobHunt reads that one posting and builds the same package a hunt builds for a match:
the posting PDF, a tailored resume and cover letter, the match report (requirement by requirement), the company
summary and market pay. Before building it runs the hunt's own fit check (the filter call), so the match report
says how well the job fits your preferences, but it builds either way: you picked this job. Nothing is applied
for; the job lands in Ready like any draft.

Which links it reads, and how:
  MyCareersFuture  /job/...-<id>: the public API, as a hunt does
  LinkedIn         /jobs/view/<id> (or ?currentJobId=<id>): the public guest job page, as a hunt does
  JobStreet        /job/<id> (or ?jobId=<id>): the posting page in JobHunt's browser, as a hunt does
  Indeed           ?jk=<key> (or ?vjk=<key>): the job's own page in a window. Logged out, Indeed sends that page
                   to its sign-in page (seen live on 2026-10-15), so this needs you logged in to Indeed on
                   Accounts; if Indeed still says no, paste the job text instead. Not yet checked live.
  Practice board   its job pages
  Anything else    a company's careers page or an application system (Greenhouse, Lever, Workday...): read in
                   the same throwaway browser company websites load in (no logins, ordinary websites only),
                   from the page's JobPosting data when it has some, else its main text

When a page can't be read (a sign-in wall, a robot check, a page that builds itself too late), paste the job's text
into the form with its company and title: then no page is loaded at all.
"""
import json
import re
from urllib.parse import parse_qs, urlparse

import httpx
from bs4 import BeautifulSoup

from . import company, db, profile, render, secrets_store, sites, tuning
from .extract import Listing, Posting, clean_whitespace, find_jsonld_jobposting, generic_posting
from .llm import BudgetExceeded, LLMError, RateLimited
from .sites import PageUnavailable, SiteBlocked, SiteContext

MIN_TEXT = 80  # a posting with less text than this is a page that didn't load, not a job (as in a hunt)
MAX_PASTED = 30000

# Where the job text sits on pages that aren't a known board, tried before <main> / <article> / <body>.
GENERIC_BODY = ["[itemprop=description]", ".job-description", "#job-description", "#jobDescriptionText",
                ".posting-page .section-wrapper", "#content .job-post", "[data-automation-id=jobPostingDescription]",
                ".description"]


class LinkProblem(LLMError):
    """The link can't be built from, with what to do about it (shown to you as it is)."""


PASTE_HINT = ("Open the job yourself, copy its description into Job text (with its company and title) and "
              "press Build again: then JobHunt doesn't load the page at all.")


# ── which site a link is ─────────────────────────────────────────────

def _host(url: str) -> str:
    return (urlparse(url).hostname or "").lower()


def _on(host: str, domain: str) -> bool:
    return host == domain or host.endswith("." + domain)


def recognise(url: str, settings: dict) -> tuple[str, Listing]:
    """('jobstreet', Listing) for a link to one job on a board JobHunt knows, ('', Listing) for any other page.
    The listing's url is the board's own short link for the job (the same one a hunt stores), so the tracker
    knows it again. Raises LinkProblem for something that isn't a web link."""
    url = (url or "").strip()
    u = urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise LinkProblem("That isn't a web link: paste the address from the job's page (it starts with https://).")
    host, path, query = _host(url), u.path, parse_qs(u.query)
    demo = (settings.get("demo_board_url") or "").rstrip("/")
    if demo and url.startswith(demo + "/"):
        return "demo", Listing(source="demo", url=url, title="")
    if _on(host, sites.MCF_HOST):
        m = re.search(r"([0-9a-f]{32})/?$", path)
        if m:
            return "mycareersfuture", Listing(source="mycareersfuture", url=url.split("?")[0].split("#")[0], title="",
                                              extra={"uuid": m.group(1)})
    if _on(host, "linkedin.com"):
        m = re.search(r"/jobs/view/(?:[^/?#]*?-)?(\d{6,})", path)
        job_id = m.group(1) if m else next((v for v in query.get("currentJobId", []) if v.isdigit()), "")
        if job_id:
            return "linkedin", Listing(source="linkedin", url=f"https://www.linkedin.com/jobs/view/{job_id}/", title="",
                                       extra={"job_id": job_id})
    if _on(host, "jobstreet.com"):
        m = re.search(r"/job/(\d+)", path)
        job_id = m.group(1) if m else next((v for v in query.get("jobId", []) if v.isdigit()), "")
        if job_id:
            return "jobstreet", Listing(source="jobstreet", url=f"https://{host}/job/{job_id}", title="")
    if _on(host, "indeed.com"):
        jk = next((sites.indeed_job_key(v) for k in ("jk", "vjk") for v in query.get(k, []) if sites.indeed_job_key(v)), "")
        if jk:
            return "indeed", Listing(source="indeed", url=f"https://{host if host.count('.') >= 2 else 'sg.indeed.com'}"
                                                          f"/viewjob?jk={jk}", title="")
    if _on(host, "greenhouse.io"):
        m = re.search(r"/([^/?#]+)/jobs/(\d+)", path)
        if m:
            slug, jid = m.group(1).lower(), m.group(2)
            return "greenhouse", Listing(source="greenhouse", url=url.split("?")[0].split("#")[0], title="",
                                         extra={"board": slug, "job_id": jid})
    if _on(host, "lever.co"):
        m = re.search(r"/([^/?#]+)/([0-9a-f-]{8,})", path, re.I)
        if m:
            return "lever", Listing(source="lever", url=f"https://jobs.lever.co/{m.group(1)}/{m.group(2)}", title="",
                                    extra={"board": m.group(1).lower(), "job_id": m.group(2)})
    if _on(host, "ashbyhq.com"):
        m = re.search(r"/([^/?#]+)/([0-9a-f-]{8,})", path, re.I)
        if m:
            return "ashby", Listing(source="ashby", url=url.split("?")[0].split("#")[0], title="",
                                    extra={"board": m.group(1).lower(), "job_id": m.group(2)})
    if _on(host, "news.ycombinator.com") and path.rstrip("/") == "/item":
        cid = next((v for v in query.get("id", []) if v.isdigit()), "")
        if cid:
            return "hn_hiring", Listing(source="hn_hiring", url=f"https://news.ycombinator.com/item?id={cid}",
                                        title="", extra={"comment_id": cid})
    for skey, spec in sites.SITE_REGISTRY.items():
        if skey in ("demo", "mycareersfuture", "linkedin", "jobstreet", "indeed", "greenhouse", "lever", "ashby", "hn_hiring", "unbrowse_custom"):
            continue
        if any(_on(host, d) for d in (spec.get("domains") or ())):
            return skey, Listing(source=skey, url=url.split("#")[0], title="")
    return "", Listing(source=host.removeprefix("www."), url=url, title="")


def label(key: str) -> str:
    if key == "demo":
        return "The practice board"
    if key in sites.SITE_REGISTRY:
        return sites.SITE_REGISTRY[key]["label"]
    return "That page"


# ── reading the posting ───────────────────────────────────────────────

def indeed_posting(html: str, listing: Listing) -> Posting:
    """An Indeed job's own page (viewjob?jk=...): the job data the page carries (the same shape as the data a
    hunt reads from a card click), else its JobPosting data or its description box."""
    jk = (parse_qs(urlparse(listing.url).query).get("jk") or [""])[0]
    m = re.search(r"window\._initialData\s*=\s*", html or "")
    if m:
        try:
            data, _ = json.JSONDecoder().raw_decode(html, m.end())
            if isinstance(data, dict):
                p = sites.IndeedSite().posting_from_job({"body": {**data, "jobKey": data.get("jobKey") or jk}}, listing)
                if len(p.text) >= MIN_TEXT and p.title and p.company:
                    return p
        except (ValueError, PageUnavailable, AttributeError, TypeError):
            pass
    p = generic_posting(html, "indeed", listing.url, body_selectors=["#jobDescriptionText"],
                        title_sel="[data-testid='jobsearch-JobInfoHeader-title'], h1",
                        company_sel="[data-testid='inlineHeader-companyName'], [data-company-name='true']",
                        location_sel="[data-testid='inlineHeader-companyLocation'], [data-testid='job-location']")
    p.title = re.sub(r"\s*-\s*job post\s*$", "", p.title or "", flags=re.I)
    p.apply_url = listing.url
    return p


def page_posting(html: str, listing: Listing) -> Posting:
    """Any other page: its JobPosting data (most careers pages and application systems have it), else the
    page's own heading and main text. The company falls back to the site's own name (og:site_name)."""
    p = generic_posting(html, listing.source, listing.url, body_selectors=GENERIC_BODY)
    soup = BeautifulSoup(html or "", "html.parser")
    og_title = soup.find("meta", attrs={"property": "og:title"})
    if og_title and og_title.get("content") and not soup.find("h1") and not (find_jsonld_jobposting(html) or {}).get("title"):
        p.title = clean_whitespace(og_title["content"])  # better than the browser-tab title generic_posting fell back to
    if not p.company:
        meta = soup.find("meta", attrs={"property": "og:site_name"}) or soup.find("meta", attrs={"name": "application-name"})
        p.company = clean_whitespace(meta.get("content", "")) if meta else ""
    apply = render.web_url(p.apply_url)
    p.apply_url = apply if apply != "#" else listing.url  # never a javascript: or relative link
    return p


def read(ctx: SiteContext, key: str, listing: Listing, settings: dict) -> Posting:
    """Load the link's page (paced like a hunt's) and read the posting. Raises LinkProblem with what to do."""
    where = label(key)
    try:
        if key == "indeed":
            p = indeed_posting(ctx.get_html(listing.url, tab=sites.IndeedSite.TAB), listing)
            if p.apply_url.startswith(sites.MCF_SEARCH):
                try:
                    p.apply_url = sites.mcf_job_url(ctx, p.title, p.company, p.salary) or p.apply_url
                except (SiteBlocked, PageUnavailable, httpx.HTTPError, ValueError):
                    pass
        elif key:
            p = sites.get_site(key, settings).fetch(ctx, listing)
        else:
            if not company.public_address(listing.url):
                raise LinkProblem("JobHunt only opens ordinary websites: not this PC, your home network, or an "
                                  "address it can't find. Check the link.")
            from . import extra_sites
            ub_fn = getattr(ctx, "unbrowse_do", None)
            ub = ub_fn("read job posting details", url=listing.url) if callable(ub_fn) else {}
            p = extra_sites._posting_from_unbrowse_data(listing.source, listing, ub["data"]) if (ub.get("ok") and ub.get("data") is not None) else None
            if p is None:
                html = ctx.get_html(listing.url, isolated=True, allow=lambda u: bool(company.public_address(u)))
                p = page_posting(html, listing)
    except LinkProblem:
        raise
    except SiteBlocked as e:
        if key == "indeed":
            raise LinkProblem("Indeed only shows a job's own page to someone logged in, and sometimes asks you to "
                              "prove you're human. On Accounts press Log in next to Indeed and log in (tick its "
                              f"human check if it shows one), then try again. Or: {PASTE_HINT}") from None
        raise LinkProblem(f"{where} showed a sign-in page or a robot check ({e}). {PASTE_HINT}") from None
    except PageUnavailable as e:
        raise LinkProblem(f"{where} answered {e}: check the link still opens the job. {PASTE_HINT}") from None
    except PermissionError as e:
        raise LinkProblem(f"That page sent JobHunt somewhere it doesn't go ({e}). {PASTE_HINT}") from None
    except (LLMError, BudgetExceeded):
        raise
    except Exception as e:  # a timeout, a page that never finished loading...
        raise LinkProblem(f"{where} couldn't be read ({type(e).__name__}). {PASTE_HINT}") from None
    p.url = listing.url
    p.source = listing.source
    p.apply_url = p.apply_url or listing.url
    return p


def pasted_posting(listing: Listing, text: str, company_name: str, title: str, location: str = "") -> Posting:
    """The job as you pasted it: no page is loaded."""
    if not company_name or not title:
        raise LinkProblem("With pasted job text, also type the company and the job title.")
    return Posting(source=listing.source, url=listing.url, title=title, company=company_name, location=location,
                   text=clean_whitespace(text)[:MAX_PASTED], apply_url=listing.url)


# ── the task ──────────────────────────────────────────────────────────

def readiness(s: dict) -> list[tuple[str, str]]:
    """What stops a link from being built (a hunt's list without its search keywords and preferences: the fit
    check reads your preferences when you have them, but a package needs only the key, you, and your profile)."""
    missing = []
    if not secrets_store.has_secret(secrets_store.api_key_name(s["provider"])):
        missing.append(("Add your AI key", "/accounts"))
    contact = profile.load_contact()
    if not (contact.get("name") and contact.get("email")):
        missing.append(("Add your name and email", "/profile#contact"))
    if not profile.load_profile().strip():
        missing.append(("Build or write your profile", "/profile#profiletext"))
    return missing


def already(task, job: dict) -> str:
    """You have this job already: the task ends there, and the Hunt page opens that job."""
    task.result_job = job["id"]
    task.log(f"Already in your tracker: {job['company']} - {job['role']} ({job['state']}); nothing was built.")
    return f"You already have this job ({job['state']}), so nothing new was built: here it is."


def run(task) -> str:
    from . import hunt  # hunt imports this module for its task list
    p, s = task.params, task.settings
    missing = readiness(s)
    if missing:
        raise LLMError("Before a package can be built: " + "; ".join(w[0].lower() + w[1:] for w, _ in missing) + ".")
    key, listing = recognise(p.get("url", ""), s)
    text = (p.get("text") or "").strip()
    given_company, given_title = clean_whitespace(p.get("company") or ""), clean_whitespace(p.get("title") or "")
    found = db.tracked_job(listing.url) or db.tracked_job(p["url"].strip())
    if found:
        return already(task, found)
    task.get_llm()  # no AI key: say so before loading any page
    task.log(f"Building from a link: {listing.url}")
    browser = hunt.make_browser(headless=key != "indeed")  # Indeed turns away a browser without a window
    ctx = SiteContext(browser, s["pacing"], task.stop_event, lambda m: task.log(m),
                      unbrowse_runtime=getattr(task, "unbrowse", None))
    try:
        if text:
            task.log("Using the job text you pasted (the page isn't loaded).")
            posting = pasted_posting(listing, text, given_company, given_title)
        else:
            posting = read(ctx, key, listing, s)
            posting.company = given_company or posting.company  # what you typed wins over what the page said
            posting.title = given_title or posting.title
        task.check_stop()
        if len(posting.text) < MIN_TEXT:
            raise LinkProblem(f"{label(key)} came back without the job's text (often a page that builds itself "
                              f"too late, or a robot check). {PASTE_HINT}")
        if not posting.company or not posting.title:
            raise LinkProblem("Couldn't tell the " + ("company" if not posting.company else "job title")
                              + " from that page: type it into the form (under 'Page won't read?') and try again.")
        found = db.tracked_job(posting.url, posting.company, posting.title, posting.salary, posting.apply_url)
        if found:
            return already(task, found)
        notes = []
        hit = hunt._avoid_hit(s["scope"].get("avoid_words", []), posting.title, posting.company)
        if hit:
            notes.append(f"It has one of your avoid words: '{hit}'.")
        below = hunt._below_floor(posting.salary_max_monthly, profile.salary_floor())
        if below:
            notes.append(f"Its {below}.")
        task.log(f"Read: {posting.company} - {posting.title}. Checking how well it fits you...")
        try:
            verdict = hunt.judge(task, posting, profile.load_scope_text(), profile.load_profile(),
                                 profile.load_screening()["expected_salary"], tuning.dislikes_text())
        except (RateLimited, BudgetExceeded):
            raise
        except LLMError as e:  # the fit check is extra here: build anyway, just without a score
            task.log(f"The fit check couldn't be read ({e}); building anyway.", "warn")
            verdict = {"apply": True, "score": None, "reasons": [], "doubts": ""}
        score = f" ({verdict['score']}/10)" if verdict.get("score") is not None else ""
        if verdict["apply"]:
            heading = f"JobHunt's fit check{score}: worth applying"
        else:
            heading = f"JobHunt's fit check{score}: probably not a fit (built because you asked)"
        task.log(f"Fit check{score}: {'worth applying' if verdict['apply'] else 'probably not a fit'}"
                 + (f" ({'; '.join(map(str, verdict['reasons']))[:160]})" if verdict["reasons"] else "")
                 + ". Building the package.")
        verdict = dict(verdict, reasons=[*map(str, verdict["reasons"]), *notes])
        db.mark_seen(listing.url, listing.source, posting.company, posting.title, "match", "built from a link you gave",
                     salary=posting.salary, apply_url=posting.apply_url)
        db.retire_failed(posting.url)  # an earlier try that failed holds this link
        job_id = hunt.build_package(task, browser, posting, verdict, ctx, reasons_heading=heading)
        task.result_job = job_id
        db.add_history(job_id, "Built from a link you gave" + (" (with the job text you pasted)." if text else "."))
        job = db.get_job(job_id)
        if job["state"] != "Ready":
            raise LLMError("The package couldn't be built: the job page says why.")
        return (f"Package ready: {posting.company} - {posting.title}{score}. Review it, then approve it or apply "
                "yourself." + (" Heads up: " + " ".join(notes) if notes else ""))
    finally:
        browser.close()
