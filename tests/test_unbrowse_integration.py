"""Behavioral & security tests for native Unbrowse integration across JobHunt."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

import pytest

from jobhunt import (
    adcheck,
    applyagent,
    db,
    fromlink,
    login_check,
    prompts,
    secrets_store,
    settings as settings_mod,
    sites,
    statuscheck,
    unbrowse_browser,
    unbrowse_client,
    vault,
)
from jobhunt.llm import LLMResponse, ToolCall


# ── Fake SDK node / owner objects ─────────────────────────────────────

class FakeNode:
    def __init__(self, do_reply=None, logins=None, owner_mode="can_open"):
        self.do_reply = do_reply
        self._logins = logins or []
        self.owner_mode = owner_mode
        self.do_calls = []
        self.judged = []
        self.challenge_called = False
        self.closed = False

    def whoami(self):
        return SimpleNamespace(agent="JobHunt", address="0xabc", node="local", browser="present", owner=self.owner_mode)

    def do(self, goal, url=None, inputs=None, browser=None, fields=None, wait_ms=None):
        self.do_calls.append({"goal": goal, "url": url, "inputs": inputs, "browser": browser, "fields": fields})
        if callable(self.do_reply):
            return self.do_reply(goal, url, inputs, browser)
        return self.do_reply or SimpleNamespace(
            how="called",
            route=SimpleNamespace(id="rt-1", what=goal),
            result=SimpleNamespace(ok=True, ms=37, data={"jobs": [{"title": "Engineer", "url": "https://example.com/jobs/1"}]},
                                   error=None, retry=None, possible_commit=False, fields=None),
        )

    def do_pages(self, goal, pages, inputs=None, browser=None, fields=None, wait_ms=None):
        return SimpleNamespace(
            ms=55,
            count={"called": len(pages)},
            still_working=False,
            pages=[SimpleNamespace(url=p if isinstance(p, str) else p["url"], how="called", ms=20, ok=True,
                                   route_id="rt-1", data={"title": "Role"}, error=None, why=None) for p in pages],
        )

    def call(self, route_id, inputs=None, fields=None, browser=None):
        return SimpleNamespace(ok=True, ms=19, data={"ok": True}, error=None, retry=None, possible_commit=False)

    def judge(self, route_id, verdict, url=None, why=None, what=None, fields=None, writes=None):
        self.judged.append((route_id, verdict, url, why))
        return SimpleNamespace(next="relearn")

    def logins(self):
        return list(self._logins)

    def challenge(self, *a, **kw):
        self.challenge_called = True
        raise AssertionError("JobHunt must NEVER auto-solve CAPTCHAs via challenge()")

    def close(self):
        self.closed = True


class FakeOwner:
    def __init__(self, vault_rows=None, sessions=None):
        self.vault_rows = list(vault_rows or [])
        self._sessions = list(sessions or [])
        self.reveal_called = False

    def vault_list(self):
        return list(self.vault_rows)

    def vault_reveal(self, site, account):
        self.reveal_called = True
        raise AssertionError("vault_reveal must NEVER be invoked")

    def sessions(self):
        return list(self._sessions)

    def routes(self):
        return [{"id": "rt-1", "site": "example.com", "what": "search"}]

    def passkeys(self):
        return {"on": True, "never": [], "passkeys": []}

    def agent_create(self, name, cap_usdc, days):
        assert cap_usdc == 0.0, "JobHunt must provision zero-spend default agent keys"
        return {"name": name, "token": "unb_provisioned_secret_token_xyz123"}


# ── Runtime security & telemetry ──────────────────────────────────────

def test_runtime_blocks_vault_reveal_and_remote_node_url():
    owner = FakeOwner()
    rt = unbrowse_client.UnbrowseRuntime(settings_mod.DEFAULTS, owner_client=owner, allow_cli_token=False)
    with pytest.raises(PermissionError):
        rt.owner_command("vault_reveal", site="linkedin.com", account="alice@example.com")
    assert not owner.reveal_called

    assert unbrowse_client.normalise_node_url("http://127.0.0.1:7788/") == "http://127.0.0.1:7788"
    assert unbrowse_client.normalise_node_url("http://localhost:9000") == "http://localhost:9000"
    with pytest.raises(ValueError):
        unbrowse_client.normalise_node_url("https://evil.example:7788")


def test_connect_agent_stores_token_in_keyring_and_redacts():
    owner = FakeOwner()
    rt = unbrowse_client.UnbrowseRuntime(settings_mod.DEFAULTS, owner_client=owner, allow_cli_token=False)
    res = rt.connect_agent("JobHunt")
    assert res == {"connected": True, "name": "JobHunt"}
    assert "token" not in res
    saved = secrets_store.get_secret(secrets_store.UNBROWSE_AGENT_TOKEN_KEY)
    assert saved == "unb_provisioned_secret_token_xyz123"
    red = secrets_store.Redactor.from_store(settings_mod.DEFAULTS)
    assert saved not in red(f"Authorization: {saved}")


def test_runtime_do_do_pages_and_stats():
    node = FakeNode()
    rt = unbrowse_client.UnbrowseRuntime(settings_mod.DEFAULTS, node_client=node, allow_cli_token=False)
    r = rt.do("search jobs", url="https://example.com/jobs?q=python")
    assert r["ok"] is True and r["how"] == "called" and r["ms"] == 37
    bp = rt.do_pages("read jobs", ["https://example.com/j/1", "https://example.com/j/2"])
    assert bp["ok"] is True and len(bp["pages"]) == 2
    assert rt.stats["called"] == 3 and rt.stats["total_ms"] == 77


def test_site_context_skips_unbrowse_for_localhost_demo():
    node = FakeNode()
    rt = unbrowse_client.UnbrowseRuntime(settings_mod.DEFAULTS, node_client=node, allow_cli_token=False)
    ctx = sites.SiteContext(pacing={"min_delay_s": 0, "max_delay_s": 0}, unbrowse_runtime=rt)
    out = ctx.unbrowse_do("read demo", url="http://127.0.0.1:8765/demo/search")
    assert out["ok"] is False and out["how"] == "local"
    assert node.do_calls == []


# ── Upload staging confinement ────────────────────────────────────────

def test_stage_upload_file_confines_names_and_cleans_up(tmp_path, monkeypatch):
    upload_root = tmp_path / "node_files"
    monkeypatch.setenv("AGENT_BROWSER_FILE_ROOT", str(upload_root))
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    (job_dir / "resume.pdf").write_bytes(b"%PDF-1.4 hello")
    (job_dir / "secret.txt").write_text("top secret")

    with unbrowse_browser.stage_upload_file(job_dir, "resume.pdf") as staged:
        assert staged.is_file()
        assert staged.read_bytes() == b"%PDF-1.4 hello"
        assert str(staged).startswith(str(upload_root / "jobhunt"))
    assert not staged.exists(), "staged upload file must be deleted immediately after use"

    for bad in ("secret.txt", "../resume.pdf", "match_report.md", "posting.pdf"):
        with pytest.raises(ValueError):
            with unbrowse_browser.stage_upload_file(job_dir, bad):
                pass


def test_parse_snapshot_elements_handles_eval_locked_page():
    snap = '''
    - textbox "Email address" [ref=@e1] required
    - textbox "Password" [ref=@e2] required
    - textbox "6-digit code" [ref=@e3]
    - checkbox "Remember me" [ref=@e4] unchecked
    - button "Sign in" [ref=@e5]
    '''
    els = unbrowse_browser.parse_snapshot_elements(snap)
    by_ref = {e["ref"]: e for e in els}
    assert by_ref["@e1"]["kind"] == "email"
    assert by_ref["@e2"]["kind"] == "password"
    assert by_ref["@e4"]["checked"] is False
    assert by_ref["@e5"]["kind"] == "button"


def test_load_html_via_unbrowse_enforces_ssrf_before_and_after_redirect():
    class RedirectBrowser:
        def __init__(self, target):
            self.target = target
            self.closed = False

        def open(self, url, goal=None):
            return SimpleNamespace(output="ok")

        def wait(self, **kw):
            return SimpleNamespace(output="ok")

        def get(self, what):
            if what == "url":
                return SimpleNamespace(output=self.target)
            return SimpleNamespace(output="<html><body>hi</body></html>")

        def close(self):
            self.closed = True

    rb = RedirectBrowser("http://127.0.0.1:8765/settings")
    fake_rt = SimpleNamespace(browser=lambda **kw: rb)
    with pytest.raises(PermissionError):
        unbrowse_browser.load_html_via_unbrowse(fake_rt, "http://127.0.0.1:8765/settings", allow=lambda u: "127.0.0.1" not in u)
    with pytest.raises(PermissionError):
        unbrowse_browser.load_html_via_unbrowse(fake_rt, "https://company.example/", allow=lambda u: "127.0.0.1" not in u)
    assert rb.closed


# ── ApplyAgent + UnbrowseApplyDriver + Vault integration ──────────────

class ScriptedLLM:
    def __init__(self, turns):
        self.turns = list(turns)
        self.prompts = []

    def chat(self, *, stage, system, user, tools=None, max_tokens=1200, job_id=None):
        self.prompts.append(user)
        calls = self.turns.pop(0) if self.turns else [ToolCall("c0", "finish", {"status": "needs_you", "summary": "done"})]
        return LLMResponse(text="", tool_calls=calls, model="fake", tokens_in=10, tokens_out=10, cost=0.0, seconds=0.01)


class FakeApplyDriver:
    def __init__(self, url="https://boards.greenhouse.io/acme/jobs/1", title="Apply at Acme",
                 elements=None, text="Sign in to apply", owner_outcome="done"):
        self.url = url
        self._title = title
        self.elements = list(elements or [
            {"ref": "e1", "selector": '[data-jh-ref="e1"]', "kind": "email", "label": "Email", "group": "", "name": "email"},
            {"ref": "e2", "selector": '[data-jh-ref="e2"]', "kind": "password", "label": "Password", "group": "", "name": "password"},
            {"ref": "e3", "selector": '[data-jh-ref="e3"]', "kind": "text", "label": "2FA code", "group": "", "name": "totp"},
            {"ref": "e4", "selector": '[data-jh-ref="e4"]', "kind": "file", "label": "Resume", "group": "", "name": "resume"},
            {"ref": "e5", "selector": '[data-jh-ref="e5"]', "kind": "button", "label": "Submit application", "group": "", "name": "submit"},
        ])
        self._text = text
        self.owner_outcome = owner_outcome
        self.vault_fills = []
        self.text_fills = []
        self.uploads = []
        self.owner_asks = []
        self.last_needs_owner = False
        self.last_owner_hint = ""
        self.learned_routes = []
        self.submit_text = "Thank you for applying to Acme!"

    def open(self, url):
        self.url = url

    def current_url(self):
        return self.url

    def title(self):
        return self._title

    def wait_ms(self, ms):
        pass

    def wait_settle(self):
        pass

    def page_text(self):
        return self._text

    def scan(self, js):
        return {"elements": self.elements, "text": self._text, "alerts": [], "title": self._title, "url": self.url, "mode": "dom"}

    def click(self, target):
        if target == '[data-jh-ref="e5"]':
            self._text = self.submit_text

    def fill(self, target, text):
        self.text_fills.append((target, text))

    def fill_vault_ref(self, target, vault_ref):
        self.vault_fills.append((target, vault_ref))

    def select(self, target, opt):
        pass

    def set_checked(self, target, checked):
        pass

    def upload(self, target, folder, fname):
        self.uploads.append((target, fname))

    def ask_owner(self, why, timeout_s=300):
        self.owner_asks.append(why)
        if self.owner_outcome == "done":
            self._title = "Apply at Acme"
        return self.owner_outcome

    def screenshot_png(self):
        return None

    def close(self):
        pass


def test_apply_agent_unbrowse_vault_2fa_upload_and_confirm(tmp_path):
    folder = tmp_path / "pkg"
    folder.mkdir()
    (folder / "resume.pdf").write_bytes(b"%PDF-1.4")

    owner = FakeOwner(vault_rows=[
        {"site": "greenhouse.io", "account": "alice@example.com", "kind": "stored", "code": True, "counter": 0, "created": 1},
        {"site": "otherbank.com", "account": "alice@example.com", "kind": "stored", "code": False, "counter": 0, "created": 1},
    ])
    node = FakeNode()
    rt = unbrowse_client.UnbrowseRuntime(settings_mod.DEFAULTS, node_client=node, owner_client=owner, allow_cli_token=False)
    vm = vault.VaultManager(rt, settings_mod.DEFAULTS)
    drv = FakeApplyDriver()
    s = {**settings_mod.DEFAULTS, "pacing": {**settings_mod.DEFAULTS["pacing"], "action_delay_s": 0}}
    llm = ScriptedLLM([
        [
            # Attempt cross-site vault fill first: must be REFUSED
            ToolCall("c1", "type_secret", {"element": "e2", "login": "vault:otherbank.com:alice@example.com", "field": "password"}),
            # Attempt new_password while allow_register=False: must be REFUSED
            ToolCall("c2", "type_secret", {"element": "e2", "login": "vault:new:greenhouse.io:alice@example.com", "field": "new_password"}),
            # Legitimate same-site vault login + TOTP 2FA code + resume upload + submit
            ToolCall("c3", "type_secret", {"element": "e1", "login": "vault:greenhouse.io:alice@example.com", "field": "username"}),
            ToolCall("c4", "type_secret", {"element": "e2", "login": "vault:greenhouse.io:alice@example.com", "field": "password"}),
            ToolCall("c5", "type_secret", {"element": "e3", "login": "vault:greenhouse.io:alice@example.com", "field": "code"}),
            ToolCall("c6", "upload_file", {"element": "e4", "file": "resume"}),
            ToolCall("c7", "click", {"element": "e5"}),
        ],
        [
            ToolCall("c8", "finish", {"status": "submitted", "summary": "Applied!", "confirmation_text": "Thank you for applying to Acme!"}),
        ],
    ])
    agent = applyagent.ApplyAgent(
        browser=None, llm=llm, settings=s, contact={"name": "Alice", "email": "alice@example.com"},
        profile_text="Engineer", job={"company": "Acme", "role": "Engineer"}, folder=folder,
        vault_manager=vm, unbrowse_runtime=rt, driver=drv,
    )
    res = agent.run("https://boards.greenhouse.io/acme/jobs/1")
    assert res.status == "submitted", res
    assert not owner.reveal_called
    assert not node.challenge_called
    # Prompt contains ONLY greenhouse.io vault ref — NOT otherbank.com!
    assert "vault:greenhouse.io:alice@example.com" in llm.prompts[0]
    assert "otherbank.com" not in llm.prompts[0]
    # Only the authorized same-site password and TOTP refs reached the driver
    assert drv.vault_fills == [
        ('[data-jh-ref="e2"]', "vault:greenhouse.io:alice@example.com"),
        ('[data-jh-ref="e3"]', "vault:code:greenhouse.io:alice@example.com"),
    ]
    assert drv.uploads == [('[data-jh-ref="e4"]', "resume.pdf")]
    assert any("REFUSED" in ln and "not allowed" in ln for ln in res.log)
    assert any("REFUSED" in ln and "turned off" in ln for ln in res.log)


def test_apply_agent_unbrowse_hands_captcha_to_owner_never_solves(tmp_path):
    node = FakeNode(owner_mode="can_open")
    rt = unbrowse_client.UnbrowseRuntime(settings_mod.DEFAULTS, node_client=node, allow_cli_token=False)
    drv = FakeApplyDriver(title="Just a moment...", owner_outcome="declined")
    llm = ScriptedLLM([])
    agent = applyagent.ApplyAgent(
        browser=None, llm=llm, settings=settings_mod.DEFAULTS,
        contact={"name": "Alice", "email": "alice@example.com"},
        profile_text="Engineer", job={"company": "Acme", "role": "Engineer"},
        folder=tmp_path, unbrowse_runtime=rt, driver=drv,
    )
    res = agent.run("https://boards.greenhouse.io/acme/jobs/1")
    assert res.status == "needs_you" and res.kind == "verify"
    assert len(drv.owner_asks) == 1
    assert not node.challenge_called


def test_apply_agent_unbrowse_confirmation_anti_spoofing(tmp_path):
    node = FakeNode()
    rt = unbrowse_client.UnbrowseRuntime(settings_mod.DEFAULTS, node_client=node, allow_cli_token=False)
    drv = FakeApplyDriver(text="Thank you for applying already printed on the form before submit")
    llm = ScriptedLLM([[
        ToolCall("c1", "finish", {"status": "submitted", "summary": "done", "confirmation_text": "Thank you for applying"}),
    ]])
    agent = applyagent.ApplyAgent(
        browser=None, llm=llm, settings=settings_mod.DEFAULTS,
        contact={"name": "Alice", "email": "alice@example.com"},
        profile_text="Engineer", job={"company": "Acme", "role": "Engineer"},
        folder=tmp_path, unbrowse_runtime=rt, driver=drv,
    )
    res = agent.run("https://boards.greenhouse.io/acme/jobs/1")
    assert res.status == "needs_you" and res.kind == "unconfirmed"


def test_playwright_fallback_refuses_vault_ref_without_reveal(tmp_path):
    agent = applyagent.ApplyAgent(
        browser=None, llm=None, settings=settings_mod.DEFAULTS,
        contact={}, profile_text="", job={}, folder=tmp_path,
    )
    with pytest.raises(applyagent.ToolError, match="require Unbrowse"):
        agent._type_secret({"element": "e1", "login": "vault:greenhouse.io:alice@example.com", "field": "password"})


# ── Cross-surface Unbrowse hooks (fromlink, statuscheck, adcheck, login_check) ──

def test_fromlink_uses_unbrowse_do_for_arbitrary_careers_url(monkeypatch):
    from jobhunt import company
    monkeypatch.setattr(company, "public_address", lambda u: "93.184.216.34")
    node = FakeNode(do_reply=SimpleNamespace(
        how="learned",
        route=SimpleNamespace(id="rt-career", what="read job"),
        result=SimpleNamespace(
            ok=True, ms=120, error=None, retry=None, possible_commit=False, fields=None,
            data={"title": "Staff Backend Engineer", "company": "Acme Corp", "location": "Singapore",
                  "description": "<p>" + ("Build reliable distributed systems in Python and Rust. " * 6) + "</p>"},
        ),
    ))
    rt = unbrowse_client.UnbrowseRuntime(settings_mod.DEFAULTS, node_client=node, allow_cli_token=False)
    ctx = sites.SiteContext(browser=None, pacing={"min_delay_s": 0, "max_delay_s": 0}, unbrowse_runtime=rt)
    key, listing = fromlink.recognise("https://careers.acme.example/openings/staff-backend", settings_mod.DEFAULTS)
    assert key == ""
    posting = fromlink.read(ctx, key, listing, settings_mod.DEFAULTS)
    assert posting.title == "Staff Backend Engineer" and posting.company == "Acme Corp"
    assert len(posting.text) >= 120


def test_statuscheck_reads_applied_list_via_unbrowse_route():
    node = FakeNode(do_reply=SimpleNamespace(
        how="called",
        route=SimpleNamespace(id="rt-applied", what="applied jobs"),
        result=SimpleNamespace(
            ok=True, ms=45, error=None, retry=None, possible_commit=False, fields=None,
            data={"applications": [
                {"jobKey": "0123456789abcde0", "title": "Backend Engineer", "company": "Acme", "status": "Not selected by employer"},
                {"jobKey": "fedcba9876543210", "title": "Platform Engineer", "company": "Beta", "status": "Application viewed"},
            ]},
        ),
    ))
    rt = unbrowse_client.UnbrowseRuntime(settings_mod.DEFAULTS, node_client=node, allow_cli_token=False)
    fake_browser = SimpleNamespace(unbrowse=rt)
    jobs = [
        {"id": 1, "url": "https://sg.indeed.com/viewjob?jk=0123456789abcde0", "apply_url": "", "role": "Backend Engineer", "company": "Acme"},
        {"id": 2, "url": "https://sg.indeed.com/viewjob?jk=fedcba9876543210", "apply_url": "", "role": "Platform Engineer", "company": "Beta"},
    ]
    res, said = statuscheck.check_site(fake_browser, "indeed", jobs)
    assert res["state"] == "ok" and res["found"] == 2 and res["moved"] == 1
    assert [s["job"]["id"] for s in said] == [1]


def test_adcheck_quick_greenhouse_and_lever(monkeypatch):
    jid_gh = db.add_job(source="greenhouse", url="https://boards.greenhouse.io/stripe/jobs/12345",
                        company="Stripe", role="Engineer", folder="s1")
    jid_lv = db.add_job(source="lever", url="https://jobs.lever.co/palantir/11111111-2222-3333-4444-555555555555",
                        company="Palantir", role="Engineer", folder="p1")

    def fake_get(url, timeout=15):
        if "greenhouse" in url:
            return SimpleNamespace(status_code=404, text="not found")
        return SimpleNamespace(status_code=200, text="{}")

    monkeypatch.setattr(adcheck, "http_get", fake_get)
    r_gh = adcheck.check_quick(db.get_job(jid_gh))
    r_lv = adcheck.check_quick(db.get_job(jid_lv))
    assert r_gh["state"] == "closed"
    assert r_lv["state"] == "open"


def test_login_check_detects_unbrowse_sessions_and_vault():
    owner = FakeOwner(
        vault_rows=[{"site": "glints.com", "account": "alice@example.com", "kind": "stored", "code": False}],
        sessions=[{"host": "www.linkedin.com", "cookies": 9, "updated": 1796600000}],
    )
    rt = unbrowse_client.UnbrowseRuntime(settings_mod.DEFAULTS, owner_client=owner, allow_cli_token=False)
    res = login_check.check_unbrowse_sessions(["linkedin", "glints"], runtime=rt)
    assert res["linkedin"]["state"] == "in" and res["linkedin"]["via"] == "unbrowse"
    assert res["glints"]["state"] == "out" and "vault" in res["glints"]["detail"]
