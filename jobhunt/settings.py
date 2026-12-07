"""App settings, kept in data/settings.json.

Never put a secret in here: API keys and site passwords live in Windows
Credential Manager (see secrets_store.py). This file only holds names and knobs.
"""
import copy
import json
import shutil
import threading
import time

from . import paths

DEFAULT_MODEL = "deepseek-v4.1-flash"  # OpenCode Go's id for DeepSeek V4.1 Flash
OPENROUTER_DEFAULT_MODEL = "deepseek/deepseek-v4.1-flash"

PROVIDERS = {
    "opencode_go": "OpenCode Go (flat monthly subscription)",
    "openrouter": "OpenRouter (pay per use; one key, many models)",
    "anthropic": "Anthropic API (Claude models)",
    "openai_compatible": "Other OpenAI-compatible endpoint (advanced)",
}

PROVIDER_SHORT = {"opencode_go": "OpenCode Go", "openrouter": "OpenRouter", "anthropic": "Anthropic",
                  "openai_compatible": "Custom endpoint"}

# Providers billed as a flat subscription: no per-call price, so USD caps don't
# apply there; the token caps do.
SUBSCRIPTION_PROVIDERS = {"opencode_go"}

# Sensible per-provider model defaults, used when the provider is switched.
PROVIDER_DEFAULT_MODELS = {
    "opencode_go": {"filter": DEFAULT_MODEL, "tailor": DEFAULT_MODEL, "apply": DEFAULT_MODEL, "profile": DEFAULT_MODEL},
    "openrouter": {s: OPENROUTER_DEFAULT_MODEL for s in ("filter", "tailor", "apply", "profile")},
    "anthropic": {"filter": "claude-haiku-5-5", "tailor": "claude-sonnet-5-5", "apply": "claude-sonnet-5-5", "profile": "claude-sonnet-5-5"},
    "openai_compatible": {"filter": "", "tailor": "", "apply": "", "profile": ""},
}

SITES = {
    # Singapore & APAC job boards
    "mycareersfuture": "MyCareersFuture (SG)",
    "jobstreet": "JobStreet (SG)",
    "linkedin": "LinkedIn Jobs",
    "indeed": "Indeed SG",
    "glints": "Glints (SG / SEA)",
    "nodeflair": "NodeFlair (SG Tech)",
    "fastjobs": "FastJobs (SG)",
    "foundit": "foundit (SG / APAC)",
    "efinancialcareers": "eFinancialCareers (Finance & Tech)",
    "glassdoor": "Glassdoor (SG / Global)",
    "careersgov": "Careers@Gov (SG Public Service)",
    # Startup, tech & global remote boards
    "wellfound": "Wellfound (Startups)",
    "yc_jobs": "YC Work at a Startup",
    "hn_hiring": "Hacker News: Who is Hiring",
    "remotive": "Remotive (Remote Tech)",
    "remoteok": "RemoteOK (Remote)",
    "himalayas": "Himalayas (Remote)",
    "jobicy": "Jobicy (Remote)",
    "weworkremotely": "We Work Remotely",
    "arbeitnow": "Arbeitnow (Tech & Visa)",
    # Direct company ATS boards & custom Unbrowse URLs
    "greenhouse": "Greenhouse (Company boards)",
    "lever": "Lever (Company boards)",
    "ashby": "Ashby (Company boards)",
    "unbrowse_custom": "Custom job boards (via Unbrowse)",
    # Built-in practice site
    "demo": "Practice board (fake jobs, safe to try)",
}

SITE_GROUPS = [
    ("Singapore & APAC", [
        "mycareersfuture", "jobstreet", "linkedin", "indeed",
        "glints", "nodeflair", "fastjobs", "foundit",
        "efinancialcareers", "glassdoor", "careersgov",
    ]),
    ("Startups, Tech & Remote", [
        "wellfound", "yc_jobs", "hn_hiring",
        "remotive", "remoteok", "himalayas", "jobicy",
        "weworkremotely", "arbeitnow",
    ]),
    ("Direct Company ATS & Custom", [
        "greenhouse", "lever", "ashby", "unbrowse_custom",
    ]),
    ("Practice", ["demo"]),
]

DEFAULT_ATS_BOARDS = {
    "greenhouse": ["stripe", "coinbase", "airbnb", "figma", "anthropic", "cloudflare", "datadog"],
    "lever": ["palantir", "binance"],
    "ashby": ["linear", "openai", "ramp", "supabase", "notion"],
}

DEFAULTS = {
    "provider": "opencode_go",
    "base_url": "",  # only for openai_compatible
    "models": dict(PROVIDER_DEFAULT_MODELS["opencode_go"]),
    "reasoning": False,  # let models "think" first: better answers, more output tokens
    # Spending caps. USD caps work for pay-per-use providers; token caps work for all
    # (0 = no cap). A run stops cleanly before a call that could go over a cap.
    "caps": {"per_job_usd": 0.10, "per_run_usd": 2.00, "per_job_tokens": 150000, "per_run_tokens": 3000000},
    "pacing": {
        "min_delay_s": 4.0,  # random wait between page loads on job sites
        "max_delay_s": 9.0,
        "max_apps_per_hour_per_site": 15,
        "action_delay_s": 0.8,  # pause between clicks/typing while applying
    },
    "apply": {"max_steps": 30, "show_browser": True, "allow_register": False},
    # sites_chosen: you picked sites that include a real one; until then the Hunt page suggests them (hunt.suggested_sites)
    "hunt": {"jobs": 10, "sites": ["demo"], "sites_chosen": False, "auto_submit": False, "max_candidates": 60,
             "check_replies": True},  # check_replies: before a hunt, read what Indeed and JobStreet say (statuscheck.py)
    "scope": {
        "keywords": [],  # search terms typed into each job site
        "location": "Singapore",
        "avoid_words": ["intern", "internship"],  # skipped without spending tokens
    },
    # Saved logins for application sites. Only the name and the allowed sites are
    # kept here; the username and password are in the OS keyring (or Unbrowse vault).
    "logins": [],  # [{"name": "default", "domains": ["greenhouse.io"]}]
    # Native Unbrowse node integration (local 127.0.0.1 node; token kept in OS keyring).
    "unbrowse": {
        "enabled": True,
        "node_url": "",  # empty = auto-detect local node (default http://127.0.0.1:7788)
        "auto_start": False,
        "auto_learn": True,
        "vault_enabled": True,
        "ask_owner_on_apply": True,
    },
    # Non-secret password manager policy: sites blocked from auto-fill, plus optional extra domains per vault site.
    "vault_policy": {
        "blocked_sites": [],
        "extra_domains": {},  # {"myworkdayjobs.com": ["wd5.myworkdayjobs.com"]}
    },
    # Direct company ATS board slugs (configurable on Preferences).
    "ats": copy.deepcopy(DEFAULT_ATS_BOARDS),
    # User-defined job board / careers search URLs read via Unbrowse route learning.
    # Each entry: {"name": "...", "url": "https://example.com/jobs?q={query}", "enabled": True}
    "custom_sources": [],
    "notify": True,  # Desktop notifications (from the browser tab) when a hunt finishes or a job needs you
    "custom_prices": {},  # {"model-id": {"in": usd_per_million, "out": usd_per_million}}
    "demo_board_url": "",  # set automatically to this server's /demo; tests override it
}

_lock = threading.RLock()  # update() holds it while save() takes it again


def _merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def _retry(fn, tries: int = 10):
    """On Windows a file being swapped in (or read) by another thread is briefly locked: try again."""
    for attempt in range(tries):
        try:
            return fn()
        except PermissionError:
            if attempt == tries - 1:
                raise
            time.sleep(0.05)


def _read_saved() -> dict:
    """What settings.json holds ({} if there is none). A file that isn't valid JSON is kept as
    settings.broken.json, so the next save can't quietly throw away what it held."""
    p = paths.settings_path()
    if not p.exists():
        return {}
    text = _retry(lambda: p.read_text(encoding="utf-8"))
    try:
        raw = json.loads(text)
    except json.JSONDecodeError:
        try:
            shutil.copyfile(p, p.with_name("settings.broken.json"))
        except OSError:
            pass
        return {}
    return raw if isinstance(raw, dict) else {}


def load() -> dict:
    try:
        raw = _read_saved()
    except OSError:
        raw = {}
    return _merge(DEFAULTS, raw)


def save(settings: dict) -> None:
    with _lock:
        p = paths.settings_path()
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(settings, indent=2), encoding="utf-8")
        _retry(lambda: tmp.replace(p))


def update(patch: dict) -> dict:
    # Read, change and write under one lock, and never from defaults just because the file
    # couldn't be read this instant: that would wipe the provider, caps and logins.
    with _lock:
        s = _merge(_merge(DEFAULTS, _read_saved()), patch)
        save(s)
    return s
