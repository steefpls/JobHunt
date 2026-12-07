"""Opens the job-site browser (with a window) so you can log in yourself.

Run by the Accounts page as a separate process:  python -m jobhunt.login_browser <url> [<url> ...]
Log in (Singpass, 2FA, captchas all fine - it's you doing it), then close the
window. The session is saved in data/browser-profile and reused by hunts.
"""
import sys

from playwright.sync_api import sync_playwright

from . import paths
from .browser import USER_AGENT, prepare_profile


def main(urls: list[str]) -> None:
    prepare_profile(paths.browser_profile_dir())
    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(
            str(paths.browser_profile_dir()), headless=False, user_agent=USER_AGENT, no_viewport=True,
            args=["--disable-blink-features=AutomationControlled", "--start-maximized"])
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(urls[0] if urls else "about:blank")
        for url in urls[1:]:
            ctx.new_page().goto(url)
        # wait until every tab is closed (closing the window closes them all)
        while ctx.pages:
            try:
                ctx.pages[0].wait_for_event("close", timeout=0)
            except Exception:
                break
        try:
            ctx.close()
        except Exception:
            pass


def open_via_unbrowse(url: str, label: str = "") -> str:
    """Open ``url`` in the Unbrowse app window and wait for the owner to sign in."""
    from urllib.parse import urlparse
    from . import unbrowse_client
    rt = unbrowse_client.get_runtime(timeout=330.0)
    host = (urlparse(url).hostname or "").lower()
    b = rt.browser(goal=f"sign in to {label or host}", site=host)
    if b is None:
        raise RuntimeError("Unbrowse is not connected.")
    try:
        b.open(url)
        rep = b.ask_owner(f"Sign in to {label or host} so JobHunt can use your session.", timeout_s=300)
        return str(getattr(rep, "owner", "") or "no_answer")
    finally:
        try:
            b.close()
        except Exception:
            pass


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "--unbrowse":
        open_via_unbrowse(sys.argv[2], sys.argv[3] if len(sys.argv) > 3 else "")
    else:
        main(sys.argv[1:])
