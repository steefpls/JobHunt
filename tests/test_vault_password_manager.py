"""Tests for Unbrowse encrypted password manager vault wiring, fail-closed domain scoping, and UI routes."""
from __future__ import annotations

from fastapi.testclient import TestClient
import pytest

from jobhunt import secrets_store, settings as settings_mod, unbrowse_client, vault
from jobhunt.web.app import create_app

ORIGIN = {"origin": "http://testserver"}
SENTINEL = "UltraSecretVaultPw!9981"
TOTP_SECRET = "JBSWY3DPEHPK3PXP"


class FakeVaultRuntime:
    def __init__(self, initial=None, keychain=None):
        self.rows = list(initial or [])
        self.keychain = list(keychain or [])
        self.sessions_list = [{"host": "linkedin.com", "cookies": 11, "updated": 1796600000}]
        self.pk = {"on": True, "never": [], "passkeys": []}
        self.enabled = True
        self.last_csv = ""

    def is_reachable(self, **kw):
        return True

    def status(self):
        return {
            "enabled": True, "sdk_available": True, "node_url": "http://127.0.0.1:7788",
            "node_reachable": True, "owner_available": True, "agent_connected": True,
            "agent_name": "JobHunt", "saved_token": False, "browser": "present",
            "owner_mode": "can_open", "routes_count": 3, "error": "",
        }

    def owner_command(self, name, **kw):
        if name == "vault_list":
            return list(self.rows)
        if name == "vault_add":
            row = {"site": kw["site"], "account": kw["account"], "kind": kw["kind"],
                   "counter": 0, "created": 100, "code": False, "derivation": 1,
                   # Simulate buggy upstream returning a secret key to verify defensive scrubbing!
                   "password": kw.get("password", "")}
            self.rows = [r for r in self.rows if not (r["site"] == row["site"] and r["account"] == row["account"])] + [row]
            return row
        if name == "vault_code":
            for r in self.rows:
                if r["site"] == kw["site"] and r["account"] == kw["account"]:
                    r["code"] = True
                    return r
            raise KeyError("missing")
        if name == "vault_rotate":
            for r in self.rows:
                if r["site"] == kw["site"] and r["account"] == kw["account"]:
                    r["counter"] = r.get("counter", 0) + 1
                    return r
            raise KeyError("missing")
        if name == "vault_remove":
            self.rows = [r for r in self.rows if not (r["site"] == kw["site"] and r["account"] == kw["account"])]
            return None
        if name == "vault_import":
            self.last_csv = kw["csv"]
            n = max(0, len([l for l in kw["csv"].splitlines() if l.strip()]) - 1)
            return {"added": n, "codes": 1 if "otpauth://" in kw["csv"] else 0, "known": 0, "restored": 0, "skipped": []}
        if name == "sessions":
            return list(self.sessions_list)
        if name == "import_session":
            self.sessions_list.append({"host": kw["host"], "cookies": 6, "updated": 1796600500})
            return {"host": kw["host"], "cookies": 6}
        if name == "forget_session":
            self.sessions_list = [s for s in self.sessions_list if s["host"] != kw["host"]]
            return None
        if name == "passkeys":
            return dict(self.pk)
        if name == "passkey_never":
            never = set(self.pk["never"])
            (never.add if kw.get("never") else never.discard)(kw["site"])
            self.pk["never"] = sorted(never)
            return dict(self.pk)
        raise PermissionError(name)

    def agent_logins(self):
        return list(self.keychain)


def test_parse_vault_ref_and_totp_extraction():
    assert vault.parse_vault_ref("vault:greenhouse.io:alice@example.com") == ("login", "greenhouse.io", "alice@example.com")
    assert vault.parse_vault_ref("vault:code:linkedin.com:alice") == ("code", "linkedin.com", "alice")
    assert vault.parse_vault_ref("vault:new:myworkdayjobs.com:a@b.com") == ("new", "myworkdayjobs.com", "a@b.com")
    assert vault.parse_vault_ref("vault:ask:lever.co:a@b.com") == ("ask", "lever.co", "a@b.com")
    # Cards, bare TLDs, newlines, malformed strings must all be rejected
    for bad in (
        "vault:card:visa:number",
        "vault:com:alice",
        "vault:greenhouse.io:alice\nwhoami",
        "notavault:greenhouse.io:alice",
        "vault:greenhouse.io:",
    ):
        assert vault.parse_vault_ref(bad) is None, f"Should reject {bad!r}"

    assert vault.extract_totp_secret("jbsw y3dp-ehpk 3pxp") == TOTP_SECRET
    assert vault.extract_totp_secret(f"otpauth://totp/LinkedIn:alice?secret={TOTP_SECRET}&issuer=LinkedIn") == TOTP_SECRET
    with pytest.raises(ValueError):
        vault.extract_totp_secret("not-base32!@#$")


def test_vault_merges_keychain_scrubs_secrets_and_sorts_job_sites_first():
    rows = [{"site": f"random{i}.org", "account": "u", "kind": "stored", "code": False, "password": SENTINEL} for i in range(60)]
    rows.append({"site": "myworkdayjobs.com", "account": "alice@example.com", "kind": "derived", "code": True, "password": SENTINEL})
    kc = [{"ref": "vault:glassdoor.sg:kc@example.com", "site": "glassdoor.sg", "code": None, "from": "login keychain"}]
    rt = FakeVaultRuntime(initial=rows, keychain=kc)
    vm = vault.VaultManager(rt, settings_mod.DEFAULTS)

    top = vm.search_logins("", limit=5)
    assert top[0]["site"] in ("glassdoor.sg", "myworkdayjobs.com") and top[0]["is_job_site"] is True
    assert top[1]["site"] in ("glassdoor.sg", "myworkdayjobs.com") and top[1]["is_job_site"] is True
    for item in vm.all_logins():
        assert "password" not in item and SENTINEL not in str(item)
    assert vm.count_logins(job_only=True) == 2
    assert vm.summary()["keychain_logins"] == 1


def test_authorize_ref_fail_closed_matrix():
    rt = FakeVaultRuntime(initial=[
        {"site": "greenhouse.io", "account": "alice@example.com", "kind": "stored", "code": True},
        {"site": "lever.co", "account": "alice@example.com", "kind": "stored", "code": False},
        {"site": "linkedin.com", "account": "alice@example.com", "kind": "stored", "code": False},
    ])
    s = {**settings_mod.DEFAULTS, "vault_policy": {"blocked_sites": ["linkedin.com"], "extra_domains": {}}}
    vm = vault.VaultManager(rt, s)

    # Exact & subdomain match allowed on password box
    assert vm.authorize_ref("vault:greenhouse.io:alice@example.com", "https://boards.greenhouse.io/acme", field_kind="password")[0]
    # Lookalike domain refused
    assert not vm.authorize_ref("vault:greenhouse.io:alice@example.com", "https://evil-greenhouse.io/acme", field_kind="password")[0]
    # Wrong site refused
    assert not vm.authorize_ref("vault:greenhouse.io:alice@example.com", "https://jobs.lever.co/acme", field_kind="password")[0]
    # Blocked mailbox host refused
    assert not vm.authorize_ref("vault:greenhouse.io:alice@example.com", "https://mail.google.com/", field_kind="password")[0]
    # Blocked by user vault_policy refused
    assert not vm.authorize_ref("vault:linkedin.com:alice@example.com", "https://www.linkedin.com/login", field_kind="password")[0]
    # Password into text box refused
    assert not vm.authorize_ref("vault:greenhouse.io:alice@example.com", "https://boards.greenhouse.io/acme", field_kind="text")[0]
    # TOTP code requires has_code=True
    assert vm.authorize_ref("vault:code:greenhouse.io:alice@example.com", "https://boards.greenhouse.io/acme", field_kind="text")[0]
    assert not vm.authorize_ref("vault:code:lever.co:alice@example.com", "https://jobs.lever.co/acme", field_kind="text")[0]
    # vault:new requires allow_register=True
    assert not vm.authorize_ref("vault:new:ashbyhq.com:alice@example.com", "https://jobs.ashbyhq.com/x", field_kind="password", allow_register=False)[0]
    assert vm.authorize_ref("vault:new:ashbyhq.com:alice@example.com", "https://jobs.ashbyhq.com/x", field_kind="password", allow_register=True)[0]


def test_migrate_legacy_keyring_logins_to_vault():
    settings_mod.update({"logins": [{"name": "wd", "domains": ["myworkdayjobs.com", "greenhouse.io"]}]})
    secrets_store.set_secret(secrets_store.login_secret_name("wd", "username"), "alice@example.com")
    secrets_store.set_secret(secrets_store.login_secret_name("wd", "password"), SENTINEL)
    rt = FakeVaultRuntime()
    vm = vault.VaultManager(rt, settings_mod.load())
    res = vm.migrate_keyring_logins(settings_mod.load())
    assert res == {"migrated": 2, "skipped": 0}
    # Second run is idempotent (skips already migrated)
    assert vm.migrate_keyring_logins(settings_mod.load()) == {"migrated": 0, "skipped": 2}


def test_accounts_vault_web_routes_csrf_and_zero_leak(monkeypatch):
    rt = FakeVaultRuntime()
    monkeypatch.setattr(unbrowse_client, "get_runtime", lambda s=None, **kw: rt)
    client = TestClient(create_app())

    # CSRF check rejects missing Origin
    assert client.post("/accounts/vault/add", data={"site": "greenhouse.io", "account": "a@b.com", "password": SENTINEL}).status_code == 403

    # Add stored login + TOTP
    r = client.post("/accounts/vault/add", data={
        "site": "https://boards.greenhouse.io/x", "account": "alice@example.com",
        "kind": "stored", "password": SENTINEL, "totp_key": TOTP_SECRET,
    }, headers=ORIGIN, follow_redirects=True)
    assert r.status_code == 200
    assert SENTINEL not in r.text and TOTP_SECRET not in r.text
    assert "greenhouse.io" in r.text and "2FA code" in r.text

    # Search API returns only safe metadata
    sr = client.get("/api/vault/search?q=greenhouse").json()
    assert sr["total"] == 1 and sr["items"][0]["ref"] == "vault:boards.greenhouse.io:alice@example.com"
    assert SENTINEL not in str(sr) and TOTP_SECRET not in str(sr)

    # CSV import
    csv_body = f"name,url,username,password,otp\nLever,https://jobs.lever.co,bob@example.com,{SENTINEL},otpauth://totp/L?secret={TOTP_SECRET}\n"
    ir = client.post("/accounts/vault/import", data={"csv_text": csv_body}, headers=ORIGIN, follow_redirects=True)
    assert ir.status_code == 200 and "1 added" in ir.text and "1 2-step codes" in ir.text
    assert SENTINEL not in ir.text and TOTP_SECRET not in ir.text

    # Block & unblock site policy
    br = client.post("/accounts/vault/block", data={"site": "greenhouse.io", "blocked": "1"}, headers=ORIGIN, follow_redirects=True)
    assert "Blocked" in br.text
    assert "greenhouse.io" in settings_mod.load()["vault_policy"]["blocked_sites"]

    # Per-site session import & forget
    si = client.post("/accounts/unbrowse/session/import", data={"host": "glints.com"}, headers=ORIGIN, follow_redirects=True)
    assert "Imported your browser session for glints.com" in si.text
    sf = client.post("/accounts/unbrowse/session/forget", data={"host": "glints.com"}, headers=ORIGIN, follow_redirects=True)
    assert "Cleared Unbrowse session for glints.com" in sf.text
