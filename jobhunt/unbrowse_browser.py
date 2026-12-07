"""Unbrowse-native browser session & apply driver with confined file staging.

``UnbrowseBrowserSession`` subclasses ``browser.BrowserSession`` so every caller
and test expecting a ``BrowserSession`` keeps working unchanged:
- External ``http(s)`` web pages use the Unbrowse node's per-site browser (one
  persistent logged-in profile per site, learning routes automatically).
- Loopback ``/demo`` pages and A4 HTML-to-PDF rendering use the local headless
  Chromium seamlessly (or fall back to Playwright when Unbrowse is offline).
- ``UnbrowseApplyDriver`` drives multi-step application forms directly through
  ``UnbrowseNode.browser()``, filling ``vault:<site>:<account>``,
  ``vault:code:<site>:<account>``, ``vault:new:<site>:<account>``, and
  ``vault:ask:<site>:<account>`` inside the node process so plaintext secrets
  never enter Python or the LLM context.
- File uploads copy strictly ``resume.pdf`` or ``cover_letter.pdf`` into the
  node's confined upload root (``AGENT_BROWSER_FILE_ROOT`` or
  ``~/.agent-browser/files``) and unlink the staged copy in ``finally``.
"""
from __future__ import annotations

import base64
import contextlib
import html as htmlmod
import ipaddress
import json
import os
import re
import shutil
import tempfile
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlparse

from . import unbrowse_client
from .browser import BrowserSession

ALLOWED_UPLOAD_NAMES = frozenset({"resume.pdf", "cover_letter.pdf"})
_LOCAL_HOSTS = frozenset({"localhost", "0.0.0.0", "::1"})
_SNAPSHOT_LINE_RE = re.compile(
    r'^\s*-?\s*(?P<role>[a-zA-Z0-9_-]+)\s*(?:"(?P<name>[^"]*)")?.*?\[ref=(?P<ref>@?e\d+)\](?P<rest>.*)$'
)


def is_external_http_url(url: str) -> bool:
    """True for ordinary public http(s) URLs; False for loopback, private IPs, or data: URLs."""
    u = urlparse((url or "").strip())
    if u.scheme not in ("http", "https") or not u.hostname:
        return False
    host = u.hostname.lower().strip("[]")
    if host in _LOCAL_HOSTS or host.endswith(".localhost"):
        return False
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_unspecified:
            return False
    except ValueError:
        pass
    return True


@contextlib.contextmanager
def stage_upload_file(folder: Path, filename: str) -> Iterator[Path]:
    """Copy strictly ``resume.pdf`` or ``cover_letter.pdf`` into the node's upload root, then delete it."""
    if filename not in ALLOWED_UPLOAD_NAMES:
        raise ValueError(f"Only resume.pdf or cover_letter.pdf may be uploaded (got {filename!r}).")
    base_dir = Path(folder).resolve()
    src = (base_dir / filename).resolve()
    if src.parent != base_dir or not src.is_file():
        raise FileNotFoundError(f"File not found for upload: {filename}")
    root = unbrowse_client.file_upload_root() / "jobhunt"
    root.mkdir(parents=True, exist_ok=True)
    staged = root / f"{uuid.uuid4().hex[:12]}_{filename}"
    shutil.copy2(src, staged)
    try:
        yield staged
    finally:
        try:
            staged.unlink(missing_ok=True)
        except OSError:
            pass


def parse_snapshot_elements(snapshot_text: str) -> list[dict]:
    """Parse ``unbrowse_browse snapshot -i`` output when ``eval`` is paused (e.g. after 2FA code fill)."""
    out: list[dict] = []
    for raw in (snapshot_text or "").splitlines():
        m = _SNAPSHOT_LINE_RE.match(raw)
        if not m:
            continue
        role = m.group("role").lower()
        name = (m.group("name") or "").strip()[:100]
        ref = m.group("ref")
        if not ref.startswith("@"):
            ref = "@" + ref
        rest = m.group("rest") or ""
        kind = role
        if role in ("textbox", "searchbox") and "password" in (name + " " + rest).lower():
            kind = "password"
        elif role == "textbox" and "email" in name.lower():
            kind = "email"
        elif role in ("button", "link", "checkbox", "radio", "combobox", "listbox", "option", "switch", "tab"):
            kind = role
        item: dict[str, Any] = {
            "ref": ref,
            "selector": ref,
            "kind": kind,
            "label": name,
            "required": "required" in rest.lower(),
            "disabled": "disabled" in rest.lower(),
            "group": "",
            "name": "",
        }
        if kind in ("checkbox", "radio", "switch"):
            item["checked"] = "checked" in rest.lower() and "unchecked" not in rest.lower()
        out.append(item)
    return out


def _clean_eval_json(output: str) -> Any:
    """Decode JSON returned by ``browser.eval(...)`` (which may wrap JSON in quotes)."""
    text = (output or "").strip()
    if not text:
        return None
    try:
        val = json.loads(text)
        if isinstance(val, str):
            try:
                return json.loads(val)
            except ValueError:
                return val
        return val
    except ValueError:
        return text


def load_html_via_unbrowse(
    runtime: Any,
    url: str,
    *,
    goal: str = "read web page",
    allow=None,
    session_name: str | None = None,
    keep_open: bool = False,
) -> tuple[str, str, int]:
    """Open ``url`` in the Unbrowse node's per-site browser and return ``(html, final_url, status)``.

    Enforces ``allow(u) -> bool`` both before opening and on the landed URL after redirects.
    """
    if allow is not None and not allow(url):
        raise PermissionError(f"it sent JobHunt to {url[:80]}")
    host = (urlparse(url).hostname or "").lower()
    b = runtime.browser(goal=goal, site=host, session=session_name)
    if b is None:
        raise RuntimeError("Unbrowse browser unavailable")
    try:
        b.open(url, goal=goal)
        try:
            b.wait(load="networkidle", timeout_ms=5000)
        except Exception:
            pass
        final_url = (b.get("url").output or "").strip() or url
        if allow is not None and not allow(final_url):
            raise PermissionError(f"it sent JobHunt to {final_url[:80]}")
        html = ""
        try:
            html = b.get("html").output or ""
        except Exception:
            html = ""
        if not html or "<" not in html:
            try:
                res = _clean_eval_json(b.eval("document.documentElement ? document.documentElement.outerHTML : ''").output)
                if isinstance(res, str):
                    html = res
            except Exception:
                pass
        return html, final_url, (200 if html else 0)
    finally:
        if not keep_open:
            try:
                b.close()
            except Exception:
                pass


class UnbrowseBrowserSession(BrowserSession):
    """Drop-in ``BrowserSession`` backed by Unbrowse for external sites and Chromium for PDFs & ``/demo``."""

    def __init__(
        self,
        headless: bool = True,
        profile_dir: Path | None = None,
        minimized: bool = False,
        unbrowse_runtime: Any = None,
    ):
        super().__init__(headless=headless, profile_dir=profile_dir, minimized=minimized)
        self.unbrowse = unbrowse_runtime
        self._unbrowse_tabs: dict[str, Any] = {}
        self.last_transport = "playwright"  # "unbrowse" or "playwright"

    @property
    def unbrowse_ready(self) -> bool:
        return bool(self.unbrowse is not None and getattr(self.unbrowse, "enabled", False) and self.unbrowse.is_reachable())

    def load_html(self, url: str, tab: str | None = None) -> str:
        if self.unbrowse_ready and is_external_http_url(url):
            sess = f"jh-{tab}" if tab else f"jh-{uuid.uuid4().hex[:10]}"
            try:
                html, final_url, status = load_html_via_unbrowse(
                    self.unbrowse, url, goal=f"read page on {urlparse(url).hostname or ''}",
                    session_name=sess, keep_open=bool(tab),
                )
                if html:
                    self.last_url = final_url
                    self.last_status = status
                    self.last_transport = "unbrowse"
                    if tab:
                        self._unbrowse_tabs[tab] = (urlparse(final_url).hostname or "", sess)
                    return html
            except PermissionError:
                raise
            except Exception:
                pass  # graceful fallback to local Playwright session
        self.last_transport = "playwright"
        return super().load_html(url, tab=tab)

    def load_isolated_html(self, url: str, timeout: int = 25000, allow=None) -> str:
        if allow is not None and not allow(url):
            raise PermissionError(f"it sent JobHunt to {url[:80]}")
        if self.unbrowse_ready and is_external_http_url(url):
            # Use a fresh session id per isolated lookup; Unbrowse uses per-site profiles with no cross-site cookies.
            try:
                html, final_url, status = load_html_via_unbrowse(
                    self.unbrowse, url, goal=f"read company page on {urlparse(url).hostname or ''}",
                    allow=allow, session_name=f"jh-iso-{uuid.uuid4().hex[:10]}", keep_open=False,
                )
                if html:
                    self.last_url = final_url
                    self.last_status = status
                    self.last_transport = "unbrowse"
                    return html
            except PermissionError:
                raise
            except Exception:
                pass
        self.last_transport = "playwright"
        return super().load_isolated_html(url, timeout=timeout, allow=allow)

    def screenshot_to_pdf(self, png_path: Path, out_path: Path, url: str, heading: str) -> Path:
        """Wrap an Unbrowse browser PNG screenshot inside JobHunt's standard A4 proof PDF."""
        from .render import link_label, web_url
        png = Path(png_path).read_bytes()
        safe = web_url(url)
        link = (
            f"<a href='{htmlmod.escape(safe, quote=True)}'>{htmlmod.escape(link_label(safe))}</a>"
            if safe != "#" else htmlmod.escape(url)
        )
        doc = (
            f"<html><head><meta charset='utf-8'><style>body{{font-family:Arial;margin:0}}"
            f"header{{padding:10px 14px;font-size:11px;color:#333;border-bottom:1px solid #ccc}}"
            f"img{{width:100%}}</style></head><body><header><b>{htmlmod.escape(heading)}</b><br>"
            f"{link}<br>Captured {datetime.now():%Y-%m-%d %H:%M}</header>"
            f"<img src='data:image/png;base64,{base64.b64encode(png).decode()}'></body></html>"
        )
        return self.render_pdf(doc, out_path)

    def close(self) -> None:
        if self.unbrowse is not None and self._unbrowse_tabs:
            for site, sess in list(self._unbrowse_tabs.values()):
                try:
                    b = self.unbrowse.browser(site=site, session=sess)
                    if b is not None:
                        b.close()
                except Exception:
                    pass
            self._unbrowse_tabs.clear()
        super().close()


class UnbrowseApplyDriver:
    """Drives one application flow inside Unbrowse's per-site node browser.

    Never reads plaintext passwords from the vault: calls ``browser.fill(target, vault_ref)``
    so the Unbrowse node substitutes the secret or TOTP code directly into the page.
    Never invokes ``unbrowse_challenge`` to solve or bypass CAPTCHAs.
    """

    def __init__(self, runtime: Any, start_url: str, *, session: str | None = None):
        self.runtime = runtime
        self.start_url = start_url
        host = (urlparse(start_url).hostname or "").lower()
        self.session_id = session or f"jh-apply-{uuid.uuid4().hex[:10]}"
        self._browser = runtime.browser(goal=f"apply for job on {host}", site=host, session=self.session_id)
        if self._browser is None:
            raise RuntimeError("Unbrowse browser is not connected.")
        self.last_url = start_url
        self.last_needs_owner = False
        self.last_owner_hint = ""
        self.eval_locked = False  # set when a TOTP/owner secret locks eval until next navigation

    def _note_reply(self, reply: Any) -> Any:
        if reply is None:
            return reply
        self.last_needs_owner = bool(getattr(reply, "needs_owner", False))
        nxt = getattr(reply, "next", None)
        self.last_owner_hint = " ".join(nxt[1:]) if isinstance(nxt, list) and len(nxt) > 1 else ""
        if getattr(reply, "url", None):
            self.last_url = str(reply.url)
        return reply

    @property
    def learned_routes(self) -> list:
        return list(getattr(self._browser, "learned", None) or [])

    def open(self, url: str) -> Any:
        self.eval_locked = False
        reply = self._note_reply(self._browser.open(url))
        self.last_url = self.current_url() or url
        return reply

    def current_url(self) -> str:
        try:
            u = (self._browser.get("url").output or "").strip()
            if u.startswith(("http://", "https://")):
                self.last_url = u
        except Exception:
            pass
        return self.last_url

    def title(self) -> str:
        try:
            return (self._browser.get("title").output or "").strip()
        except Exception:
            return ""

    def wait_ms(self, ms: int) -> None:
        try:
            self._browser.wait(max(0, int(ms)))
        except Exception:
            pass

    def wait_settle(self) -> None:
        try:
            self._browser.wait(load="networkidle", timeout_ms=4000)
        except Exception:
            pass

    def page_text(self) -> str:
        if not self.eval_locked:
            try:
                res = _clean_eval_json(self._browser.eval("document.body ? document.body.innerText : ''").output)
                if isinstance(res, str):
                    return res
            except Exception as e:
                if "eval" in str(e).lower():
                    self.eval_locked = True
        try:
            return self._browser.get("text", "body").output or ""
        except Exception:
            try:
                return self._browser.snapshot(compact=True).output or ""
            except Exception:
                return ""

    def scan(self, page_scan_js: str) -> dict:
        """Return ``{elements, text, alerts, title, url, mode}`` using DOM scan or ``snapshot -i`` fallback."""
        url = self.current_url()
        title = self.title()
        if not self.eval_locked:
            try:
                raw = self._browser.eval(f"JSON.stringify(({page_scan_js})(0))").output
                parsed = _clean_eval_json(raw)
                if isinstance(parsed, dict) and isinstance(parsed.get("elements"), list):
                    for el in parsed["elements"]:
                        el["selector"] = f'[data-jh-ref="{el["ref"]}"]'
                    return {
                        "elements": parsed["elements"],
                        "text": str(parsed.get("text") or ""),
                        "alerts": list(parsed.get("alerts") or []),
                        "title": str(parsed.get("title") or title),
                        "url": url,
                        "mode": "dom",
                    }
            except Exception as e:
                if "eval" in str(e).lower() or "code" in str(e).lower() or "owner" in str(e).lower():
                    self.eval_locked = True
        # Snapshot fallback (works even when eval is locked after filling a 2FA code or owner handoff)
        snap = self._browser.snapshot(interactive=True).output or ""
        elements = parse_snapshot_elements(snap)
        text = self.page_text()
        return {"elements": elements, "text": text, "alerts": [], "title": title, "url": url, "mode": "snapshot"}

    def click(self, target: str) -> Any:
        return self._note_reply(self._browser.click(target))

    def fill(self, target: str, text: str) -> Any:
        return self._note_reply(self._browser.fill(target, text))

    def fill_vault_ref(self, target: str, vault_ref: str) -> Any:
        """Pass an opaque ``vault:...`` reference straight to the node's browser ``fill``."""
        if not vault_ref.startswith("vault:"):
            raise ValueError("fill_vault_ref only accepts vault: references")
        reply = self._note_reply(self._browser.fill(target, vault_ref))
        if vault_ref.startswith("vault:code:") or vault_ref.startswith("vault:ask:"):
            self.eval_locked = True
        return reply

    def select(self, target: str, option: str) -> Any:
        return self._note_reply(self._browser.select(target, option))

    def set_checked(self, target: str, checked: bool) -> Any:
        return self._note_reply(self._browser.check(target) if checked else self._browser.uncheck(target))

    def upload(self, target: str, folder: Path, filename: str) -> Any:
        with stage_upload_file(folder, filename) as staged:
            return self._note_reply(self._browser.upload(target, str(staged)))

    def ask_owner(self, why: str, timeout_s: int = 300) -> str:
        """Hand the live page to the user inside the Unbrowse window. Returns ``done|declined|no_answer``."""
        self.eval_locked = True
        reply = self._note_reply(self._browser.ask_owner(why, timeout_s=timeout_s))
        return str(getattr(reply, "owner", "") or "no_answer")

    def screenshot_png(self) -> Path | None:
        tmp_path = Path(tempfile.gettempdir()) / f"jobhunt-confirm-{uuid.uuid4().hex[:10]}.png"
        try:
            rep = self._browser.screenshot(str(tmp_path), full=True)
            out = (getattr(rep, "output", "") or "").strip()
            if tmp_path.is_file():
                return tmp_path
            if out and Path(out).is_file():
                return Path(out)
        except Exception:
            pass
        return None

    def close(self) -> None:
        try:
            self._browser.close()
        except Exception:
            pass
