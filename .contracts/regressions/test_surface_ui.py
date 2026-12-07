"""L5 Surface/UI witness: real Chromium desktop (1280) and mobile (375) checks with 0 console/page errors,
0 horizontal overflow, strict CSP compliance, no leaked secrets/protocol jargon, and interactive vault & source flows."""
import os
import re
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import keyring  # noqa: E402
from keyring.backend import KeyringBackend  # noqa: E402
import uvicorn  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402

from jobhunt import db, unbrowse_client  # noqa: E402
from jobhunt.web.app import create_app  # noqa: E402

SENTINEL_PW = "Sup3rS3cretVaultPass!2026"
FORBIDDEN_COPY = re.compile(r"\b(USDC|seed phrase|recovery phrase|0x[0-9a-f]{16,}|bounty|ERC-8004|gas fee)\b", re.I)


class _MemKeyring(KeyringBackend):
    priority = 10

    def __init__(self):
        self._s = {}

    def get_password(self, service, username):
        return self._s.get((service, username))

    def set_password(self, service, username, password):
        self._s[(service, username)] = password

    def delete_password(self, service, username):
        self._s.pop((service, username), None)


class _FakeVaultRuntime:
    def __init__(self):
        self.logins = [
            {"site": "linkedin.com", "account": "jane@example.com", "kind": "stored", "counter": 0, "created": 1700000000, "code": True, "derivation": 1},
            {"site": "myworkdayjobs.com", "account": "jane@example.com", "kind": "derived", "counter": 1, "created": 1700000001, "code": False, "derivation": 1},
            {"site": "example-blog.org", "account": "reader", "kind": "stored", "counter": 0, "created": 1700000002, "code": False, "derivation": 1},
        ]
        self.sessions_list = [{"host": "linkedin.com", "cookies": 12, "updated": 1796600000}]
        self.passkey_state = {"on": True, "never": [], "passkeys": [{"id": "pk1", "site": "github.com", "account": "jane"}]}
        self.agent_connected = True

    def status(self):
        return {
            "enabled": True, "sdk_available": True, "node_url": "http://127.0.0.1:7788",
            "node_reachable": True, "owner_available": True, "agent_connected": self.agent_connected,
            "agent_name": "JobHunt", "browser": "present", "owner_mode": "can_open",
            "routes_count": 14, "error": "",
        }

    def owner_command(self, name, **kwargs):
        if name == "vault_list":
            return list(self.logins)
        if name == "vault_add":
            row = {"site": kwargs["site"], "account": kwargs["account"], "kind": kwargs["kind"],
                   "counter": 0, "created": 1700000100, "code": False, "derivation": 1}
            self.logins = [r for r in self.logins if not (r["site"] == row["site"] and r["account"] == row["account"])] + [row]
            return row
        if name == "vault_remove":
            self.logins = [r for r in self.logins if not (r["site"] == kwargs["site"] and r["account"] == kwargs["account"])]
            return None
        if name == "vault_code":
            for r in self.logins:
                if r["site"] == kwargs["site"] and r["account"] == kwargs["account"]:
                    r["code"] = True
                    return r
            raise RuntimeError("login not found")
        if name == "vault_rotate":
            for r in self.logins:
                if r["site"] == kwargs["site"] and r["account"] == kwargs["account"]:
                    r["counter"] += 1
                    return r
            raise RuntimeError("login not found")
        if name == "vault_import":
            lines = [ln for ln in (kwargs.get("csv") or "").splitlines() if ln.strip()]
            added = max(0, len(lines) - 1)
            if added:
                self.logins.append({"site": "greenhouse.io", "account": "imported@example.com", "kind": "stored",
                                    "counter": 0, "created": 1700000200, "code": False, "derivation": 1})
            return {"added": added, "codes": 0, "known": 0, "restored": 0, "skipped": []}
        if name == "sessions":
            return list(self.sessions_list)
        if name == "import_session":
            host = kwargs["host"]
            self.sessions_list = [s for s in self.sessions_list if s["host"] != host] + [{"host": host, "cookies": 8, "updated": 1796600100}]
            return {"host": host, "cookies": 8}
        if name == "forget_session":
            self.sessions_list = [s for s in self.sessions_list if s["host"] != kwargs["host"]]
            return None
        if name == "passkeys":
            return dict(self.passkey_state)
        if name == "passkey_never":
            site = kwargs["site"]
            never = set(self.passkey_state["never"])
            if kwargs.get("never"):
                never.add(site)
            else:
                never.discard(site)
            self.passkey_state["never"] = sorted(never)
            return dict(self.passkey_state)
        if name == "routes":
            return [{"id": f"r{i}", "site": "hn.algolia.com", "what": "search"} for i in range(14)]
        raise RuntimeError(f"unsupported fake command {name}")

    def agent_logins(self):
        return [
            {"ref": f"vault:{r['site']}:{r['account']}", "site": r["site"],
             "code": f"vault:code:{r['site']}:{r['account']}" if r.get("code") else None, "from": None}
            for r in self.logins
        ] + [
            {"ref": "vault:glassdoor.sg:kc@example.com", "site": "glassdoor.sg", "code": None, "from": "login keychain"}
        ]


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def main() -> None:
    keyring.set_keyring(_MemKeyring())
    fake_rt = _FakeVaultRuntime()
    orig_factory = unbrowse_client.get_runtime
    unbrowse_client.get_runtime = lambda s=None: fake_rt
    shots_dir = ROOT / ".contract-runs" / "shots"
    shots_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="jobhunt-ui-witness-") as td:
        os.environ["JOBHUNT_DATA_DIR"] = td
        os.environ["JOBHUNT_NO_UPDATE"] = "1"
        db.init()
        port = _free_port()
        app = create_app(port)
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
        t = threading.Thread(target=server.run, daemon=True)
        t.start()
        base = f"http://127.0.0.1:{port}"
        for _ in range(50):
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.05)

        console_errors, page_errors = [], []
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True)
                for label, vp in (("desktop", {"width": 1280, "height": 900}), ("mobile", {"width": 375, "height": 812})):
                    ctx = browser.new_context(viewport=vp)
                    page = ctx.new_page()
                    page.on("console", lambda m: console_errors.append(f"{label}:{m.type}:{m.text}") if m.type == "error" else None)
                    page.on("pageerror", lambda e: page_errors.append(f"{label}:{e}"))
                    for route in ("/", "/hunt", "/accounts", "/scope", "/applications", "/settings"):
                        resp = page.goto(base + route, wait_until="networkidle")
                        assert resp and resp.status == 200, f"{route} returned {resp.status if resp else None}"
                        csp = resp.headers.get("content-security-policy", "")
                        assert "script-src 'self'" in csp and "unsafe-inline" not in csp.split("script-src")[1].split(";")[0], f"Weak CSP on {route}: {csp}"
                        html = page.content()
                        assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", html, re.I), f"Inline script on {route}"
                        assert not re.search(r"\son[a-z]+\s*=", html, re.I), f"Inline event handler on {route}"
                        assert not FORBIDDEN_COPY.search(page.inner_text("body")), f"Forbidden protocol jargon on {route}"
                        overflow = page.evaluate("() => document.documentElement.scrollWidth - document.documentElement.clientWidth")
                        assert overflow <= 1, f"Horizontal overflow {overflow}px on {route} ({label})"
                        if route in ("/accounts", "/hunt", "/scope"):
                            page.screenshot(path=str(shots_dir / f"{route.strip('/')}_{label}.png"), full_page=True)

                    if label == "desktop":
                        # Exercise vault add + search + leak check on /accounts
                        page.goto(base + "/accounts", wait_until="networkidle")
                        assert "Unbrowse" in page.inner_text("body")
                        assert "myworkdayjobs.com" in page.inner_text("body")
                        page.fill("#v_site", "ashbyhq.com")
                        page.fill("#v_account", "alice@example.com")
                        page.fill("#v_password", SENTINEL_PW)
                        page.click("#vaultAddBtn")
                        page.wait_for_load_state("networkidle")
                        body = page.content()
                        assert SENTINEL_PW not in body, "Vault password leaked into HTML response!"
                        assert "ashbyhq.com" in body, "Added vault login not rendered"
                        # Exercise live search input
                        page.fill("#vaultSearch", "ashby")
                        page.wait_for_timeout(400)
                        assert "ashbyhq.com" in page.inner_text("#vaultRows")
                        assert SENTINEL_PW not in page.inner_text("#vaultRows")
                        # Exercise categorized job sources on /hunt
                        page.goto(base + "/hunt", wait_until="networkidle")
                        hunt_text = page.inner_text("body")
                        for expected in ("Glints", "NodeFlair", "Remotive", "Greenhouse", "Ashby", "Hacker News"):
                            assert expected in hunt_text, f"Missing source {expected} on /hunt"
                    ctx.close()
                browser.close()
        finally:
            server.should_exit = True
            t.join(timeout=5)
            unbrowse_client.get_runtime = orig_factory

    assert not console_errors, f"Console errors: {console_errors}"
    assert not page_errors, f"Page errors: {page_errors}"
    print(f"SURFACE_WITNESS_OK viewports=2 routes=6 console_errors=0 page_errors=0 shots={shots_dir}")


if __name__ == "__main__":
    main()
