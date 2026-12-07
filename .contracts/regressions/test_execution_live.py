"""L2 Execution witness: live Unbrowse node connectivity, read-only vault refs, and live job sources."""
import json
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from jobhunt import settings, sites, unbrowse_client, vault  # noqa: E402


def main() -> None:
    rt = unbrowse_client.UnbrowseRuntime(settings.DEFAULTS)
    status = rt.status()
    assert status["sdk_available"], f"Unbrowse Python SDK unavailable: {status}"
    assert status["node_reachable"], f"Live Unbrowse node not reachable at {status['node_url']}: {status}"

    # 1. Read-only check against real Unbrowse vault (NEVER print passwords or account emails).
    vm = vault.VaultManager(rt)
    summary = vm.summary()
    assert summary["connected"], f"Vault not connected: {summary}"
    sample_refs = vm.search_logins("", limit=5)
    for item in sample_refs:
        assert "password" not in item and "secret" not in item, f"Unexpected secret key in vault item: {item.keys()}"
        assert item["ref"].startswith("vault:"), f"Bad vault ref shape: {item['ref']!r}"

    # 2. Live Unbrowse route/goal call against HN Algolia (real node execution).
    t0 = time.monotonic()
    do_res = rt.do(
        "search Ask HN Who is hiring thread",
        url="https://hn.algolia.com/api/v1/search_by_date?query=Ask+HN:+Who+is+hiring&tags=story,author_whoishiring&hitsPerPage=1",
        browser="never",
    )
    if not do_res.get("ok"):
        do_res = rt.do(
            "search Hacker News stories",
            url="https://hn.algolia.com/?q=hiring",
        )
    do_ms = int((time.monotonic() - t0) * 1000)
    assert do_res.get("ok") and do_res.get("data"), f"Unbrowse live do() failed: {do_res}"

    # 3. Live search across real new job sources.
    ctx = sites.SiteContext(browser=None, pacing={"min_delay_s": 0, "max_delay_s": 0}, unbrowse_runtime=rt)
    counts = {}
    live_keys = ["remotive", "remoteok", "himalayas", "jobicy", "arbeitnow", "weworkremotely",
                 "hn_hiring", "glints", "greenhouse", "lever", "ashby"]
    cfg = dict(settings.DEFAULTS)
    cfg["ats"] = {
        "greenhouse": ["stripe"],
        "lever": ["palantir"],
        "ashby": ["linear"],
    }
    for key in live_keys:
        adapter = sites.get_site(key, cfg)
        rows = adapter.search(ctx, "engineer", "", 0)
        assert isinstance(rows, list) and len(rows) > 0, f"Live source {key} returned 0 results"
        assert all(r.url.startswith("http") and r.title for r in rows[:3]), f"Bad listing from {key}: {rows[:1]}"
        counts[key] = len(rows)

    # Fetch full posting from one live source to prove search -> fetch round-trip.
    gh = sites.get_site("greenhouse", cfg)
    gh_rows = gh.search(ctx, "engineer", "", 0)
    posting = gh.fetch(ctx, gh_rows[0])
    assert len(posting.text) >= 80 and posting.company and posting.title, f"Incomplete greenhouse posting: {posting}"

    evidence = ROOT / ".contract-runs" / "live_execution_evidence.json"
    evidence.parent.mkdir(parents=True, exist_ok=True)
    evidence.write_text(json.dumps({
        "node_url": status["node_url"],
        "vault_total": summary["total_logins"],
        "sessions_total": summary["total_sessions"],
        "unbrowse_do_how": do_res.get("how"),
        "unbrowse_do_ms": do_ms,
        "live_source_counts": counts,
        "sample_fetch_len": len(posting.text),
    }, indent=2), encoding="utf-8")

    print(
        f"EXECUTION_WITNESS_OK node={status['node_url']} vault_logins={summary['total_logins']} "
        f"sessions={summary['total_sessions']} do_how={do_res.get('how')} do_ms={do_ms} "
        f"sources_ok={len(counts)} total_listings={sum(counts.values())}"
    )


if __name__ == "__main__":
    main()
