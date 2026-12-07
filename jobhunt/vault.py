"""Password manager & session vault integration backed by the local Unbrowse node.

Design invariants (modeled in ``spec/app/unbrowse_vault_apply.qnt``):
- **Zero plaintext in agent path:** ``VaultManager`` never calls ``vault_reveal``
  and defensively strips any secret field from returned dicts. Every login is
  referenced only by opaque handle:
    - ``vault:<site>:<account>``        saved login password
    - ``vault:code:<site>:<account>``   TOTP 2-step verification code
    - ``vault:new:<site>:<account>``    fresh derived password on signup (only when ``allow_register`` is on)
    - ``vault:ask:<site>:<account>``    ask the owner to type an existing password
- **Fail-closed domain scoping:** a reference for ``siteA`` is never authorised
  on ``siteB`` (or lookalike ``evil-siteA``) unless explicitly mapped in
  ``vault_policy.extra_domains``, and never on blocked mailbox/local hosts.
- **macOS Login Keychain bridge:** items exposed by ``node.logins()`` with
  ``from: "login keychain"`` appear seamlessly alongside sealed vault entries.
- **Password manager CSV import:** delegates directly to ``owner.vault_import(csv)``
  (supports exports from 1Password, Bitwarden, Apple Passwords, Chrome, Edge,
  Firefox, LastPass, and Dashlane) and returns counts only — never echoing rows.
"""
from __future__ import annotations

import ipaddress
import re
from typing import Any, Mapping
from urllib.parse import parse_qs, urlparse

from . import secrets_store
from . import settings as settings_mod

MAX_CSV_BYTES = 10 * 1024 * 1024  # 10 MB safety cap on uploaded exports

_SECOND_LEVEL = {"com", "co", "gov", "edu", "org", "net", "ac"}
_BLOCKED_HOSTS = {
    "mail.google.com", "drive.google.com", "docs.google.com", "myaccount.google.com",
    "outlook.live.com", "outlook.office.com", "outlook.office365.com",
}
_SECRET_KEYS = frozenset({"password", "secret", "passphrase", "totp_key", "otp_secret", "cvv", "cookie", "token"})
_SAFE_SEGMENT_RE = re.compile(r"^[^\s\r\n\x00/:]{1,200}$")
_SAFE_ACCOUNT_RE = re.compile(r"^[^\r\n\x00]{1,200}$")
_BASE32_RE = re.compile(r"^[A-Z2-7]{8,128}=*$")

# Known job boards and ATS domains surfaced first when browsing large vaults (1,000+ logins).
JOB_SITE_DOMAINS = frozenset({
    # Job boards
    "linkedin.com", "jobstreet.com", "seek.com", "indeed.com", "mycareersfuture.gov.sg",
    "glints.com", "nodeflair.com", "fastjobs.sg", "foundit.sg", "monster.com.sg",
    "efinancialcareers.com", "efinancialcareers.sg", "glassdoor.com", "glassdoor.sg",
    "careers.gov.sg", "wellfound.com", "angel.co", "workatastartup.com", "ycombinator.com",
    "remotive.com", "remoteok.com", "himalayas.app", "jobicy.com", "weworkremotely.com",
    "arbeitnow.com", "kalibrr.com", "hired.com", "dice.com", "ziprecruiter.com",
    "levels.fyi", "wantedly.com", "jobsdb.com", "techinasia.com", "e27.co",
    "startup.jobs", "otta.com", "welcometothejungle.com", "simplify.jobs", "builtin.com",
    # Major ATS / employer application portals
    "myworkdayjobs.com", "workday.com", "greenhouse.io", "lever.co", "ashbyhq.com",
    "smartrecruiters.com", "icims.com", "taleo.net", "successfactors.com",
    "successfactors.eu", "bamboohr.com", "workable.com", "recruitee.com",
    "breezy.hr", "jobvite.com", "rippling.com", "gusto.com", "applytojob.com",
    "freshteam.com", "dover.com", "gem.com", "phenompeople.com", "eightfold.ai",
    "oraclecloud.com", "brassring.com", "ultipro.com", "ukg.net", "dayforcehcm.com",
    "paylocity.com", "paycomonline.net", "pinpointhq.com", "teamtailor.com",
    "personio.de", "personio.com", "keka.com", "darwinbox.in", "darwinbox.com",
    "avature.net", "hirevue.com", "hackerrank.com", "codility.com", "codesignal.com",
})

PASSWORD_FIELD_KINDS = frozenset({"password"})
CODE_FIELD_KINDS = frozenset({"text", "tel", "number", "password", "textbox", "input"})
USERNAME_FIELD_KINDS = frozenset({"text", "email", "textbox", "input", "tel"})


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host.strip("[]"))
        return True
    except ValueError:
        return False


def site_of(host: str) -> str:
    """Registrable domain: ``wd5.myworkdayjobs.com`` -> ``myworkdayjobs.com``."""
    host = (host or "").lower().strip().strip(".")
    if "://" in host:
        host = (urlparse(host).hostname or "").lower().strip(".")
    else:
        host = host.split("/", 1)[0].split(":", 1)[0].strip(".")
    parts = host.split(".")
    if not host or _is_ip(host) or len(parts) <= 2:
        return host
    if parts[-2] in _SECOND_LEVEL and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def normalise_site(raw: str) -> str:
    """Clean user-entered site/URL into a lowercase host (rejects bare TLDs like ``com``)."""
    raw = (raw or "").strip().lower()
    if not raw:
        raise ValueError("Enter a site name such as myworkdayjobs.com or linkedin.com.")
    if "://" in raw:
        host = (urlparse(raw).hostname or "").lower().strip(".")
    else:
        host = raw.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0].split(":", 1)[0].strip(".")
    host = host.removeprefix("www.")
    if not host or any(c.isspace() for c in host) or ("." not in host and host != "localhost"):
        raise ValueError(f"'{raw[:40]}' is not a valid site name (use e.g. greenhouse.io).")
    if not _SAFE_SEGMENT_RE.match(host):
        raise ValueError("Site name contains unsupported characters.")
    return host


def is_job_domain(site: str) -> bool:
    s = site_of(site)
    return s in JOB_SITE_DOMAINS or any(s == d or s.endswith("." + d) for d in JOB_SITE_DOMAINS)


def host_matches_domain(host: str, domain: str) -> bool:
    h = (host or "").lower().strip(".")
    d = (domain or "").lower().strip(".")
    if not h or not d:
        return False
    return h == d or h.endswith("." + d) or site_of(h) == site_of(d)


def extract_totp_secret(raw: str) -> str:
    """Accept either an ``otpauth://totp/...`` URI or a raw Base32 key."""
    text = (raw or "").strip()
    if not text:
        raise ValueError("Enter the 2-step authenticator setup key (Base32) or otpauth:// link.")
    if text.lower().startswith("otpauth://"):
        q = parse_qs(urlparse(text).query)
        text = (q.get("secret") or [""])[0].strip()
    cleaned = re.sub(r"[\s-]+", "", text).upper()
    if not _BASE32_RE.match(cleaned):
        raise ValueError("That doesn't look like a valid Base32 2-step setup key.")
    return cleaned


def make_vault_ref(site: str, account: str, mode: str = "login") -> str:
    """Build a canonical opaque vault reference."""
    s = normalise_site(site)
    a = (account or "").strip()
    if not a or not _SAFE_ACCOUNT_RE.match(a):
        raise ValueError("Enter a valid username or email address.")
    if mode == "login":
        return f"vault:{s}:{a}"
    if mode in ("code", "new", "ask"):
        return f"vault:{mode}:{s}:{a}"
    raise ValueError(f"Unknown vault reference mode: {mode!r}")


def parse_vault_ref(ref: str) -> tuple[str, str, str] | None:
    """Parse ``vault:[code:|new:|ask:]<site>:<account>`` -> ``(mode, site, account)`` or ``None``."""
    if not isinstance(ref, str) or not ref.startswith("vault:"):
        return None
    if any(ch in ref for ch in ("\r", "\n", "\x00")):
        return None
    rest = ref[len("vault:"):]
    parts = rest.split(":", 2)
    if len(parts) == 3 and parts[0] in ("code", "new", "ask"):
        mode, site, account = parts
    else:
        sub = rest.split(":", 1)
        if len(sub) != 2:
            return None
        mode, (site, account) = "login", sub
    if mode == "card" or site == "card":
        return None  # payment cards are never used by JobHunt's apply agent
    site = site.strip().lower().strip(".")
    account = account.strip()
    if not site or not account or not _SAFE_SEGMENT_RE.match(site) or not _SAFE_ACCOUNT_RE.match(account):
        return None
    if "." not in site and site != "localhost":
        return None
    return mode, site, account


def _scrub_item(d: Mapping[str, Any]) -> dict:
    """Defensively strip any unexpected secret keys before returning vault metadata."""
    return {k: v for k, v in d.items() if k.lower() not in _SECRET_KEYS}


class VaultManager:
    """Unified, zero-plaintext password manager & session interface for JobHunt."""

    def __init__(self, runtime: Any, settings: dict | None = None):
        self.runtime = runtime
        self._settings = settings if settings is not None else settings_mod.load()
        self._logins_cache: list[dict] | None = None
        self._sessions_cache: list[dict] | None = None
        self._passkeys_cache: dict | None = None

    def invalidate_cache(self) -> None:
        self._logins_cache = None
        self._sessions_cache = None
        self._passkeys_cache = None

    @property
    def policy(self) -> dict:
        raw = (self._settings or {}).get("vault_policy") or {}
        blocked = {site_of(x) for x in (raw.get("blocked_sites") or []) if x}
        extra = {}
        for k, vals in (raw.get("extra_domains") or {}).items():
            if k and isinstance(vals, list):
                extra[site_of(k)] = [str(v).lower().strip(".") for v in vals if v]
        return {"blocked_sites": blocked, "extra_domains": extra}

    def connected(self) -> bool:
        if self.runtime is None:
            return False
        st = self.runtime.status()
        return bool(st.get("node_reachable") and (st.get("owner_available") or st.get("agent_connected")))

    def all_logins(self, *, refresh: bool = False) -> list[dict]:
        """List all vault logins + macOS login keychain refs, never containing passwords."""
        if self.runtime is None:
            return []
        if not refresh and self._logins_cache is not None:
            return list(self._logins_cache)
        pol = self.policy
        blocked = pol["blocked_sites"]
        extra_map = pol["extra_domains"]
        merged: dict[tuple[str, str], dict] = {}

        try:
            raw_vault = self.runtime.owner_command("vault_list") or []
        except Exception:
            raw_vault = []

        for r in raw_vault:
            if not isinstance(r, Mapping):
                continue
            r = _scrub_item(r)
            site = str(r.get("site") or "").strip().lower()
            account = str(r.get("account") or "").strip()
            if not site or not account:
                continue
            s_root = site_of(site)
            has_code = bool(r.get("code"))
            merged[(site, account)] = {
                "site": site,
                "root_site": s_root,
                "account": account,
                "kind": str(r.get("kind") or "stored"),
                "counter": int(r.get("counter") or 0),
                "created": int(r.get("created") or 0),
                "has_code": has_code,
                "ref": f"vault:{site}:{account}",
                "code_ref": f"vault:code:{site}:{account}" if has_code else None,
                "source": "vault",
                "is_job_site": is_job_domain(site),
                "blocked": s_root in blocked or site in blocked,
                "domains": sorted({site, *extra_map.get(s_root, [])}),
            }

        try:
            agent_items = self.runtime.agent_logins() or []
        except Exception:
            agent_items = []

        for a in agent_items:
            if not isinstance(a, Mapping):
                continue
            a = _scrub_item(a)
            parsed = parse_vault_ref(str(a.get("ref") or ""))
            if not parsed or parsed[0] != "login":
                continue
            _, site, account = parsed
            key = (site, account)
            has_code = bool(a.get("code"))
            src = str(a.get("from") or "vault")
            if key in merged:
                if has_code and not merged[key]["has_code"]:
                    merged[key]["has_code"] = True
                    merged[key]["code_ref"] = f"vault:code:{site}:{account}"
                continue
            s_root = site_of(site)
            merged[key] = {
                "site": site,
                "root_site": s_root,
                "account": account,
                "kind": "keychain" if "keychain" in src.lower() else "stored",
                "counter": 0,
                "created": 0,
                "has_code": has_code,
                "ref": f"vault:{site}:{account}",
                "code_ref": f"vault:code:{site}:{account}" if has_code else None,
                "source": src,
                "is_job_site": is_job_domain(site),
                "blocked": s_root in blocked or site in blocked,
                "domains": sorted({site, *extra_map.get(s_root, [])}),
            }

        rows = list(merged.values())
        rows.sort(key=lambda x: (not x["is_job_site"], x["blocked"], x["site"], x["account"].lower()))
        self._logins_cache = rows
        return list(rows)

    def search_logins(self, query: str = "", *, job_only: bool = False, limit: int = 50, offset: int = 0) -> list[dict]:
        rows = self._filtered(query, job_only=job_only)
        offset = max(0, int(offset))
        limit = max(1, min(200, int(limit)))
        return rows[offset:offset + limit]

    def count_logins(self, query: str = "", *, job_only: bool = False) -> int:
        return len(self._filtered(query, job_only=job_only))

    def _filtered(self, query: str = "", *, job_only: bool = False) -> list[dict]:
        q = (query or "").strip().lower()
        rows = self.all_logins()
        if job_only:
            rows = [r for r in rows if r["is_job_site"]]
        if q:
            rows = [r for r in rows if q in r["site"].lower() or q in r["account"].lower() or q in r["source"].lower()]
        return rows

    def logins_for_host(self, host: str) -> list[dict]:
        """Return only non-blocked vault logins allowed on ``host`` (minimal prompt surface)."""
        h = (host or "").lower().strip(".")
        if not h or h in _BLOCKED_HOSTS:
            return []
        pol = self.policy
        out = []
        for r in self.all_logins():
            if r["blocked"]:
                continue
            allowed = [r["site"], *pol["extra_domains"].get(r["root_site"], [])]
            if any(host_matches_domain(h, d) for d in allowed):
                out.append(r)
        return out

    def authorize_ref(
        self,
        ref: str,
        current_url: str,
        *,
        field_kind: str,
        allow_register: bool = False,
        known_logins: list[dict] | None = None,
    ) -> tuple[bool, str]:
        """Fail-closed domain, policy, registration, and field-kind check for a vault reference."""
        parsed = parse_vault_ref(ref)
        if not parsed:
            return False, f"invalid vault reference {ref!r}"
        mode, ref_site, ref_account = parsed
        u = urlparse(current_url or "")
        if u.scheme not in ("http", "https") or not u.hostname:
            return False, "cannot fill a vault login outside an http(s) page"
        host = u.hostname.lower().strip(".")
        if host in _BLOCKED_HOSTS:
            return False, f"vault logins are never used on {host}"

        pol = self.policy
        root = site_of(ref_site)
        if root in pol["blocked_sites"] or ref_site in pol["blocked_sites"]:
            return False, f"vault logins for {ref_site} are blocked in JobHunt's vault policy"

        allowed_domains = [ref_site, *pol["extra_domains"].get(root, [])]
        if not any(host_matches_domain(host, d) for d in allowed_domains):
            return False, f"vault login for {ref_site} is not allowed on {host}"

        fk = (field_kind or "").lower()
        if mode == "login":
            if fk not in PASSWORD_FIELD_KINDS:
                return False, "a vault password can only be typed into a password box"
            pool = known_logins if known_logins is not None else self.all_logins()
            if not any(r["site"] == ref_site and r["account"] == ref_account for r in pool):
                return False, f"no saved vault login for {ref_site} ({ref_account})"
            return True, ""
        if mode == "code":
            if fk not in CODE_FIELD_KINDS:
                return False, "a 2-step code can only be typed into a text, number, or code box"
            pool = known_logins if known_logins is not None else self.all_logins()
            hit = next((r for r in pool if r["site"] == ref_site and r["account"] == ref_account), None)
            if not hit or not hit.get("has_code"):
                return False, f"no 2-step code key saved in vault for {ref_site} ({ref_account})"
            return True, ""
        if mode == "new":
            if not allow_register:
                return False, "creating new accounts is turned off in Settings"
            if fk not in PASSWORD_FIELD_KINDS:
                return False, "a generated password can only be typed into a password box"
            return True, ""
        if mode == "ask":
            if fk not in PASSWORD_FIELD_KINDS:
                return False, "a password prompt can only target a password box"
            return True, ""
        return False, f"unsupported vault mode {mode!r}"

    # ── owner vault management (writes) ────────────────────────────────

    def add_login(
        self,
        site: str,
        account: str,
        *,
        kind: str = "stored",
        password: str | None = None,
        totp_key: str | None = None,
    ) -> dict:
        norm_site = normalise_site(site)
        acct = (account or "").strip()
        if not acct or not _SAFE_ACCOUNT_RE.match(acct):
            raise ValueError("Enter a valid username or email.")
        if kind not in ("stored", "derived"):
            raise ValueError("Login type must be 'stored' or 'derived'.")
        if kind == "stored" and not password:
            raise ValueError("Enter a password, or choose 'Generate automatically'.")
        kwargs: dict[str, Any] = {"site": norm_site, "account": acct, "kind": kind}
        if kind == "stored":
            kwargs["password"] = password
        row = self.runtime.owner_command("vault_add", **kwargs)
        if totp_key and totp_key.strip():
            secret = extract_totp_secret(totp_key)
            row = self.runtime.owner_command("vault_code", site=norm_site, account=acct, key=secret)
        self.invalidate_cache()
        return _scrub_item(row if isinstance(row, Mapping) else {"site": norm_site, "account": acct, "kind": kind})

    def remove_login(self, site: str, account: str) -> None:
        norm_site = normalise_site(site)
        acct = (account or "").strip()
        if not acct:
            raise ValueError("Missing account name.")
        self.runtime.owner_command("vault_remove", site=norm_site, account=acct)
        self.invalidate_cache()

    def rotate_login(self, site: str, account: str) -> dict:
        norm_site = normalise_site(site)
        acct = (account or "").strip()
        if not acct:
            raise ValueError("Missing account name.")
        row = self.runtime.owner_command("vault_rotate", site=norm_site, account=acct)
        self.invalidate_cache()
        return _scrub_item(row if isinstance(row, Mapping) else {"site": norm_site, "account": acct})

    def set_totp(self, site: str, account: str, key: str) -> dict:
        norm_site = normalise_site(site)
        acct = (account or "").strip()
        if not acct:
            raise ValueError("Missing account name.")
        secret = extract_totp_secret(key)
        row = self.runtime.owner_command("vault_code", site=norm_site, account=acct, key=secret)
        self.invalidate_cache()
        return _scrub_item(row if isinstance(row, Mapping) else {"site": norm_site, "account": acct, "code": True})

    def import_csv(self, csv_text: str) -> dict:
        if not csv_text or not csv_text.strip():
            raise ValueError("Choose a password export CSV file (or paste CSV contents) first.")
        if len(csv_text.encode("utf-8", errors="ignore")) > MAX_CSV_BYTES:
            raise ValueError("Export file is too large (max 10 MB).")
        res = self.runtime.owner_command("vault_import", csv=csv_text) or {}
        self.invalidate_cache()
        return {
            "added": int(res.get("added") or 0),
            "codes": int(res.get("codes") or 0),
            "known": int(res.get("known") or 0),
            "restored": int(res.get("restored") or 0),
            "skipped": [
                {"why": str(s.get("why") or ""), "count": int(s.get("count") or 0)}
                for s in (res.get("skipped") or []) if isinstance(s, Mapping)
            ],
        }

    def migrate_keyring_logins(self, settings: dict | None = None, *, remove_old: bool = False) -> dict:
        """Copy legacy JobHunt OS-keyring logins into the encrypted Unbrowse vault."""
        s = settings if settings is not None else settings_mod.load()
        migrated, skipped = 0, 0
        existing = {(r["site"], r["account"]) for r in self.all_logins()}
        for entry in list(s.get("logins") or []):
            name = entry.get("name") or ""
            domains = entry.get("domains") or []
            user = secrets_store.get_secret(secrets_store.login_secret_name(name, "username")) or ""
            pw = secrets_store.get_secret(secrets_store.login_secret_name(name, "password")) or ""
            if not (domains and user and pw):
                skipped += 1
                continue
            moved_any = False
            for d in domains:
                try:
                    norm = normalise_site(d)
                except ValueError:
                    skipped += 1
                    continue
                if (norm, user) in existing:
                    skipped += 1
                    continue
                self.add_login(norm, user, kind="stored", password=pw)
                existing.add((norm, user))
                migrated += 1
                moved_any = True
            if remove_old and moved_any:
                for f in ("username", "password"):
                    secrets_store.delete_secret(secrets_store.login_secret_name(name, f))
        if remove_old and migrated:
            kept = [l for l in s.get("logins", []) if secrets_store.has_secret(secrets_store.login_secret_name(l["name"], "password"))]
            settings_mod.update({"logins": kept})
        return {"migrated": migrated, "skipped": skipped}

    def set_site_blocked(self, site: str, blocked: bool) -> list[str]:
        norm = site_of(normalise_site(site))
        s = settings_mod.load()
        cur = {site_of(x) for x in ((s.get("vault_policy") or {}).get("blocked_sites") or []) if x}
        if blocked:
            cur.add(norm)
        else:
            cur.discard(norm)
        updated = sorted(cur)
        settings_mod.update({"vault_policy": {"blocked_sites": updated}})
        self._settings = settings_mod.load()
        self.invalidate_cache()
        return updated

    # ── sessions & passkeys ────────────────────────────────────────────

    def sessions(self, *, refresh: bool = False) -> list[dict]:
        if self.runtime is None:
            return []
        if not refresh and self._sessions_cache is not None:
            return list(self._sessions_cache)
        try:
            raw = self.runtime.owner_command("sessions") or []
        except Exception:
            return []
        out = []
        for s in raw:
            if not isinstance(s, Mapping):
                continue
            host = str(s.get("host") or "").strip().lower()
            if not host:
                continue
            out.append({
                "host": host,
                "cookies": int(s.get("cookies") or 0),
                "updated": int(s.get("updated") or 0),
                "is_job_site": is_job_domain(host),
            })
        out.sort(key=lambda x: (not x["is_job_site"], -x["cookies"], x["host"]))
        self._sessions_cache = out
        return list(out)

    def session_for_host(self, host: str) -> dict | None:
        target = site_of(host)
        hits = [s for s in self.sessions() if s["cookies"] > 0 and (host_matches_domain(s["host"], target) or site_of(s["host"]) == target)]
        if not hits:
            return None
        return max(hits, key=lambda x: x["cookies"])

    def import_session(self, host: str) -> dict:
        norm = normalise_site(host)
        res = self.runtime.owner_command("import_session", host=norm)
        self.invalidate_cache()
        return _scrub_item(res if isinstance(res, Mapping) else {"host": norm, "ok": True})

    def forget_session(self, host: str) -> None:
        norm = normalise_site(host)
        self.runtime.owner_command("forget_session", host=norm)
        self.invalidate_cache()

    def passkeys(self, *, refresh: bool = False) -> dict:
        if self.runtime is None:
            return {"on": False, "never": [], "passkeys": []}
        if not refresh and self._passkeys_cache is not None:
            return dict(self._passkeys_cache)
        try:
            raw = self.runtime.owner_command("passkeys") or {}
        except Exception:
            return {"on": False, "never": [], "passkeys": []}
        res = {
            "on": bool(raw.get("on")),
            "never": sorted(str(x) for x in (raw.get("never") or []) if x),
            "passkeys": [_scrub_item(p) for p in (raw.get("passkeys") or []) if isinstance(p, Mapping)],
        }
        self._passkeys_cache = res
        return dict(res)

    def set_passkey_never(self, site: str, never: bool) -> dict:
        norm = normalise_site(site)
        self.runtime.owner_command("passkey_never", site=norm, never=bool(never))
        self.invalidate_cache()
        return self.passkeys()

    def summary(self, *, connected: bool | None = None) -> dict:
        conn = self.connected() if connected is None else bool(connected)
        if not conn:
            return {
                "connected": False,
                "total_logins": 0,
                "job_logins": 0,
                "keychain_logins": 0,
                "totp_count": 0,
                "total_sessions": 0,
                "job_sessions": 0,
                "passkeys_on": False,
                "passkeys_count": 0,
            }
        logins = self.all_logins()
        sess = [s for s in self.sessions() if s["cookies"] > 0]
        pk = self.passkeys()
        return {
            "connected": True,
            "total_logins": len(logins),
            "job_logins": sum(1 for r in logins if r["is_job_site"]),
            "keychain_logins": sum(1 for r in logins if "keychain" in r["source"].lower()),
            "totp_count": sum(1 for r in logins if r["has_code"]),
            "total_sessions": len(sess),
            "job_sessions": sum(1 for s in sess if s["is_job_site"]),
            "passkeys_on": pk["on"],
            "passkeys_count": len(pk["passkeys"]),
        }


def get_vault(settings: dict | None = None, runtime: Any = None) -> VaultManager:
    from . import unbrowse_client
    s = settings if settings is not None else settings_mod.load()
    rt = runtime if runtime is not None else unbrowse_client.get_runtime(s)
    return VaultManager(rt, s)
