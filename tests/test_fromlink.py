"""Build from a link: one job you found yourself, read from its link (or pasted), built like a hunt's match."""
import json

import pytest
from fastapi.testclient import TestClient

from jobhunt import db, fromlink, hunt, paths, settings
from jobhunt.extract import Listing, Posting
from jobhunt.sites import PageUnavailable, SiteBlocked
from jobhunt.web.app import create_app

SAME_ORIGIN = {"origin": "http://127.0.0.1:8765"}
S = {"demo_board_url": "http://127.0.0.1:9/demo"}


# ── which site a link is ──────────────────────────────────────────────

@pytest.mark.parametrize("url, key, canonical, extra", [
    ("https://sg.jobstreet.com/job/81234567?type=standard&ref=search-standalone", "jobstreet",
     "https://sg.jobstreet.com/job/81234567", {}),
    ("https://sg.jobstreet.com/software-engineer-jobs?jobId=81234567&type=standard", "jobstreet",
     "https://sg.jobstreet.com/job/81234567", {}),
    ("https://www.linkedin.com/jobs/view/backend-engineer-at-lumen-4012345678/?trk=public", "linkedin",
     "https://www.linkedin.com/jobs/view/4012345678/", {"job_id": "4012345678"}),
    ("https://www.linkedin.com/jobs/collections/recommended/?currentJobId=4012345678", "linkedin",
     "https://www.linkedin.com/jobs/view/4012345678/", {"job_id": "4012345678"}),
    ("https://www.mycareersfuture.gov.sg/job/information-technology/backend-engineer-lumen-0a1b2c3d4e5f60718293a4b5c6d7e8f9?src=x",
     "mycareersfuture",
     "https://www.mycareersfuture.gov.sg/job/information-technology/backend-engineer-lumen-0a1b2c3d4e5f60718293a4b5c6d7e8f9",
     {"uuid": "0a1b2c3d4e5f60718293a4b5c6d7e8f9"}),
    ("https://sg.indeed.com/viewjob?jk=1f2e3d4c5b6a7980&from=serp", "indeed",
     "https://sg.indeed.com/viewjob?jk=1f2e3d4c5b6a7980", {}),
    ("https://sg.indeed.com/jobs?q=python&vjk=1f2e3d4c5b6a7980", "indeed",
     "https://sg.indeed.com/viewjob?jk=1f2e3d4c5b6a7980", {}),
    ("http://127.0.0.1:9/demo/job/1", "demo", "http://127.0.0.1:9/demo/job/1", {}),
    ("https://boards.greenhouse.io/lumen/jobs/123456", "greenhouse",
     "https://boards.greenhouse.io/lumen/jobs/123456", {"board": "lumen", "job_id": "123456"}),
    ("https://careers.lumen-example.com/jobs/123456", "",
     "https://careers.lumen-example.com/jobs/123456", {}),
    ("https://www.jobstreet.com/about", "", "https://www.jobstreet.com/about", {}),  # not a job: read as a page
])
def test_recognise(url, key, canonical, extra):
    got_key, listing = fromlink.recognise(url, S)
    assert (got_key, listing.url, listing.extra) == (key, canonical, extra)
    assert listing.source == (key or listing.source)


def test_recognise_names_an_other_page_by_its_site():
    assert fromlink.recognise("https://www.careers.lumen.example/jobs/9", S)[1].source == "careers.lumen.example"


@pytest.mark.parametrize("bad", ["", "not a link", "ftp://x.example/job", "javascript:alert(1)", "www.x.com/job/1"])
def test_recognise_refuses_what_isnt_a_web_link(bad):
    with pytest.raises(fromlink.LinkProblem, match="isn't a web link"):
        fromlink.recognise(bad, S)


def test_indeed_link_with_a_trap_key_is_just_a_page():
    assert fromlink.recognise("https://sg.indeed.com/viewjob?jk=0123456789abcdef", S)[0] == ""


# ── reading pages ─────────────────────────────────────────────────────

LD_PAGE = """<html><head><title>Backend Engineer | Lumen</title>
<script type="application/ld+json">{"@type": "JobPosting", "title": "Backend Engineer",
 "hiringOrganization": {"@type": "Organization", "name": "Lumen Analytics"},
 "url": "https://apply.lumen.example/backend",
 "description": "<p>Build Python services that process two million shipment events a day, on AWS, with PostgreSQL.</p>"}</script>
</head><body><h1>Backend Engineer</h1></body></html>"""

PLAIN_PAGE = """<html><head><title>Careers</title><meta property="og:site_name" content="Kopi Labs">
<meta property="og:title" content="Full-stack Engineer"></head><body><nav>menu</nav>
<main><div class="job-description"><p>We build ordering software for 900 cafes. You will own our Python APIs and the React
app that baristas use, from design to on-call.</p></div></main></body></html>"""


def test_page_posting_reads_jobposting_data():
    p = fromlink.page_posting(LD_PAGE, Listing(source="lumen.example", url="https://lumen.example/jobs/1", title=""))
    assert (p.title, p.company, p.apply_url) == ("Backend Engineer", "Lumen Analytics", "https://apply.lumen.example/backend")
    assert "two million shipment events" in p.text


def test_page_posting_without_jobposting_data_uses_the_site_name_and_main_text():
    p = fromlink.page_posting(PLAIN_PAGE, Listing(source="kopi.example", url="https://kopi.example/careers/7", title=""))
    assert (p.title, p.company, p.apply_url) == ("Full-stack Engineer", "Kopi Labs", "https://kopi.example/careers/7")
    assert "900 cafes" in p.text and "menu" not in p.text


def test_page_posting_never_keeps_a_script_link_to_apply():
    page = LD_PAGE.replace("https://apply.lumen.example/backend", "javascript:steal()")
    p = fromlink.page_posting(page, Listing(source="x", url="https://lumen.example/jobs/1", title=""))
    assert p.apply_url == "https://lumen.example/jobs/1"


def test_indeed_page_reads_the_job_data_it_carries():
    data = {"jobInfoWrapperModel": {"jobInfoModel": {
        "jobInfoHeaderModel": {"jobTitle": "Data Engineer", "companyName": "Harbourline", "formattedLocation": "Singapore"},
        "sanitizedJobDescription": "<p>" + "Build pipelines for card payments across the region. " * 3 + "</p>"}},
        "salaryInfoModel": {"salaryText": "$7,000 - $9,000 a month"}, "indeedApplyButtonContainer": {"x": 1}}
    html = f"<html><script>window._initialData = {json.dumps(data)};\nwindow.other = 1;</script></html>"
    listing = Listing(source="indeed", url="https://sg.indeed.com/viewjob?jk=1f2e3d4c5b6a7980", title="")
    p = fromlink.indeed_posting(html, listing)
    assert (p.title, p.company, p.salary) == ("Data Engineer", "Harbourline", "$7,000 - $9,000 a month")
    assert p.apply_url == listing.url  # Indeed's own apply


def test_indeed_page_without_job_data_falls_back_to_its_description_box():
    html = ("<html><h1 data-testid='jobsearch-JobInfoHeader-title'>Data Engineer - job post</h1>"
            "<div data-testid='inlineHeader-companyName'>Harbourline</div>"
            "<div id='jobDescriptionText'><p>" + "Build pipelines for card payments across the region. " * 3 + "</p></div></html>")
    listing = Listing(source="indeed", url="https://sg.indeed.com/viewjob?jk=1f2e3d4c5b6a7980", title="")
    p = fromlink.indeed_posting(html, listing)
    assert (p.title, p.company) == ("Data Engineer", "Harbourline") and "card payments" in p.text


class _Ctx:
    """A SiteContext whose page loads fail the way a site can."""
    def __init__(self, error):
        self.error = error

    def get_html(self, *a, **k):
        raise self.error

    def get_json(self, *a, **k):
        raise self.error


@pytest.mark.parametrize("key, url, error, says", [
    ("indeed", "https://sg.indeed.com/viewjob?jk=1f2e3d4c5b6a7980", SiteBlocked("sign-in wall"), "log in"),
    ("jobstreet", "https://sg.jobstreet.com/job/81234567", SiteBlocked("block page"), "robot check"),
    ("jobstreet", "https://sg.jobstreet.com/job/81234567", PageUnavailable("HTTP 404"), "HTTP 404"),
    ("jobstreet", "https://sg.jobstreet.com/job/81234567", TimeoutError("slow"), "couldn't be read (TimeoutError)"),
])
def test_read_says_what_to_do_when_a_page_wont_read(key, url, error, says):
    listing = fromlink.recognise(url, S)[1]
    with pytest.raises(fromlink.LinkProblem) as e:
        fromlink.read(_Ctx(error), key, listing, S)
    assert says in str(e.value) and "Job text" in str(e.value)


def test_read_never_opens_this_pc_or_the_home_network():
    listing = fromlink.recognise("http://192.168.1.10/jobs/1", S)[1]
    with pytest.raises(fromlink.LinkProblem, match="ordinary websites"):
        fromlink.read(_Ctx(AssertionError("must not load")), "", listing, S)


# ── the task ──────────────────────────────────────────────────────────

def _prepare(demo_server):
    settings.update({"demo_board_url": demo_server, "scope": {"keywords": [], "location": "Singapore"},
                     "pacing": {"min_delay_s": 0, "max_delay_s": 0, "action_delay_s": 0}})


def _run(params):
    runner = hunt.Runner()
    runner.start("link", params)
    runner.wait(180)
    return runner


def test_link_to_a_job_builds_its_package(demo_server, secrets, candidate, fake_llm):
    _prepare(demo_server)
    runner = _run({"url": f"{demo_server}/job/1"})
    st = runner.status()
    assert st["last_status"] == "done", [e["message"] for e in db.recent_events()]
    job = db.get_job(st["result_job"])
    assert (job["state"], job["company"], job["source"]) == ("Ready", "Lumen Analytics", "demo")
    assert job["url"] == f"{demo_server}/job/1" and job["match_score"] == 8
    assert "Built from a link you gave" in job["history"]
    folder = paths.jobs_dir() / job["folder"]
    assert {"posting.pdf", "resume.pdf", "cover_letter.pdf", "match_report.md", "company.md"} <= {p.name for p in folder.iterdir()}
    report = (folder / "match_report.md").read_text(encoding="utf-8")
    assert "## JobHunt's fit check (8/10): worth applying" in report and "Why it was picked" not in report
    assert "Package ready: Lumen Analytics" in st["last_result"]
    assert db.was_seen(f"{demo_server}/job/1")  # a hunt won't judge it again
    assert [c["stage"] for c in db.job_calls(job["id"])] == ["filter", "tailor", "company"]


def test_a_job_you_already_have_is_opened_not_built_again(demo_server, secrets, candidate, fake_llm):
    _prepare(demo_server)
    first = _run({"url": f"{demo_server}/job/1"}).status()["result_job"]
    calls = len(fake_llm.requests)
    st = _run({"url": f"{demo_server}/job/1"}).status()
    assert st["last_status"] == "done" and st["result_job"] == first
    assert "already have this job" in st["last_result"]
    assert len(db.list_jobs()) == 1 and len(fake_llm.requests) == calls  # no AI spent


def test_a_package_that_failed_can_be_built_again(demo_server, secrets, candidate, fake_llm):
    _prepare(demo_server)
    first = _run({"url": f"{demo_server}/job/1"}).status()["result_job"]
    db.update_job(first, state="Error")
    st = _run({"url": f"{demo_server}/job/1"}).status()
    assert st["last_status"] == "done" and st["result_job"] != first, st["last_result"]
    old = db.get_job(first)
    assert old["state"] == "Error" and old["url"].endswith(f"#failed-{first}") and "Built again" in old["history"]


def test_a_poor_fit_is_still_built_and_says_so(demo_server, secrets, candidate, fake_llm):
    _prepare(demo_server)
    settings.update({"scope": {"avoid_words": ["intern"]}})
    fake_llm.filter_override = lambda user: json.dumps({"decision": "skip", "score": 3, "reasons": ["junior role"],
                                                        "doubts": ""})
    st = _run({"url": f"{demo_server}/job/2"}).status()  # Marketing Intern
    assert st["last_status"] == "done", [e["message"] for e in db.recent_events()]
    job = db.get_job(st["result_job"])
    report = (paths.jobs_dir() / job["folder"] / "match_report.md").read_text(encoding="utf-8")
    assert "probably not a fit (built because you asked)" in report
    assert "- junior role" in report and "avoid words: 'intern'" in report
    assert "Heads up" in st["last_result"]


def test_pasted_text_is_used_without_loading_any_page(secrets, candidate, fake_llm, monkeypatch):
    settings.update({"pacing": {"min_delay_s": 0, "max_delay_s": 0}})
    monkeypatch.setattr(fromlink, "read", lambda *a, **k: pytest.fail("the page was loaded"))
    text = ("Kopi Labs builds ordering software for 900 cafes. You will own our Python APIs and the React app "
            "baristas use. 3+ years of Python and PostgreSQL.")
    st = _run({"url": "https://careers.kopi.example/jobs/7", "text": text, "company": "Kopi Labs",
               "title": "Full-stack Engineer"}).status()
    assert st["last_status"] == "done", [e["message"] for e in db.recent_events()]
    job = db.get_job(st["result_job"])
    assert (job["company"], job["role"], job["source"]) == ("Kopi Labs", "Full-stack Engineer", "careers.kopi.example")
    assert job["apply_url"] == "https://careers.kopi.example/jobs/7" and "900 cafes" in job["posting_text"]
    assert "with the job text you pasted" in job["history"]


def test_a_page_without_the_job_text_builds_nothing(secrets, candidate, fake_llm, monkeypatch):
    monkeypatch.setattr(fromlink, "read", lambda ctx, key, listing, s: Posting(
        source=listing.source, url=listing.url, title="Engineer", company="Acme", location="", text="Loading..."))
    st = _run({"url": "https://jobs.acme.example/1"}).status()
    assert st["last_status"] == "error" and "without the job's text" in st["last_result"]
    assert st["result_job"] is None and db.list_jobs() == [] and fake_llm.requests == []


def test_a_page_that_doesnt_name_the_company_asks_you_to(secrets, candidate, fake_llm, monkeypatch):
    monkeypatch.setattr(fromlink, "read", lambda ctx, key, listing, s: Posting(
        source=listing.source, url=listing.url, title="Engineer", company="", location="", text="x" * 200))
    st = _run({"url": "https://jobs.acme.example/1"}).status()
    assert st["last_status"] == "error" and "Couldn't tell the company" in st["last_result"]


def test_what_you_type_corrects_the_page(secrets, candidate, fake_llm, monkeypatch):
    monkeypatch.setattr(fromlink, "read", lambda ctx, key, listing, s: Posting(
        source=listing.source, url=listing.url, title="Careers", company="Acme Careers Portal", location="",
        text="Build payment APIs in Python for 400 merchants. " * 4))
    st = _run({"url": "https://jobs.acme.example/1", "company": "Acme Payments", "title": "Backend Engineer"}).status()
    job = db.get_job(st["result_job"])
    assert (job["company"], job["role"]) == ("Acme Payments", "Backend Engineer")


def test_link_needs_no_search_keywords_but_does_need_a_profile(secrets, fake_llm):
    st = _run({"url": "https://jobs.acme.example/1"}).status()
    assert st["last_status"] == "error" and "build or write your profile" in st["last_result"]


# ── the Hunt page ─────────────────────────────────────────────────────

@pytest.fixture
def client(data_dir):
    with TestClient(create_app(8765), base_url="http://127.0.0.1:8765") as c:
        yield c


def test_hunt_page_has_the_link_form(client, secrets, candidate):
    page = client.get("/hunt").text
    assert 'action="/hunt/link"' in page and 'id="linkBtn"' in page
    assert "Before you can build from a link" not in page


def test_hunt_page_says_what_a_link_still_needs(client):
    page = client.get("/hunt").text
    assert "Before you can build from a link" in page and "Add your AI key" in page


@pytest.mark.parametrize("form, err", [
    ({"url": ""}, "Paste the job"),
    ({"url": "not a link"}, "isn't a web link"),
    ({"url": "https://jobs.acme.example/1", "text": "the job", "company": "Acme"}, "also type the company and the job title"),
])
def test_link_form_checks_what_you_typed(client, secrets, candidate, form, err, monkeypatch):
    monkeypatch.setattr(hunt.runner, "start", lambda *a, **k: pytest.fail("started"))
    r = client.post("/hunt/link", data=form, headers=SAME_ORIGIN, follow_redirects=False)
    assert r.status_code == 303 and "err=" in r.headers["location"]
    assert err.replace(" ", "%20").replace("'", "%27") in r.headers["location"]


def test_link_form_starts_the_task(client, secrets, candidate, monkeypatch):
    started = []
    monkeypatch.setattr(hunt.runner, "start", lambda kind, params=None: started.append((kind, params)) or 1)
    r = client.post("/hunt/link", data={"url": "https://sg.jobstreet.com/job/81234567"}, headers=SAME_ORIGIN,
                    follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/hunt?msg=")
    assert started == [("link", {"url": "https://sg.jobstreet.com/job/81234567", "text": "", "company": "", "title": ""})]


def test_link_form_refuses_a_post_from_another_site(client, secrets, candidate):
    r = client.post("/hunt/link", data={"url": "https://sg.jobstreet.com/job/1"},
                    headers={"origin": "http://evil.example"}, follow_redirects=False)
    assert r.status_code == 403
