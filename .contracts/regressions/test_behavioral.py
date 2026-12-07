"""L3 Behavioral witness: full new integration/vault/source tests + full existing JobHunt pytest suite."""
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REQUIRED_TESTS = [
    ROOT / "tests" / "test_unbrowse_integration.py",
    ROOT / "tests" / "test_vault_password_manager.py",
    ROOT / "tests" / "test_extra_sites.py",
]


def main() -> None:
    for p in REQUIRED_TESTS:
        assert p.is_file(), f"Missing required test suite: {p}"
    cmd = [sys.executable, "-m", "pytest", "-q", "--tb=short"]
    res = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True)
    sys.stdout.write(res.stdout[-4000:])
    if res.stderr:
        sys.stderr.write(res.stderr[-2000:])
    assert res.returncode == 0, f"pytest exited {res.returncode}"
    summary = next((ln.strip() for ln in reversed(res.stdout.splitlines()) if "passed" in ln), "ok")
    print(f"BEHAVIORAL_WITNESS_OK summary={summary}")


if __name__ == "__main__":
    main()
