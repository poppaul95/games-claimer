"""Base claimer – the foundation that all store modules build on.

This file contains the BaseClaimer class which provides shared functionality
that every store claimer (Steam, Epic, Prime Gaming, GOG) inherits:

  - Browser management: Launches Google Chrome with stealth anti-detection patches
    so websites don't realise they're talking to an automated bot.
  - Session persistence: Each store gets its own browser profile directory, so
    cookies and login sessions survive Docker container restarts.
  - Screenshot capture: Can save screenshots for debugging or notifications.
  - VNC login fallback: If automatic login fails, waits for you to log in
    manually through the VNC web interface.

The stealth JavaScript patches (injected before any page loads) spoof:
  - navigator.webdriver (hides automation flag)
  - WebGL renderer (fakes a real GPU to avoid captcha)
  - Browser plugins, languages, hardware specs (mimics a real desktop PC)
  - Passkeys (prevents passkey dialogs from blocking login forms)
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from datetime import datetime, timezone

import nodriver as uc

import src.core.browser_utils  # noqa: F401 – ensures uc.Tab.evaluate patch is applied
from src.core.config import cfg

logger = logging.getLogger("fgc.claimer")


def now_str() -> str:
    """Return a human-readable UTC timestamp string."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def filenamify(s: str) -> str:
    """Sanitise a string for use as a filename."""
    import re
    return re.sub(r'[^a-zA-Z0-9 _\-.]', '_', s.replace(":", "."))


class BaseClaimer:
    """Abstract base for all store claimers.

    Subclasses must implement:
        ``store_name``  – class-level string (e.g. ``"epic"``)
        ``run()``       – main claiming coroutine
    """

    store_name: str = "base"

    @property
    def logger(self):
        return logging.getLogger(f"fgc.{self.store_name}")

    def __init__(self, manual_login: bool = False) -> None:
        self.browser: uc.Browser | None = None
        self.page: uc.Tab | None = None
        self.user: str | None = None
        self.notify_games: list[dict] = []
        self.manual_login: bool = manual_login

    def get_fallback_user(self) -> str:
        if self.store_name == "epic":
            return cfg.eg_email or "EpicUser"
        elif self.store_name == "gog":
            return cfg.gog_email or "GOGUser"
        elif self.store_name == "prime":
            return cfg.pg_email or "PrimeUser"
        elif self.store_name == "steam":
            return cfg.steam_username or "SteamUser"
        return "UnknownUser"

    async def clear_login_issue(self, user: str) -> None:
        try:
            from src.core.database import async_session, ClaimedGame
            from sqlalchemy import delete
            async with async_session() as session:
                stmt = delete(ClaimedGame).where(
                    ClaimedGame.store == self.store_name,
                    ClaimedGame.user == user,
                    ClaimedGame.game_id == "login_issue"
                )
                await session.execute(stmt)
                await session.commit()
        except Exception:
            self.logger.exception("Failed to clear login issue in database")

    async def report_login_issue(self, user: str, error_message: str) -> None:
        try:
            from src.core.database import async_session, ClaimedGame
            await self.clear_login_issue(user)
            async with async_session() as session:
                obj = ClaimedGame(
                    store=self.store_name,
                    user=user,
                    game_id="login_issue",
                    title=f"{self.store_name.title()} Login Failed",
                    url=None,
                    status=f"failed: login issue ({error_message})",
                )
                session.add(obj)
                await session.commit()
        except Exception:
            self.logger.exception("Failed to write login issue to database")

        # Append to notify_games so summary notifications get it
        self.notify_games.append({
            "title": f"{self.store_name.title()} Login Failed",
            "url": None,
            "status": f"failed: login issue ({error_message})"
        })

    # ------------------------------------------------------------------
    # Browser lifecycle
    # ------------------------------------------------------------------

    # Stealth JS injected BEFORE every page load via CDP
    # Keeps native Linux Chrome fingerprint intact so Cloudflare Turnstile passes,
    # while disabling WebAuthn passkey prompts that block automated login.
    _STEALTH_JS = """
    // --- Disable passkeys (prevents passkey dialogs blocking login) ---
    if (navigator.credentials) {
        navigator.credentials.create = async () => Promise.reject(
            new Error('Passkeys disabled')
        );
        navigator.credentials.get = async () => Promise.reject(
            new Error('Passkeys disabled')
        );
    }
    if (window.PublicKeyCredential) {
        PublicKeyCredential.isUserVerifyingPlatformAuthenticatorAvailable = async () => false;
        PublicKeyCredential.isConditionalMediationAvailable = async () => false;
    }
    """

    async def start_browser(
        self,
        *,
        force_headful: bool = False,
        extra_args: list[str] | None = None,
    ) -> uc.Browser:
        """Launch a nodriver browser instance with full stealth.

        Args:
            force_headful: If True, always run with a visible window
                           (Epic needs this to avoid captcha).
            extra_args: Additional Chromium flags.
        """
        import shutil

        # Ensure persistent browser profile directory exists (per store)
        store_browser_dir = cfg.browser_dir / self.store_name
        store_browser_dir.mkdir(parents=True, exist_ok=True)

        # Disable Chrome's "Save password?" popup and leak detection by setting profile preferences
        prefs_dir = store_browser_dir / "Default"
        prefs_dir.mkdir(parents=True, exist_ok=True)
        prefs_file = prefs_dir / "Preferences"
        try:
            import json as _json
            prefs = {}
            if prefs_file.exists():
                prefs = _json.loads(prefs_file.read_text(encoding="utf-8"))
            prefs["credentials_enable_service"] = False
            prefs["credentials_enable_autosignin"] = False
            prefs.setdefault("profile", {})
            prefs["profile"]["password_manager_enabled"] = False
            prefs["profile"]["password_manager_leak_detection"] = False
            prefs.setdefault("translate", {})
            prefs["translate"]["enabled"] = False
            prefs_file.write_text(_json.dumps(prefs), encoding="utf-8")
        except Exception as e:
            self.logger.debug("Failed to seed Chrome preferences: %s", e)

        # Cleanup Chrome lock files to prevent crashes when container hostname changes
        # Note: We must use unlink(missing_ok=True) because these are often broken
        # symlinks pointing to non-existent PIDs, and .exists() evaluates to False for them!
        for lock_file in ["SingletonLock", "SingletonCookie", "SingletonSocket"]:
            lock_path = store_browser_dir / lock_file
            try:
                if lock_path.is_symlink() or lock_path.exists():
                    lock_path.unlink()
                    self.logger.debug("Removed old %s", lock_file)
            except Exception as e:
                self.logger.warning("Failed to remove %s: %s", lock_file, e)

        # Auto-detect chrome binary
        chrome_path = (
            shutil.which("google-chrome-stable")
            or shutil.which("google-chrome")
            or shutil.which("chromium-browser")
            or shutil.which("chromium")
        )
        self.logger.debug("Chrome: %s", chrome_path)

        headless = False if force_headful else (not cfg.show)

        # --- Browser args ---
        # IMPORTANT: Do NOT add `--disable-blink-features=AutomationControlled`
        # nodriver already handles this internally, and the flag itself is a
        # well-known signal that sophisticated anti-bot systems detect.
        args = [
            f"--window-size={cfg.width},{cfg.height}",
            "--hide-crash-restore-bubble",
            "--restore-last-session",
            "--lang=en-US",
            "--accept-lang=en-US,en;q=0.9",
            "--disable-dev-shm-usage",     # Docker shared memory fix
            "--disable-smooth-scrolling",  # CPU optimization
            "--disable-extensions",        # CPU optimization
            "--mute-audio",                # CPU optimization
            "--disable-background-networking",
            "--disable-background-timer-throttling",
            "--disable-backgrounding-occluded-windows",
            "--disable-breakpad",
            "--disable-component-update",
            "--disable-features=AudioServiceOutOfProcess,Translate,TranslateUI,WebAuthenticationConditionalUI,PasswordManagerPasskeys",
            "--disable-translate",
            "--disable-ipc-flooding-protection",
            "--disable-renderer-backgrounding",
            "--metrics-recording-only",
            "--no-first-run",
            "--password-store=basic",
            "--use-mock-keychain",
        ]
        # Only disable GPU when running headless (non-Epic).
        # For headful mode (Epic), GPU must stay enabled so that WebGL reports
        # hardware-accelerated rendering, which is checked by hCaptcha/anti-bot.
        if not force_headful:
            args.append("--disable-gpu")

        if extra_args:
            args.extend(extra_args)

        self.browser = await uc.start(
            headless=headless,
            sandbox=False,  # required when running as root in Docker
            browser_executable_path=chrome_path,
            browser_args=args,
            user_data_dir=str(store_browser_dir),
        )

        # Get the main tab
        self.page = await self.browser.get("about:blank")
        await self._setup_tab(self.page)

        self.log_browser_ready()
        return self.browser

    async def _setup_tab(self, tab: uc.Tab) -> None:
        """Inject passkey-disabling script into a tab without enabling detectable CDP domains."""
        try:
            await tab.send(
                uc.cdp.page.add_script_to_evaluate_on_new_document(
                    source=self._STEALTH_JS,
                )
            )
            self.logger.debug("Stealth JS injected via CDP.")
        except Exception:
            try:
                await tab.evaluate(self._STEALTH_JS)
            except Exception:
                pass

    async def set_cookies(self, cookies: list[dict]) -> None:
        """Set cookies via CDP Network.setCookies.

        Args:
            cookies: list of dicts with keys: name, value, domain, path, secure, httpOnly, sameSite
        """
        if not self.page:
            return
        try:
            cdp_cookies = []
            for c in cookies:
                same_site = None
                s = str(c.get("sameSite", "")).lower()
                if s == "lax":
                    same_site = uc.cdp.network.CookieSameSite.LAX
                elif s == "strict":
                    same_site = uc.cdp.network.CookieSameSite.STRICT
                elif s == "none":
                    same_site = uc.cdp.network.CookieSameSite.NONE

                cookie_param = uc.cdp.network.CookieParam(
                    name=c["name"],
                    value=c["value"],
                    domain=c.get("domain"),
                    path=c.get("path", "/"),
                    secure=c.get("secure", False),
                    http_only=c.get("httpOnly", False),
                    same_site=same_site,
                )
                cdp_cookies.append(cookie_param)
            await self.page.send(uc.cdp.network.set_cookies(cookies=cdp_cookies))
            self.logger.debug("Set %d cookies via CDP Network.setCookies", len(cdp_cookies))
        except Exception as e:
            self.logger.warning("Failed to set cookies via CDP: %s", e)

    def log_browser_ready(self) -> None:
        """Standardised log for browser ready state."""
        self.logger.info("🌐 [bold yellow]Browser ready[/bold yellow]")

    def log_signed_in(self, username: str | None = None) -> None:
        """Standardised log for successful login."""
        user = str(username or self.user or "unknown")
        if not self.user:
            self.user = user
        self.logger.info("🔓 [bold green]Signed in as:[/bold green] %s", user)

    async def close_browser(self) -> None:
        """Gracefully close the browser."""
        if self.browser:
            self.browser.stop()

    # ------------------------------------------------------------------
    # Screenshot helper
    # ------------------------------------------------------------------

    def screenshot_path(self, *parts: str) -> Path:
        """Build a screenshot path inside ``data/screenshots/<store>/``."""
        p = cfg.screenshots_dir / self.store_name
        p.mkdir(parents=True, exist_ok=True)
        return p.joinpath(*parts)

    async def take_screenshot(self, name: str) -> Path | None:
        """Take a screenshot and return its path."""
        if not self.page:
            return None
        p = self.screenshot_path(f"{filenamify(name)}.png")
        try:
            await self.page.save_screenshot(str(p))
            self.logger.debug("Screenshot saved: %s", p)
            return p
        except Exception:
            self.logger.exception("Failed to save screenshot")
            return None

    # ------------------------------------------------------------------
    # Utilities
    # ------------------------------------------------------------------

    async def wait_for(self, selector: str, timeout: int | None = None) -> uc.Element | None:
        """Wait for an element matching the CSS selector to appear."""
        timeout = timeout or (cfg.timeout // 1000)
        try:
            element = await self.page.find(selector, timeout=timeout)
            return element
        except Exception:
            return None

    async def _wait_for_vnc_login(self, check_fn, *, timeout: int | None = None, interval: int = 5, log_interval: int = 60, custom_msg: str | None = None) -> bool:
        """Wait for manual VNC login.
        
        Polls every `interval` seconds, but only logs a waiting message every `log_interval` seconds.
        """
        if timeout is None:
            timeout = 600 if self.manual_login else cfg.vnc_login_timeout
        from src.core.notifier import notify
        
        if custom_msg:
            msg = custom_msg
            self.logger.info(custom_msg.replace("**", "").replace("!", ""))
        else:
            if cfg.novnc_port:
                self.logger.info("Open http://%s:%s to login manually (waiting %ds).", cfg.vnc_ip, cfg.novnc_port, timeout)
                msg = f"**{self.store_name}** requires manual login! Open http://{cfg.vnc_ip}:{cfg.novnc_port} to login via VNC (waiting {timeout}s)."
            else:
                self.logger.info("Please login via VNC (waiting %ds).", timeout)
                msg = f"**{self.store_name}** requires manual login via VNC (waiting {timeout}s)."

        if cfg.notify_login_request:
            await notify(msg)

        elapsed = 0
        last_log = 0
        while elapsed < timeout:
            await asyncio.sleep(interval)
            elapsed += interval
            if await check_fn():
                return True
            
            if elapsed - last_log >= log_interval:
                last_log = elapsed
                remaining = timeout - elapsed
                if remaining > 0:
                    self.logger.info("Still waiting for login… %ds left.", remaining)
        return False

    async def sleep(self, seconds: float) -> None:
        """Async sleep wrapper."""
        await asyncio.sleep(seconds)

    # ------------------------------------------------------------------
    # Entry point (to be overridden)
    # ------------------------------------------------------------------

    async def run(self) -> None:
        """Override in subclasses to implement the claiming logic."""
        raise NotImplementedError
