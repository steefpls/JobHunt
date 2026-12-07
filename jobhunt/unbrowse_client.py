"""Native Unbrowse node integration for JobHunt.

Connects to the local Unbrowse node (default ``http://127.0.0.1:7788``) through
the official zero-dependency ``unbrowse`` Python SDK (HMAC-SHA256 signed calls
with challenge-response node proof).

Security rules:
- Agent tokens live in ``secrets_store`` (OS keyring) or ``UNBROWSE_AGENT_TOKEN``,
  never in ``settings.json``, logs, prompts, or HTML responses.
- Owner tokens are read fresh from ``~/.unbrowse/owner.token`` on every call so
  node restarts never leave stale tokens.
- ``vault_reveal`` is deliberately excluded from ``ALLOWED_OWNER_COMMANDS``:
  JobHunt never reads plaintext passwords out of the Unbrowse vault.
- Never calls ``challenge`` to solve or bypass CAPTCHAs: human checks are handed
  to the user via ``ask_owner`` or marked ``Needs you``.
"""
from __future__ import annotations

import importlib
import ipaddress
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Mapping, Sequence
from urllib.parse import urlparse

from . import secrets_store
from . import settings as settings_mod

DEFAULT_NODE_URL = "http://127.0.0.1:7788"

# Owner commands JobHunt is permitted to invoke on the local node.
# Note: ``vault_reveal`` is intentionally excluded — plaintext passwords stay inside the node.
ALLOWED_OWNER_COMMANDS = frozenset({
    "vault_list",
    "vault_add",
    "vault_remove",
    "vault_rotate",
    "vault_code",
    "vault_import",
    "sessions",
    "import_session",
    "forget_session",
    "passkeys",
    "passkey_never",
    "passkey_remove",
    "routes",
    "delete_route",
    "settings",
    "agents_list",
    "agent_create",
})

_SDK_LOCK = threading.Lock()
_SDK_CACHE: tuple[Any, Any] | None = None


def _is_official_sdk(mod: Any) -> bool:
    return bool(mod and hasattr(mod, "UnbrowseNode") and hasattr(mod, "UnbrowseOwner"))


def _load_sdk() -> tuple[Any, Any] | None:
    """Return ``(unbrowse, unbrowse.local)`` for the official SDK, or ``None`` if absent."""
    global _SDK_CACHE
    with _SDK_LOCK:
        if _SDK_CACHE is not None:
            return _SDK_CACHE
        candidates: list[Path] = []
        env_sdk = os.environ.get("UNBROWSE_SDK_PATH", "").strip()
        if env_sdk:
            candidates.append(Path(env_sdk))
        # Optional sibling unbrowse-core checkout in local development
        repo_parent = Path(__file__).resolve().parent.parent.parent
        sibling = repo_parent / "unbrowse-core" / "unbrowse-sdk" / "python" / "src"
        if sibling.is_dir():
            candidates.append(sibling)

        def _try_import():
            mod = importlib.import_module("unbrowse")
            if not _is_official_sdk(mod):
                return None
            loc = importlib.import_module("unbrowse.local")
            return mod, loc

        try:
            loaded = _try_import()
            if loaded:
                _SDK_CACHE = loaded
                return loaded
        except Exception:
            pass

        for path in candidates:
            s = str(path)
            if s not in sys.path:
                sys.path.insert(0, s)
            try:
                sys.modules.pop("unbrowse", None)
                sys.modules.pop("unbrowse.local", None)
                loaded = _try_import()
                if loaded:
                    _SDK_CACHE = loaded
                    return loaded
            except Exception:
                continue
        return None


def sdk_available() -> bool:
    return _load_sdk() is not None


def is_loopback_url(url: str) -> bool:
    u = urlparse((url or "").strip())
    if u.scheme not in ("http", "https") or not u.hostname:
        return False
    host = u.hostname.lower().strip("[]")
    if host in ("localhost", "127.0.0.1", "::1"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def normalise_node_url(raw: str = "", *, allow_remote: bool = False) -> str:
    """Normalise a node URL, confining UI-supplied URLs to loopback by default."""
    raw = (raw or "").strip().rstrip("/")
    if not raw:
        return ""
    u = urlparse(raw)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise ValueError("Node address must start with http:// or https://")
    if not allow_remote and not is_loopback_url(raw):
        raise ValueError("For safety, JobHunt only connects to a local Unbrowse node on 127.0.0.1 or localhost.")
    return f"{u.scheme}://{u.netloc}"


def probe_http(base_url: str, timeout: float = 1.5) -> bool:
    """Fast check that an Unbrowse node answers HTTP on ``base_url`` (no redirect)."""
    url = f"{base_url.rstrip('/')}/v1/node/proof?challenge={'00' * 32}"
    req = urllib.request.Request(url, method="GET")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout):
            return True
    except urllib.error.HTTPError as e:
        return e.code in (200, 400, 401, 403, 404, 421, 503)
    except (urllib.error.URLError, OSError, TimeoutError):
        return False


def _cli_agent_token(timeout: float = 4.0) -> str | None:
    """Ask the local ``unbrowse`` CLI for the default agent token without logging it."""
    exe = shutil.which("unbrowse") or shutil.which("unb")
    if not exe:
        return None
    try:
        res = subprocess.run([exe, "agent", "token"], capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0:
        return None
    for line in (res.stdout or "").splitlines():
        tok = line.strip()
        if tok and " " not in tok and len(tok) >= 16:
            return tok
    return None


def file_upload_root() -> Path:
    """The node's confined upload root (``AGENT_BROWSER_FILE_ROOT`` or ``~/.agent-browser/files``)."""
    env = os.environ.get("AGENT_BROWSER_FILE_ROOT", "").strip()
    return Path(env).expanduser() if env else (Path.home() / ".agent-browser" / "files")


class UnbrowseRuntime:
    """Thin, thread-safe coordinator around ``UnbrowseNode`` and ``UnbrowseOwner``."""

    def __init__(
        self,
        settings: dict | None = None,
        *,
        timeout: float = 90.0,
        session: str | None = None,
        node_client: Any = None,
        owner_client: Any = None,
        allow_cli_token: bool = True,
    ):
        self._settings = settings if settings is not None else settings_mod.load()
        self.timeout = float(timeout)
        self._session = session
        self._injected_node = node_client
        self._injected_owner = owner_client
        self._allow_cli_token = allow_cli_token
        self._cached_cli_token: str | None = None
        self._lock = threading.Lock()
        self._node: Any = None
        self._owner: Any = None
        self._reachable_at = 0.0
        self._reachable_val: bool | None = None
        self.stats: dict[str, int] = {
            "called": 0,
            "learned": 0,
            "network": 0,
            "browse": 0,
            "error": 0,
            "total_ms": 0,
        }

    def __repr__(self) -> str:
        return f"UnbrowseRuntime(node_url={self.node_url!r}, enabled={self.enabled!r})"

    @property
    def cfg(self) -> dict:
        base = settings_mod.DEFAULTS.get("unbrowse", {})
        over = (self._settings or {}).get("unbrowse") or {}
        return {**base, **over}

    @property
    def enabled(self) -> bool:
        return bool(self.cfg.get("enabled", True))

    @property
    def vault_enabled(self) -> bool:
        return self.enabled and bool(self.cfg.get("vault_enabled", True))

    @property
    def auto_learn(self) -> bool:
        return bool(self.cfg.get("auto_learn", True))

    @property
    def ask_owner_on_apply(self) -> bool:
        return bool(self.cfg.get("ask_owner_on_apply", True))

    @property
    def node_url(self) -> str:
        saved = (self.cfg.get("node_url") or "").strip()
        if saved:
            try:
                return normalise_node_url(saved)
            except ValueError:
                pass
        env_url = os.environ.get("UNBROWSE_NODE", "").strip()
        if env_url:
            return env_url.rstrip("/")
        loaded = _load_sdk()
        if loaded:
            _, loc = loaded
            try:
                return str(loc.node_address()).rstrip("/")
            except Exception:
                pass
        return DEFAULT_NODE_URL

    def is_reachable(self, *, force: bool = False, timeout: float = 1.5) -> bool:
        if self._injected_node is not None or self._injected_owner is not None:
            return self.enabled
        if not self.enabled:
            return False
        now = time.monotonic()
        if not force and self._reachable_val is not None and (now - self._reachable_at) < 5.0:
            return self._reachable_val
        ok = probe_http(self.node_url, timeout=timeout)
        self._reachable_val = ok
        self._reachable_at = now
        return ok

    def has_owner_token(self) -> bool:
        if self._injected_owner is not None:
            return True
        if os.environ.get("UNBROWSE_OWNER_TOKEN"):
            return True
        loaded = _load_sdk()
        if not loaded:
            return False
        _, loc = loaded
        try:
            return bool(loc.owner_token())
        except Exception:
            return False

    def _resolve_agent_token(self) -> str | None:
        try:
            stored = secrets_store.get_secret(secrets_store.UNBROWSE_AGENT_TOKEN_KEY)
            if stored and stored.strip():
                return stored.strip()
        except Exception:
            pass
        env_tok = os.environ.get("UNBROWSE_AGENT_TOKEN", "").strip()
        if env_tok:
            return env_tok
        if self._allow_cli_token:
            with self._lock:
                if self._cached_cli_token is None:
                    self._cached_cli_token = _cli_agent_token() or ""
                return self._cached_cli_token or None
        return None

    def owner(self) -> Any:
        """Return an ``UnbrowseOwner`` client (or ``None`` if unavailable)."""
        if self._injected_owner is not None:
            return self._injected_owner
        if not self.enabled:
            return None
        loaded = _load_sdk()
        if not loaded:
            return None
        sdk, loc = loaded
        with self._lock:
            if self._owner is None:
                tok = os.environ.get("UNBROWSE_OWNER_TOKEN") or loc.owner_token
                self._owner = sdk.UnbrowseOwner(token=tok, base_url=self.node_url, timeout=self.timeout)
            return self._owner

    def node(self) -> Any:
        """Return an ``UnbrowseNode`` agent client (or ``None`` if no token/SDK)."""
        if self._injected_node is not None:
            return self._injected_node
        if not self.enabled:
            return None
        loaded = _load_sdk()
        if not loaded:
            return None
        sdk, _ = loaded
        tok = self._resolve_agent_token()
        auto_start = bool(self.cfg.get("auto_start", False))
        if not tok and not auto_start:
            return None
        with self._lock:
            if self._node is None:
                self._node = sdk.UnbrowseNode(
                    token=tok,
                    base_url=self.node_url,
                    timeout=self.timeout,
                    session=self._session,
                    auto_start=auto_start,
                )
            return self._node

    def reset_clients(self) -> None:
        with self._lock:
            if self._node is not None and self._injected_node is None:
                try:
                    self._node.close()
                except Exception:
                    pass
            self._node = None
            self._owner = None
            self._cached_cli_token = None
            self._reachable_val = None

    def connect_agent(self, name: str = "JobHunt", days: int = 365) -> dict:
        """Provision and store a dedicated JobHunt agent key in the OS keyring.

        Uses ``cap_usdc=0.0`` so JobHunt never spends balance without explicit user
        configuration in the Unbrowse app. Never returns the raw token string.
        """
        o = self.owner()
        if o is None:
            raise RuntimeError("Unbrowse is not available on this computer.")
        if not self.is_reachable(force=True):
            raise RuntimeError(f"Unbrowse isn't running at {self.node_url}. Open Unbrowse first.")
        created = o.agent_create(name=name, cap_usdc=0.0, days=days)
        token = ""
        if isinstance(created, Mapping):
            token = str(created.get("token") or "")
            if not token and isinstance(created.get("setup"), str):
                for part in created["setup"].splitlines():
                    if "UNBROWSE_AGENT_TOKEN=" in part:
                        token = part.split("UNBROWSE_AGENT_TOKEN=", 1)[1].strip().strip("\"'")
        if not token:
            raise RuntimeError("Unbrowse created the connection but did not return a key.")
        secrets_store.set_secret(secrets_store.UNBROWSE_AGENT_TOKEN_KEY, token)
        self.reset_clients()
        return {"connected": True, "name": name}

    def save_agent_token(self, token: str) -> None:
        token = (token or "").strip()
        if len(token) < 8:
            raise ValueError("That doesn't look like an Unbrowse connection key.")
        secrets_store.set_secret(secrets_store.UNBROWSE_AGENT_TOKEN_KEY, token)
        self.reset_clients()

    def clear_agent_token(self) -> None:
        secrets_store.delete_secret(secrets_store.UNBROWSE_AGENT_TOKEN_KEY)
        self.reset_clients()

    def has_saved_agent_token(self) -> bool:
        try:
            return secrets_store.has_secret(secrets_store.UNBROWSE_AGENT_TOKEN_KEY)
        except Exception:
            return False

    def owner_command(self, name: str, **kwargs: Any) -> Any:
        """Invoke an allowlisted local owner command (never ``vault_reveal``)."""
        if name not in ALLOWED_OWNER_COMMANDS:
            raise PermissionError(f"Unbrowse owner command {name!r} is not permitted.")
        o = self.owner()
        if o is None:
            raise RuntimeError("Unbrowse owner connection is not available.")
        fn = getattr(o, name, None)
        if callable(fn):
            return fn(**kwargs)
        return o.command(name, kwargs)

    def status(self) -> dict:
        """Safe, secret-free connection & capability summary for the UI and health checks."""
        sdk_ok = sdk_available() or self._injected_node is not None or self._injected_owner is not None
        out: dict[str, Any] = {
            "enabled": self.enabled,
            "sdk_available": sdk_ok,
            "node_url": self.node_url,
            "node_reachable": False,
            "owner_available": False,
            "agent_connected": False,
            "agent_name": "",
            "saved_token": self.has_saved_agent_token(),
            "browser": "unknown",
            "owner_mode": "off",
            "routes_count": 0,
            "error": "",
        }
        if not self.enabled or not sdk_ok:
            return out
        if not self.is_reachable(force=True):
            out["error"] = "Unbrowse is not running locally."
            return out
        out["node_reachable"] = True

        if self.has_owner_token():
            try:
                routes = self.owner_command("routes")
                out["owner_available"] = True
                if isinstance(routes, list):
                    out["routes_count"] = len(routes)
            except Exception as e:
                out["error"] = f"Owner check failed ({type(e).__name__})."

        n = self.node()
        if n is not None:
            try:
                w = n.whoami()
                out["agent_connected"] = True
                out["agent_name"] = str(getattr(w, "agent", "") or "")
                out["browser"] = str(getattr(w, "browser", "") or "unknown")
                out["owner_mode"] = str(getattr(w, "owner", "") or "off")
            except Exception as e:
                if not out["error"]:
                    out["error"] = f"Connection check failed ({type(e).__name__})."
        return out

    def agent_logins(self) -> list[dict]:
        """Return saved login references via ``node.logins()`` (includes macOS login keychain refs)."""
        n = self.node()
        if n is None or not self.is_reachable():
            return []
        try:
            items = n.logins()
        except Exception:
            return []
        out = []
        for item in items or []:
            if isinstance(item, Mapping):
                ref = str(item.get("ref") or "")
                site = str(item.get("site") or "")
                code = item.get("code")
                frm = item.get("from") or item.get("from_")
            else:
                ref = str(getattr(item, "ref", "") or "")
                site = str(getattr(item, "site", "") or "")
                code = getattr(item, "code", None)
                frm = getattr(item, "from_", None)
            if ref.startswith("vault:"):
                out.append({
                    "ref": ref,
                    "site": site,
                    "code": str(code) if code else None,
                    "from": str(frm) if frm else None,
                })
        return out

    def _record_stat(self, how: str, ms: int) -> None:
        with self._lock:
            if how in self.stats:
                self.stats[how] += 1
            else:
                self.stats["error"] += 1
            self.stats["total_ms"] += max(0, int(ms or 0))

    def do(
        self,
        goal: str,
        url: str = "",
        inputs: Mapping[str, Any] | None = None,
        *,
        browser: str | None = None,
        fields: Sequence[str] | None = None,
        wait_ms: int | None = None,
    ) -> dict:
        """Ask Unbrowse to perform a website goal via learned first-party API routes."""
        if not self.enabled:
            return {"ok": False, "how": "disabled", "error": "Unbrowse is turned off."}
        n = self.node()
        if n is None or not self.is_reachable():
            return {"ok": False, "how": "offline", "error": "Unbrowse is not connected."}
        eff_browser = browser
        if eff_browser is None and not self.auto_learn:
            eff_browser = "never"
        t0 = time.monotonic()
        try:
            res = n.do(
                goal,
                url=url or None,
                inputs=inputs,
                browser=eff_browser,
                fields=fields,
                wait_ms=wait_ms,
            )
        except Exception as e:
            ms = int((time.monotonic() - t0) * 1000)
            self._record_stat("error", ms)
            return {"ok": False, "how": "error", "ms": ms, "error": f"{type(e).__name__}: {str(e)[:200]}"}

        how = str(getattr(res, "how", "") or "")
        if how == "browse":
            ms = int((time.monotonic() - t0) * 1000)
            self._record_stat("browse", ms)
            return {
                "ok": False,
                "how": "browse",
                "ms": ms,
                "site": str(getattr(res, "site", "") or ""),
                "page": str(getattr(res, "page", "") or ""),
                "why": str(getattr(res, "why", "") or ""),
                "data": None,
                "route_id": None,
                "error": None,
            }
        call_res = getattr(res, "result", None)
        route = getattr(res, "route", None)
        ms = int(getattr(call_res, "ms", 0) or (time.monotonic() - t0) * 1000)
        ok = bool(call_res and getattr(call_res, "ok", False))
        self._record_stat(how if ok else "error", ms)
        finfo = getattr(call_res, "fields", None)
        more = [f.path for f in (getattr(finfo, "more", None) or [])] if finfo else []
        return {
            "ok": ok,
            "how": how or "called",
            "ms": ms,
            "data": getattr(call_res, "data", None) if call_res else None,
            "route_id": str(getattr(route, "id", "") or "") or None,
            "route_what": str(getattr(route, "what", "") or ""),
            "error": getattr(call_res, "error", None) if call_res else None,
            "retry": getattr(call_res, "retry", None) if call_res else None,
            "possible_commit": bool(getattr(call_res, "possible_commit", False)) if call_res else False,
            "fields_more": more,
        }

    def do_pages(
        self,
        goal: str,
        pages: Sequence[str | Mapping[str, Any]],
        inputs: Mapping[str, Any] | None = None,
        *,
        browser: str | None = None,
        fields: Sequence[str] | None = None,
        wait_ms: int | None = None,
    ) -> dict:
        """Batch-fetch multiple pages side by side on the Unbrowse node."""
        if not self.enabled or not pages:
            return {"ok": False, "pages": [], "count": {}, "ms": 0}
        n = self.node()
        if n is None or not self.is_reachable():
            return {"ok": False, "pages": [], "count": {}, "ms": 0}
        eff_browser = browser
        if eff_browser is None and not self.auto_learn:
            eff_browser = "never"
        try:
            r = n.do_pages(goal, list(pages)[:100], inputs=inputs, browser=eff_browser, fields=fields, wait_ms=wait_ms)
        except Exception as e:
            return {"ok": False, "pages": [], "count": {}, "ms": 0, "error": f"{type(e).__name__}: {str(e)[:200]}"}
        out_pages = []
        for p in getattr(r, "pages", None) or []:
            ok = bool(getattr(p, "ok", False))
            how = str(getattr(p, "how", "") or "")
            ms = int(getattr(p, "ms", 0) or 0)
            self._record_stat(how if ok else ("browse" if how == "browse" else "error"), ms)
            out_pages.append({
                "url": str(getattr(p, "url", "") or ""),
                "how": how,
                "ms": ms,
                "ok": ok,
                "route_id": getattr(p, "route_id", None),
                "data": getattr(p, "data", None),
                "error": getattr(p, "error", None),
                "why": getattr(p, "why", None),
            })
        return {
            "ok": any(p["ok"] for p in out_pages),
            "ms": int(getattr(r, "ms", 0) or 0),
            "count": dict(getattr(r, "count", None) or {}),
            "pages": out_pages,
            "still_working": bool(getattr(r, "still_working", False)),
        }

    def call(
        self,
        route_id: str,
        inputs: Mapping[str, Any] | None = None,
        *,
        fields: Sequence[str] | None = None,
        browser: str | None = None,
    ) -> dict:
        n = self.node()
        if n is None or not self.is_reachable():
            return {"ok": False, "data": None, "ms": 0, "error": "Unbrowse is not connected."}
        try:
            r = n.call(route_id, inputs=inputs, fields=fields, browser=browser)
        except Exception as e:
            self._record_stat("error", 0)
            return {"ok": False, "data": None, "ms": 0, "error": f"{type(e).__name__}: {str(e)[:200]}"}
        ok = bool(getattr(r, "ok", False))
        ms = int(getattr(r, "ms", 0) or 0)
        self._record_stat("called" if ok else "error", ms)
        return {
            "ok": ok,
            "ms": ms,
            "data": getattr(r, "data", None),
            "error": getattr(r, "error", None),
            "retry": getattr(r, "retry", None),
            "possible_commit": bool(getattr(r, "possible_commit", False)),
        }

    def search_routes(self, query: str = "") -> list[dict]:
        n = self.node()
        if n is None or not self.is_reachable():
            return []
        try:
            routes = n.search(query)
        except Exception:
            return []
        out = []
        for r in routes or []:
            out.append({
                "id": str(getattr(r, "id", "") or ""),
                "site": str(getattr(r, "site", "") or getattr(r, "listed_site", "") or ""),
                "what": str(getattr(r, "what", "") or getattr(r, "listed_what", "") or ""),
                "method": getattr(r, "method", None),
                "path": getattr(r, "path", None),
                "write": bool(getattr(r, "write", False)),
                "remote": bool(getattr(r, "remote", False)),
            })
        return out

    def judge_wrong(self, route_id: str, url: str, why: str) -> bool:
        """Report a route that returned wrong/empty data so Unbrowse re-learns the page."""
        if not route_id:
            return False
        n = self.node()
        if n is None or not self.is_reachable():
            return False
        try:
            n.judge(route_id, "wrong", url=url, why=why)
            return True
        except Exception:
            return False

    def browser(self, goal: str = "", site: str = "", session: str | None = None) -> Any:
        """Open a handle to the Unbrowse node's per-site browser (returns SDK ``Browser`` or ``None``)."""
        n = self.node()
        if n is None or not self.is_reachable():
            return None
        return n.browser(goal=goal, site=site, session=session or self._session)

    def setup(self, do: str | None = None, host: str | None = None) -> dict:
        n = self.node()
        if n is None or not self.is_reachable():
            return {"error": "Unbrowse is not connected."}
        return dict(n.setup(do=do, host=host) or {})


def get_runtime(settings: dict | None = None, *, session: str | None = None, timeout: float = 90.0) -> UnbrowseRuntime:
    """Factory used across JobHunt (tests swap this to isolate from any local node)."""
    return UnbrowseRuntime(settings=settings, session=session, timeout=timeout)


def extract_records(data: Any) -> list[dict]:
    """Best-effort extraction of a list of dict records from an Unbrowse ``do()`` JSON payload."""
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if not isinstance(data, dict):
        return []
    for key in (
        "jobs", "results", "data", "items", "postings", "hits", "listings",
        "jobsInPage", "records", "edges", "nodes", "opportunities", "entries",
    ):
        val = data.get(key)
        if isinstance(val, list) and val and isinstance(val[0], dict):
            return [x.get("node", x) if isinstance(x.get("node"), dict) else x for x in val if isinstance(x, dict)]
        if isinstance(val, dict):
            nested = extract_records(val)
            if nested:
                return nested
    # Single-level scan fallback for arbitrary API envelopes
    best: list[dict] = []
    for val in data.values():
        if isinstance(val, list) and len(val) > len(best) and all(isinstance(x, dict) for x in val[:5]):
            best = [x for x in val if isinstance(x, dict)]
        elif isinstance(val, dict):
            sub = extract_records(val)
            if len(sub) > len(best):
                best = sub
    return best
