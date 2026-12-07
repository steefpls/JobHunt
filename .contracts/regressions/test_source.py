"""L1 Source witness: Unbrowse client, vault, browser adapter, site registry, redaction, and Quint spec."""
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from jobhunt import extra_sites, secrets_store, settings, sites, unbrowse_browser, unbrowse_client, vault  # noqa: E402

REQUIRED_SITES = {
    "demo", "mycareersfuture", "jobstreet", "linkedin", "indeed",
    "glints", "nodeflair", "fastjobs", "foundit", "efinancialcareers", "glassdoor", "careersgov",
    "remotive", "remoteok", "himalayas", "jobicy", "weworkremotely", "arbeitnow", "hn_hiring",
    "wellfound", "yc_jobs", "greenhouse", "lever", "ashby", "unbrowse_custom",
}


def main() -> None:
    reg = sites.SITE_REGISTRY
    missing = REQUIRED_SITES - set(reg)
    assert not missing, f"Missing sites in SITE_REGISTRY: {sorted(missing)}"
    assert REQUIRED_SITES <= set(settings.SITES), f"Missing from settings.SITES: {sorted(REQUIRED_SITES - set(settings.SITES))}"
    assert REQUIRED_SITES <= set(sites.SITE_STATUS), f"Missing from sites.SITE_STATUS: {sorted(REQUIRED_SITES - set(sites.SITE_STATUS))}"
    for key in sorted(REQUIRED_SITES):
        adapter = sites.get_site(key, settings.DEFAULTS)
        assert adapter.key == key and adapter.label, f"Bad adapter for {key}: {adapter!r}"

    names = secrets_store.known_secret_names(settings.DEFAULTS)
    assert secrets_store.UNBROWSE_AGENT_TOKEN_KEY in names, "unbrowse agent token must be in known_secret_names"
    tok = "unb_live_secret_token_987654321"
    red = secrets_store.Redactor({secrets_store.UNBROWSE_AGENT_TOKEN_KEY: tok})
    out = red(f"header={tok}")
    assert tok not in out and "[secret:" in out, f"Token not redacted: {out}"

    assert hasattr(unbrowse_client, "UnbrowseRuntime")
    assert hasattr(vault, "VaultManager")
    assert hasattr(unbrowse_browser, "UnbrowseBrowserSession")
    assert hasattr(extra_sites, "register_all")

    spec_path = ROOT / "spec" / "app" / "unbrowse_vault_apply.qnt"
    assert spec_path.is_file(), f"Missing Quint spec: {spec_path}"
    quint = shutil.which("quint")
    assert quint, "quint binary not found on PATH"
    tc = subprocess.run([quint, "typecheck", str(spec_path)], capture_output=True, text=True)
    assert tc.returncode == 0, f"quint typecheck failed:\n{tc.stdout}\n{tc.stderr}"
    run_inv = subprocess.run(
        [quint, "run", str(spec_path), "--invariant=safetyInvariant", "--max-samples=2000", "--max-steps=25"],
        capture_output=True, text=True,
    )
    assert run_inv.returncode == 0, f"quint invariant check failed:\n{run_inv.stdout}\n{run_inv.stderr}"

    print(f"SOURCE_WITNESS_OK sites={len(reg)} quint_typecheck=ok quint_invariant=ok samples=2000")


if __name__ == "__main__":
    main()
