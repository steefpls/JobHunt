"""Tests for all 20 expanded job sources, SITE_REGISTRY, fromlink recognition, and Preferences source routes."""
from __future__ import annotations

import json
from types import SimpleNamespace

from fastapi.testclient import TestClient

from jobhunt import company, extra_sites, fromlink, settings as settings_mod, sites
from jobhunt.web.app import create_app

ORIGIN = {"origin": "http://testserver"}


class StubCtx:
    def __init__(self, json_map=None, text_map=None, html_map=None, ub_map=None):
        self.json_map = json_map or {}
        self.text_map = text_map or {}
        self.html_map = html_map or {}
        self.ub_map = ub_map or {}
        self.browser = object() if html_map else None
        self.judged = []

    def get_json(self, url, method="GET", body=None, pace=True, goal=None, page_url=None):
        for pat, val in self.json_map.items():
            if pat in url:
                return val
        raise AssertionError(f"Unexpected get_json: {url}")

    def get_text(self, url, pace=True):
        for pat, val in self.text_map.items():
            if pat in url:
                return val
        raise AssertionError(f"Unexpected get_text: {url}")

    def get_html(self, url, tab=None, isolated=False, allow=None):
        if allow is not None and not allow(url):
            raise PermissionError(url)
        for pat, val in self.html_map.items():
            if pat in url:
                return val
        raise AssertionError(f"Unexpected get_html: {url}")

    def unbrowse_do(self, goal, url="", inputs=None, fields=None, browser=None):
        for pat, val in self.ub_map.items():
            if pat in url or pat in goal:
                return val
        return {"ok": False, "how": "offline", "data": None}

    def unbrowse_judge_wrong(self, route_id, url, why):
        self.judged.append((route_id, url, why))
        return True


def test_registry_covers_all_25_sources():
    assert len(sites.SITE_REGISTRY) == 25
    assert set(sites.SITE_REGISTRY) == set(settings_mod.SITES) == set(sites.SITE_STATUS)
    grouped = [k for _, ks in settings_mod.SITE_GROUPS for k in ks]
    assert set(grouped) == set(sites.SITE_REGISTRY)


def test_glints_parses_next_data_initial_jobs():
    nd = {
        "props": {"pageProps": {"initialJobs": {"jobsInPage": [{
            "id": "845d7ba4-0deb-4db4-9fe9-ef30076931b0",
            "title": "Full Stack Developer",
            "company": {"name": "Kopi Labs"},
            "city": {"name": "Central"},
            "country": {"name": "Singapore"},
            "salaries": [{"minAmount": 7000, "maxAmount": 10000, "CurrencyCode": "SGD", "salaryType": "MONTHLY"}],
            "workArrangementOption": "HYBRID",
            "type": "FULL_TIME",
            "skills": [{"skill": {"name": "Python"}}],
            "createdAt": "2026-12-01T00:00:00Z",
        }]}}}
    }
    html = f'<html><script id="__NEXT_DATA__" type="application/json">{json.dumps(nd)}</script></html>'
    ctx = StubCtx(text_map={"glints.com": html})
    rows = extra_sites.GlintsSite().search(ctx, "python", "Singapore", 0)
    assert len(rows) == 1
    assert rows[0].company == "Kopi Labs" and rows[0].salary_max_monthly == 10000.0
    assert "845d7ba4-0deb-4db4-9fe9-ef30076931b0" in rows[0].url


def test_unbrowse_board_judges_empty_route_wrong_and_falls_back_to_html():
    ld = {
        "@context": "https://schema.org", "@type": "JobPosting",
        "title": "Senior Rust Engineer",
        "url": "https://www.nodeflair.com/jobs/99123",
        "hiringOrganization": {"name": "Merlion Tech"},
        "datePosted": "2026-12-05",
    }
    html = f'<html><script type="application/ld+json">{json.dumps(ld)}</script></html>'
    ctx = StubCtx(
        ub_map={"nodeflair.com": {"ok": True, "how": "called", "route_id": "rt-bad", "data": {"items": []}}},
        html_map={"nodeflair.com": html},
    )
    rows = extra_sites.NodeFlairSite().search(ctx, "rust", "Singapore", 0)
    assert len(rows) == 1 and rows[0].title == "Senior Rust Engineer" and rows[0].company == "Merlion Tech"
    assert ctx.judged and ctx.judged[0][0] == "rt-bad"


def test_structured_remote_and_hn_feeds():
    desc = "<p>" + ("Great remote engineering role building APIs and cloud infrastructure. " * 4) + "</p>"
    ctx = StubCtx(
        json_map={
            "remotive.com": {"jobs": [{"id": 1, "url": "https://remotive.com/r/1", "title": "Python Engineer",
                                       "company_name": "Acme", "candidate_required_location": "Worldwide",
                                       "salary": "$140k", "tags": ["python"], "description": desc,
                                       "publication_date": "2026-12-01"}]},
            "remoteok.com": [{"legal": "notice"}, {"id": "2", "url": "https://remoteok.com/l/2", "position": "Python Engineer",
                                                    "company": "Beta", "location": "Remote", "tags": ["python"],
                                                    "salary_min": 120000, "salary_max": 160000, "epoch": 1796500000,
                                                    "description": desc}],
            "himalayas.app": {"jobs": [{"guid": "https://himalayas.app/j/3", "title": "Python Engineer",
                                        "companyName": "Gamma", "categories": ["python"], "description": desc,
                                        "pubDate": 1796500000}]},
            "jobicy.com": {"jobs": [{"id": 4, "url": "https://jobicy.com/jobs/4", "jobTitle": "Python &amp; Go Engineer",
                                     "companyName": "Delta", "jobGeo": "APAC", "jobDescription": desc,
                                     "pubDate": "2026-12-02"}]},
            "arbeitnow.com": {"data": [{"slug": "p5", "url": "https://www.arbeitnow.com/view/p5", "title": "Python Engineer",
                                        "company_name": "Epsilon", "location": "Berlin", "remote": True,
                                        "tags": ["python"], "description": desc, "created_at": 1796500000}]},
            "search_by_date": {"hits": [{"objectID": "50716606", "title": "Ask HN: Who is hiring? (December 2026)"}]},
            "story_50716606": {"hits": [
                {"objectID": "50716900", "parent_id": 50716606, "created_at_i": 1796500000,
                 "comment_text": 'Braid | Backend Python Engineer | REMOTE | $150k | <a href="https://braid.example/jobs">Apply</a><p>' + ('Details about role. ' * 8) + '</p>'},
                {"objectID": "50716901", "parent_id": 50716900, "created_at_i": 1796500010,
                 "comment_text": "Reply comment should be skipped even though long " * 5},
            ]},
        },
        text_map={
            "weworkremotely.com": f"""<?xml version="1.0"?><rss><channel><item>
                <title>Zeta Corp: Senior Python Engineer</title>
                <link>https://weworkremotely.com/remote-jobs/zeta-python</link>
                <region>Anywhere in the World</region>
                <skills>Python, SQL</skills>
                <description><![CDATA[{desc}]]></description>
                <pubDate>Tue, 01 Dec 2026 00:00:00 +0000</pubDate>
            </item></channel></rss>""",
        },
    )
    for cls in (extra_sites.RemotiveSite, extra_sites.RemoteOKSite, extra_sites.HimalayasSite,
                extra_sites.JobicySite, extra_sites.WeWorkRemotelySite, extra_sites.ArbeitnowSite,
                extra_sites.HNHiringSite):
        site = cls()
        rows = site.search(ctx, "python", "", 0)
        assert len(rows) == 1, f"{cls.key} expected 1 row, got {rows}"
        posting = site.fetch(ctx, rows[0])
        assert len(posting.text) >= 80 and posting.company and posting.title


def test_ats_boards_greenhouse_lever_ashby_and_custom(monkeypatch):
    monkeypatch.setattr(company, "public_address", lambda u: "93.184.216.34" if "example" in u else "")
    body = "Build high-throughput distributed systems in Python and Go with global scale. " * 4
    ctx = StubCtx(
        json_map={
            "boards-api.greenhouse.io/v1/boards/acme/jobs": {"jobs": [{
                "id": 10, "title": "Platform Engineer", "company_name": "Acme",
                "absolute_url": "https://boards.greenhouse.io/acme/jobs/10",
                "location": {"name": "Singapore"}, "content": f"&lt;p&gt;{body}&lt;/p&gt;",
            }]},
            "api.lever.co/v0/postings/beta": [{
                "id": "uuid-1", "text": "Platform Engineer", "hostedUrl": "https://jobs.lever.co/beta/uuid-1",
                "applyUrl": "https://jobs.lever.co/beta/uuid-1/apply",
                "categories": {"location": "Singapore", "team": "Core"}, "descriptionPlain": body,
            }],
            "api.ashbyhq.com/posting-api/job-board/gamma": {"jobs": [{
                "id": "a1", "title": "Platform Engineer", "jobUrl": "https://jobs.ashbyhq.com/gamma/a1",
                "location": "Remote", "isListed": True, "descriptionPlain": body,
            }]},
        },
        ub_map={
            "custom.example": {"ok": True, "how": "learned", "data": {"jobs": [
                {"title": "Platform Engineer", "company": "CustomCo", "url": "/jobs/42", "description": body}
            ]}},
        },
    )
    assert len(extra_sites.GreenhouseSite(["acme"]).search(ctx, "platform", "", 0)) == 1
    assert len(extra_sites.LeverSite(["beta"]).search(ctx, "platform", "", 0)) == 1
    assert len(extra_sites.AshbySite(["gamma"]).search(ctx, "platform", "", 0)) == 1

    custom = extra_sites.UnbrowseCustomSite([
        {"name": "LocalTrap", "url": "http://127.0.0.1:8765/settings?q={query}", "enabled": True},
        {"name": "CustomBoard", "url": "https://custom.example/jobs?q={query}", "enabled": True},
    ])
    assert custom.search(ctx, "platform", "", 0) == []  # SSRF blocked
    c_rows = custom.search(ctx, "platform", "", 1)
    assert len(c_rows) == 1 and c_rows[0].url == "https://custom.example/jobs/42"


def test_fromlink_recognises_new_sources_and_scope_routes():
    s = settings_mod.DEFAULTS
    assert fromlink.recognise("https://boards.greenhouse.io/stripe/jobs/123456", s)[0] == "greenhouse"
    assert fromlink.recognise("https://jobs.lever.co/palantir/11111111-2222-3333-4444-555555555555", s)[0] == "lever"
    assert fromlink.recognise("https://jobs.ashbyhq.com/linear/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", s)[0] == "ashby"
    assert fromlink.recognise("https://news.ycombinator.com/item?id=50716900", s)[0] == "hn_hiring"
    assert fromlink.recognise("https://glints.com/sg/opportunities/jobs/dev/123", s)[0] == "glints"
    assert fromlink.recognise("https://www.nodeflair.com/jobs/12345", s)[0] == "nodeflair"
    assert fromlink.recognise("https://wellfound.com/jobs/999", s)[0] == "wellfound"
    assert fromlink.recognise("https://remotive.com/remote-jobs/software-dev/x-1", s)[0] == "remotive"

    assert sites.applied_on("glints", "https://glints.com/sg/opportunities/jobs/dev/123") == "glints"
    assert sites.applied_on("greenhouse", "https://boards.greenhouse.io/stripe/jobs/123") == "company"

    client = TestClient(create_app())
    r = client.post("/scope/sources", data={"greenhouse": "stripe\nanthropic", "lever": "palantir", "ashby": "linear"},
                    headers=ORIGIN, follow_redirects=True)
    assert r.status_code == 200 and settings_mod.load()["ats"]["greenhouse"] == ["stripe", "anthropic"]
    r2 = client.post("/scope/sources/custom/add", data={"name": "MyBoard", "url": "https://jobs.acme.com/?q={query}"},
                     headers=ORIGIN, follow_redirects=True)
    assert "Added custom job board" in r2.text
    assert len(settings_mod.load()["custom_sources"]) == 1
    # Loopback custom URL refused
    r3 = client.post("/scope/sources/custom/add", data={"name": "Bad", "url": "http://127.0.0.1:8765/"},
                     headers=ORIGIN, follow_redirects=True)
    assert "ordinary public websites" in r3.text
    r4 = client.post("/scope/sources/custom/delete", data={"index": "0"}, headers=ORIGIN, follow_redirects=True)
    assert r4.status_code == 200 and settings_mod.load()["custom_sources"] == []
