"""Epic Games Store module – claims the weekly free games from epicgames.com."""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone

import httpx
import nodriver as uc
import pyotp
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type

from src.core.claimer import BaseClaimer, now_str, filenamify
from src.core.browser_utils import safe_eval, dismiss_blockers, click_by_text, frame_eval, wait_until
from src.core.config import cfg
from src.core.database import async_session, get_or_create
from src.core.notifier import notify, format_game_list

logger = logging.getLogger("fgc.epic")

# URL of Epic's free games page (where we look for available free games)
URL_CLAIM = "https://store.epicgames.com/en-US/free-games"

# Login page URL — includes a redirect back to the free games page after login
URL_LOGIN = (
    "https://www.epicgames.com/id/login?lang=en-US"
    "&noHostRedirect=true&redirectUrl=" + URL_CLAIM
)


class RetryableClaimError(Exception):
    """Raised for transient errors (e.g. 5xx, mid-flow redirects) to trigger tenacity retry."""
    pass


class EpicGamesClaimer(BaseClaimer):
    store_name = "epic"

    async def run(self) -> None:
        """Main entry point: detect free games and claim them."""
        logger.debug("Starting Epic Games claiming flow")
        fallback_user = cfg.eg_email or self.get_fallback_user()
        self.user = fallback_user

        try:
            await self.clear_login_issue(fallback_user)

            # Epic REQUIRES a visible browser window (headful mode).
            # Running headless triggers captcha challenges from their anti-bot system.
            # GPU flags are needed so that WebGL reports a real GPU, not a software renderer.
            await self.start_browser(
                force_headful=True,
                extra_args=[
                    "--ignore-gpu-blocklist",   # Force GPU acceleration even if blocked
                    "--enable-unsafe-webgpu",    # Enable WebGPU hardware acceleration
                ],
            )
            # Set cookies via CDP Network domain to bypass age gates and cookie consent popups
            await self._set_cookies()
            await self.page.get(URL_CLAIM)
            await self.sleep(3)

            # Step 1: Make sure we are logged in
            await self._ensure_logged_in()

            if self.user:
                await self.clear_login_issue(self.user)

            # Step 2: Find which games are currently free
            free_games = await self._detect_free_games()
            if not free_games:
                logger.info("No free games found to claim.")
                return

            links = []
            for game in free_games:
                url = game["url"]
                title = game["title"]

                # Clean up title if API missed it (DOM fallback)
                if title == "Unknown":
                    game_id = url.rstrip('/').split('/')[-1]
                    title = game_id.replace('-', ' ')
                    title = re.sub(r' [0-9a-fA-F]{6}$', '', title)
                    title = title.title()
                    game["title"] = title

                links.append(f"  • [bold cyan]{game['title']}[/bold cyan] 🔗 {url}")

            logger.info(
                "🎮 [bold magenta]Found %d free game(s) to claim:[/bold magenta]\n%s",
                len(free_games),
                "\n".join(links),
            )

            # --- Claim each game with individual isolation ---
            for game in free_games:
                try:
                    await self._claim_game(game)
                except Exception as exc:
                    logger.exception("Failed to claim '%s': %s", game.get("title"), exc)

        except Exception as exc:
            logger.exception("Fatal error in Epic claimer")
            await self.report_login_issue(self.user or fallback_user, str(exc))
            if cfg.notify_errors:
                await notify(f"epic-games failed: {exc}")
        finally:
            logger.info("Epic Games claimer finished.")
            await self.close_browser()

    # ------------------------------------------------------------------
    # Cookies
    # ------------------------------------------------------------------

    async def _set_cookies(self) -> None:
        """Pre-set cookies via CDP to skip cookie consent popup and age verification dialogs."""
        await self.set_cookies([
            {
                "name": "OptanonAlertBoxClosed",
                "value": datetime.now(timezone.utc).isoformat(),
                "domain": ".epicgames.com",
                "path": "/",
                "secure": True,
            },
            {
                "name": "HasAcceptedAgeGates",
                "value": "USK:9007199254740991,general:18,EPIC SUGGESTED RATING:18",
                "domain": "store.epicgames.com",
                "path": "/",
                "secure": True,
            },
        ])

    # ------------------------------------------------------------------
    # Login
    # ------------------------------------------------------------------

    async def _wait_for_cloudflare(self, timeout: float = 20.0) -> None:
        """Wait for Cloudflare Turnstile ('Just a moment...' / 'One more step') to clear."""
        import time
        start = time.monotonic()
        while (time.monotonic() - start) < timeout:
            await self.sleep(2)
            state = await safe_eval(
                self.page,
                """
                (() => {
                    const t = (document.title || '').toLowerCase();
                    const b = (document.body?.innerText || '').toLowerCase();
                    if (!t && !b) return 'loading';
                    if (t.includes('just a moment') || b.includes('one more step') || b.includes('complete a security check')) {
                        return 'challenge';
                    }
                    return 'ready';
                })()
                """,
                timeout=5.0,
            )
            if state == "ready":
                return

    async def _ensure_logged_in(self) -> None:
        """Check if we're logged into Epic. If not, try automatic login or VNC fallback."""
        await self.page.get("https://store.epicgames.com/")
        await self._wait_for_cloudflare()

        async def _is_logged_in() -> bool:
            """Check login via authoritative DOM attributes, avatar shadow root, and CDP session cookies."""
            # 1. Check DOM signals first (if egs-navigation explicitly says isloggedin='false', we are not logged in)
            dom_status = await safe_eval(
                self.page,
                """
                (() => {
                    const nav = document.querySelector('egs-navigation');
                    if (nav) {
                        const isLogged = nav.getAttribute('isloggedin');
                        if (isLogged === 'true') return 'true';
                        if (isLogged === 'false') return 'false';

                        // Check inside shadowRoot for avatar vs sign-in
                        const root = nav.shadowRoot;
                        if (root) {
                            const avatar = root.querySelector('img[alt*="avatar"], [class*="avatar"], [class*="user"]');
                            if (avatar) return 'true';
                            const text = (root.innerHTML || '').toLowerCase();
                            if (text.includes('sign in') || text.includes('sign_in')) return 'false';
                        }
                    }

                    // Top-level document avatar check
                    const avatar = document.querySelector('[data-testid="avatar"], .user-avatar, img[alt*="Avatar"]');
                    if (avatar) return 'true';

                    // If a prominent sign in link is found in header, we are not logged in
                    const signIn = document.querySelector('a[href*="/id/login"], a[href*="/login"]');
                    if (signIn && signIn.offsetParent !== null) return 'false';

                    return 'unknown';
                })()
                """,
                timeout=10.0,
            )
            if dom_status == "true":
                return True
            if dom_status == "false":
                return False

            # 2. Fallback to store-specific session cookies when egs-navigation isn't rendered
            try:
                cookies = await self.page.send(uc.cdp.network.get_cookies(urls=["https://store.epicgames.com"]))
                cookie_names = {c.name for c in cookies}
                if "EPIC_BEARER_TOKEN" in cookie_names or "EPIC_EG1" in cookie_names or "EPIC_SESSION_AP" in cookie_names:
                    return True
            except Exception:
                pass

            return False

        async def _get_display_name() -> str:
            """Extract display name from navigation component for logging."""
            val = await safe_eval(
                self.page,
                """
                (() => {
                    const nav = document.querySelector('egs-navigation');
                    if (nav) {
                        const name = nav.getAttribute('displayname');
                        if (name) return name;
                    }
                    return '';
                })()
                """,
                timeout=5.0,
            )
            return val.strip() if isinstance(val, str) else ""

        for _ in range(3):
            if await _is_logged_in():
                disp = await _get_display_name()
                self.user = cfg.eg_email or disp or "EpicUser"
                self.log_signed_in(disp or self.user)
                return
            await self.sleep(2)

        email, password = cfg.eg_email, cfg.eg_password

        if self.manual_login or not email or not password:
            if self.manual_login:
                logger.info("Manual login mode active. Navigating directly to Epic login page for VNC login...")
            else:
                logger.warning("EG_EMAIL / EG_PASSWORD missing. Proceeding to login page for manual VNC login...")
            await self._navigate_organically_to_login()
            logged_in = await self._wait_for_vnc_login(_is_logged_in)
            if not logged_in:
                logger.warning("VNC login timed out – skipping.")
                return

            disp = await _get_display_name()
            self.user = cfg.eg_email or disp or "EpicUser"
            self.log_signed_in(disp or self.user)
            return

        # Automated stealth login loop
        for attempt in range(3):
            logger.warning("Not signed in – attempting automated login (attempt %d/3)…", attempt + 1)
            if attempt > 0:
                await self.page.get("https://store.epicgames.com/")
                await self.sleep(3)

            await self._navigate_organically_to_login()
            await self.sleep(3)
            await self._do_stealth_login()

            for wait_sec in range(120):
                cur_url = str(await safe_eval(self.page, "window.location.href", timeout=5.0) or self.page.url or "")
                if cur_url.startswith("https://store.epicgames.com"):
                    break

                if "switch-account" in cur_url:
                    clicked_acc = await safe_eval(
                        self.page,
                        """
                        (() => {
                            const acc = document.querySelector('[id^="account-"][role="button"]');
                            if (acc) { acc.click(); return true; }
                            return false;
                        })()
                        """,
                        timeout=5.0,
                    )
                    if clicked_acc:
                        logger.info("Confirmed saved Epic account on switch-account screen.")
                        await self.sleep(4)
                        continue

                if "login/review" in cur_url:
                    logger.info("Account review interstitial detected, auto-confirming...")
                    try:
                        await safe_eval(
                            self.page,
                            """
                            (() => {
                                const btns = [...document.querySelectorAll('button')];
                                const btn = btns.find(b => b.innerText && b.innerText.toLowerCase().includes('yes, continue'));
                                if (btn) { btn.click(); return true; }
                                return false;
                            })()
                            """,
                            timeout=5.0,
                        )
                        await self.sleep(3)
                    except Exception:
                        pass

                try:
                    await safe_eval(
                        self.page,
                        """
                        (() => {
                            const btns = [...document.querySelectorAll('button')];
                            const btn = btns.find(b => b.innerText && b.innerText.toLowerCase().includes('maybe later'));
                            if (btn) { btn.click(); return true; }
                            return false;
                        })()
                        """,
                        timeout=5.0,
                    )
                except Exception:
                    pass

                if wait_sec == 3:
                    logger.warning("Waiting for login to finish. If Captcha appeared, solve it via VNC! (2 min limit)")
                await self.sleep(1)

            await self.page.get(URL_CLAIM)
            await self.sleep(3)
            if await _is_logged_in():
                disp = await _get_display_name()
                self.user = cfg.eg_email or disp or "EpicUser"
                self.log_signed_in(disp or self.user)
                return

        logger.warning("Automated login failed after 3 attempts. Falling back to VNC manual login...")
        await self._navigate_organically_to_login()
        logged_in = await self._wait_for_vnc_login(_is_logged_in)
        if not logged_in:
            logger.warning("VNC login timed out – skipping.")
            raise RuntimeError("Automated login and VNC fallback failed.")

        disp = await _get_display_name()
        self.user = cfg.eg_email or disp or "EpicUser"
        self.log_signed_in(disp or self.user)

    async def _navigate_organically_to_login(self) -> None:
        """Navigates to the login page mimicking a click from the store, preserving Referer headers."""
        try:
            await self.page.evaluate(f"window.location.href = '{URL_LOGIN}'")
        except Exception:
            await self.page.get(URL_LOGIN)

    async def _do_stealth_login(self) -> None:
        """Fill in email and password using browser-native methods, or confirm saved account."""
        await self._wait_for_cloudflare()

        # Check if Epic redirected to the "Welcome back / Confirm Your Account" account switcher
        for _ in range(5):
            clicked_saved = await safe_eval(
                self.page,
                """
                (() => {
                    const acc = document.querySelector('[id^="account-"][role="button"]');
                    if (acc) { acc.click(); return acc.getAttribute('aria-label') || acc.id; }
                    return null;
                })()
                """,
                timeout=5.0,
            )
            if clicked_saved:
                logger.info("Clicked saved Epic account '%s' on account switcher.", clicked_saved)
                await self.sleep(4)
                return
            has_email = await safe_eval(self.page, "!!document.querySelector('#email')", timeout=3.0)
            if has_email:
                break
            await self.sleep(1)

        email = cfg.eg_email.strip() if cfg.eg_email else ""
        password = cfg.eg_password.strip() if cfg.eg_password else ""

        email_input = await self.page.find("#email", timeout=10)
        if email_input:
            await email_input.click()
            await self.sleep(1.5)

            current_val = await safe_eval(self.page, 'document.querySelector("#email")?.value', timeout=5.0)
            if not current_val or current_val.lower() != email.lower():
                if current_val:
                    await email_input.clear_input()
                    await self.sleep(0.5)
                await email_input.click()
                await email_input.send_keys(email)
                await self.sleep(0.5)

            continue_btn = await self.page.find("#continue", timeout=5)
            if continue_btn:
                await continue_btn.click()
                await self.sleep(3.0)

        password_input = await self.page.find("#password", timeout=15)
        if password_input:
            for fill_attempt in range(5):
                await password_input.click()
                await self.sleep(1.0)

                current_val = await safe_eval(self.page, 'document.querySelector("#password")?.value', timeout=5.0)
                if current_val and current_val == password:
                    break

                try:
                    await password_input.clear_input()
                except Exception:
                    pass
                await self.sleep(0.5)
                await password_input.click()
                await password_input.send_keys(password)
                await self.sleep(1.0)

                current_val = await safe_eval(self.page, 'document.querySelector("#password")?.value', timeout=5.0)
                if current_val and current_val == password:
                    break
            else:
                await safe_eval(
                    self.page,
                    f"""
                    (() => {{
                        const el = document.querySelector("#password");
                        if (el) {{
                            el.focus();
                            el.value = {json.dumps(password)};
                            el.dispatchEvent(new Event('input', {{ bubbles: true }}));
                            el.dispatchEvent(new Event('change', {{ bubbles: true }}));
                        }}
                    }})()
                    """,
                    timeout=5.0,
                )
                await self.sleep(0.5)

        try:
            is_checked = await safe_eval(self.page, 'document.querySelector("#rememberMe")?.checked', timeout=5.0)
            if not is_checked:
                remember_label = await self.page.find("label[for='rememberMe']", timeout=2)
                if remember_label:
                    await remember_label.click()
                    await self.sleep(0.5)
        except Exception:
            pass

        final_pass_len = await safe_eval(self.page, 'document.querySelector("#password")?.value?.length || 0', timeout=5.0)
        if password and final_pass_len == 0:
            logger.error("Password field is still empty right before sign-in! Aborting click to avoid premature submit.")
        else:
            sign_in_btn = await self.page.find("#sign-in", timeout=5)
            if sign_in_btn:
                await self.sleep(0.5)
                await sign_in_btn.click()
                await self.sleep(3)

        if cfg.eg_otpkey:
            await self.sleep(3)
            try:
                otp_input = await self.page.find('input[name="code-input-0"]', timeout=5)
                if otp_input:
                    otp_code = pyotp.TOTP(cfg.eg_otpkey).now()
                    logger.debug("Entering MFA code")
                    await otp_input.clear_input()
                    await self.sleep(0.5)
                    await otp_input.send_keys(otp_code)
                    await self.sleep(1)
                    submit = await self.page.find('button[type="submit"]', timeout=5)
                    if submit:
                        await submit.click()
                        await self.sleep(3)
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Detect free games
    # ------------------------------------------------------------------

    _PROMO_API = (
        "https://store-site-backend-static.ak.epicgames.com"
        "/freeGamesPromotions?locale=en-US&country=US&allowCountries=US"
    )

    async def _detect_free_games(self) -> list[dict]:
        """Find currently free games — tries the API first, falls back to page scraping."""
        games = await self._detect_free_games_api()
        if games:
            return games
        logger.warning("API detection returned 0 games, falling back to DOM scraping.")
        return await self._detect_free_games_dom()

    async def _detect_free_games_api(self) -> list[dict]:
        """Query Epic's public API to find which games are currently 100% off (free)."""
        try:
            async with httpx.AsyncClient(timeout=15) as client:
                resp = await client.get(self._PROMO_API)
                resp.raise_for_status()
                data = resp.json()

            elements = data.get("data", {}).get("Catalog", {}).get("searchStore", {}).get("elements", [])
            now = datetime.now(timezone.utc)
            free_games: list[dict] = []

            for el in elements:
                promos = el.get("promotions")
                if not promos:
                    continue
                offers = promos.get("promotionalOffers", [])
                if not offers:
                    continue

                is_free_now = False
                for group in offers:
                    for offer in group.get("promotionalOffers", []):
                        discount = offer.get("discountSetting", {}).get("discountPercentage")
                        start = offer.get("startDate", "")
                        end = offer.get("endDate", "")
                        if discount is not None and discount == 0:
                            try:
                                start_dt = datetime.fromisoformat(start.replace("Z", "+00:00"))
                                end_dt = datetime.fromisoformat(end.replace("Z", "+00:00"))
                                if start_dt <= now <= end_dt:
                                    is_free_now = True
                            except (ValueError, TypeError):
                                is_free_now = True

                if not is_free_now:
                    continue

                url = self._build_game_url(el)
                if url and not any(g["url"] == url for g in free_games):
                    title = el.get("title", "Unknown")
                    namespace = el.get("namespace")
                    offer_id = el.get("id")
                    purchase_url = None
                    if namespace and offer_id:
                        purchase_url = f"https://store.epicgames.com/purchase?offers=1-{namespace}-{offer_id}"

                    free_games.append({
                        "url": url,
                        "title": title,
                        "namespace": namespace,
                        "offer_id": offer_id,
                        "purchase_url": purchase_url,
                    })

            return free_games
        except Exception:
            logger.exception("Failed to fetch free games from API")
            return []

    @staticmethod
    def _build_game_url(element: dict) -> str | None:
        """Build store URL from slug fields. Handles /bundles/ for BUNDLE offers."""
        offer_type = str(element.get("offerType") or "").upper()
        base = "https://store.epicgames.com/en-US/bundles/" if offer_type == "BUNDLE" else "https://store.epicgames.com/en-US/p/"

        # 1. offerMappings
        offer_mappings = element.get("offerMappings") or []
        if offer_mappings:
            slug = offer_mappings[0].get("pageSlug")
            if slug:
                return base + slug

        # 2. catalogNs.mappings
        cat_mappings = (element.get("catalogNs") or {}).get("mappings") or []
        if cat_mappings:
            slug = cat_mappings[0].get("pageSlug")
            if slug:
                return base + slug

        # 3. productSlug
        product_slug = element.get("productSlug")
        if product_slug:
            return base + product_slug

        # 4. urlSlug (fallback)
        url_slug = element.get("urlSlug")
        if url_slug:
            return base + url_slug

        return None

    async def _detect_free_games_dom(self) -> list[dict]:
        """Fallback: scrape free-games page DOM strictly for 'Free Now' offers."""
        await self.sleep(3)
        raw = await safe_eval(
            self.page,
            """
            (() => {
                const results = [];
                // Look for cards whose text strictly includes 'Free Now' (ignore upcoming 'Free Jan 12' or 'Coming Soon')
                document.querySelectorAll('a[href*="/p/"], a[href*="/bundles/"]').forEach(a => {
                    const text = (a.textContent || '').replace(/\\s+/g, ' ');
                    if (/Free\\s+Now/i.test(text) && !/Coming\\s+Soon/i.test(text)) {
                        const href = a.getAttribute('href');
                        if (href && !results.includes(href)) results.push(href);
                    }
                });
                return results.map(h => {
                    if (typeof h !== 'string') return null;
                    return h.startsWith('http') ? h : 'https://store.epicgames.com' + h;
                }).filter(Boolean);
            })()
            """,
            timeout=15.0,
        )

        if not raw or not isinstance(raw, list):
            return []

        free_games = []
        for u in raw:
            if isinstance(u, str):
                free_games.append({"url": u, "title": "Unknown", "purchase_url": None})
        return free_games

    # ------------------------------------------------------------------
    # Claim a single game
    # ------------------------------------------------------------------

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(min=3, max=15),
        retry=retry_if_exception_type(RetryableClaimError),
        reraise=True,
    )
    async def _claim_game(self, game: dict | str) -> None:
        """Claim a single free game, using direct checkout as primary path and product page as fallback."""
        if isinstance(game, str):
            url = game
            title = url.rstrip("/").split("/")[-1]
            purchase_url = None
        else:
            url = game["url"]
            title = game.get("title", url.rstrip("/").split("/")[-1])
            purchase_url = game.get("purchase_url")

        game_id = url.rstrip("/").split("/")[-1]
        user_key = cfg.eg_email or self.user or "EpicUser"

        # Check DB status
        async with async_session() as session:
            obj, created = await get_or_create(
                session,
                store="epic",
                user=user_key,
                game_id=game_id,
                title=title,
                url=url,
                status="unknown",
            )
            if not created and obj.status in ("claimed", "failed:region", "failed:requires-base-game"):
                logger.info("Skipping '%s' (status: %s)", title, obj.status)
                return

        logger.info("🎯 Attempting to claim: [bold cyan]%s[/bold cyan]", title)

        # ── Product page flow (avoids Cloudflare challenge from unreferenced /purchase navigation) ──
        claim_outcome = await self._claim_via_product_page(title, url)

        # ── Authoritative Verification ──
        verified = await self._verify_ownership(url)
        final_status = "claimed" if verified else (claim_outcome or "failed")

        async with async_session() as session:
            obj, _ = await get_or_create(
                session,
                store="epic",
                user=user_key,
                game_id=game_id,
                title=title,
                url=url,
                status=final_status,
            )
            obj.status = final_status
            await session.commit()

        if verified:
            logger.info("✓ [bold green]Authoritatively verified in library:[/bold green] %s", title)
            self.notify_games.append({"title": title, "url": url, "status": "claimed"})
        elif final_status.startswith("failed:"):
            logger.warning("Claim outcome for '%s': %s", title, final_status)
            self.notify_games.append({"title": title, "url": url, "status": final_status})
        else:
            logger.warning("✗ Claim failed to verify for '%s'. Saving screenshot.", title)
            await self.take_screenshot(f"epic_failed_{filenamify(title)}")
            self.notify_games.append({"title": title, "url": url, "status": "failed"})

    async def _claim_via_product_page(self, title: str, url: str) -> str:
        """Product page flow: navigate to page, dismiss gates, click 'Get', run checkout machine."""
        await self.page.get(url)
        await self._wait_for_cloudflare()
        await self.sleep(2)

        # Age gate / mature content
        await click_by_text(
            self.page,
            ["continue", "view product"],
            exact=True,
            selector="button, [role='button']",
            timeout=5.0,
        )

        # Wait up to 10s for the CTA button to finish loading
        for _ in range(10):
            cta_ready = await safe_eval(
                self.page,
                """
                (() => {
                    const btns = [...document.querySelectorAll('button, [data-testid="purchase-cta-button"]')];
                    return btns.some(b => {
                        const t = (b.textContent || '').replace(/\\s+/g, ' ').trim().toLowerCase();
                        return t === 'in library' || t === 'owned' || t === 'get' || t === 'get it free' || t === 'add to library' || t.includes('requires base game');
                    });
                })()
                """,
                timeout=5.0,
            )
            if cta_ready:
                break
            await self.sleep(1)

        # Check if already owned
        is_owned = await safe_eval(
            self.page,
            """
            (() => {
                const btns = [...document.querySelectorAll('button, [data-testid="purchase-cta-button"]')];
                return btns.some(b => {
                    const t = (b.textContent || '').replace(/\\s+/g, ' ').trim().toLowerCase();
                    return t === 'in library' || t === 'owned';
                });
            })()
            """,
            timeout=5.0,
        )
        if is_owned:
            return "claimed"

        # Click exact "Add to library" / "Get" / "Get It Free"
        clicked_get = await click_by_text(
            self.page,
            ["add to library", "get", "get it free"],
            exact=True,
            selector="button, [role='button']",
            timeout=8.0,
        )
        if not clicked_get:
            # Check 500 error on product page
            body = await safe_eval(self.page, "document.body?.innerText || ''", timeout=5.0) or ""
            if "500" in body or "unexpected error" in body.lower():
                raise RetryableClaimError(f"Epic 500 error on {url}")
            logger.warning("Could not find 'Get' button for '%s'", title)
            await self.take_screenshot(f"epic_nobutton_{filenamify(title)}")
            return "failed:no_button"

        logger.info("Clicked '%s' button on product page for '%s'", clicked_get, title)
        await self.sleep(3)
        return await self._run_checkout_state_machine(title, url)

    async def _run_checkout_state_machine(self, title: str, product_url: str) -> str:
        """Unified checkout state machine handling top-level checkout and OOP iframe overlays.

        Handles:
          - EULA checkbox + "I Accept" / "I Agree"
          - "Place Order" / "Add to library"
          - Device unsupported warnings ("Continue")
          - Parental PIN
          - Region locks & base game requirements
          - Success confirmations
        """
        logger.debug("Entering checkout state machine for '%s'...", title)

        for attempt in range(30):
            current_url = self.page.url

            # Redirected to login mid-claim
            if "/id/login" in current_url:
                logger.warning("Encountered login redirect during checkout for '%s'. Re-ensuring login...", title)
                await self._ensure_logged_in()
                raise RetryableClaimError("Redirected to login mid-checkout")

            # Check for 5xx errors
            body_text = (await safe_eval(self.page, "document.body?.innerText || ''", timeout=8.0) or "").lower()
            if "500" in body_text and "error" in body_text:
                raise RetryableClaimError("Epic 500 server error in checkout")

            # Check region lock
            if "unavailable in your region" in body_text or "not available in your region" in body_text:
                logger.warning("'%s' is region-locked in your account's region.", title)
                await self.take_screenshot(f"epic_region_{filenamify(title)}")
                return "failed:region"

            # Check base game requirement
            if "requires a base game" in body_text or "requires base game" in body_text:
                logger.warning("'%s' requires a base game.", title)
                return "failed:requires-base-game"

            # Check success condition on top page
            if (
                "thanks for your order" in body_text
                or "thank you for buying" in body_text
                or "it's all yours" in body_text
                or "thank you for your purchase" in body_text
            ):
                logger.info("Checkout confirmation detected on top-level page for '%s'!", title)
                await click_by_text(
                    self.page,
                    ["continue browsing", "continue", "done"],
                    exact=False,
                    selector="button, a, [role='button']",
                    timeout=5.0,
                )
                return "claimed"

            # Check if button on product page already flipped to 'In Library' / 'Owned'
            if attempt >= 1:
                now_owned = await safe_eval(
                    self.page,
                    """
                    (() => {
                        const hasIframe = !!document.querySelector('#webPurchaseContainer iframe');
                        if (hasIframe) return false;
                        const btns = [...document.querySelectorAll('button, [data-testid="purchase-cta-button"]')];
                        return btns.some(b => {
                            const t = (b.textContent || '').replace(/\\s+/g, ' ').trim().toLowerCase();
                            return t === 'in library' || t === 'owned';
                        });
                    })()
                    """,
                    timeout=5.0,
                )
                if now_owned:
                    logger.info("Product page button flipped to 'In Library' for '%s'!", title)
                    return "claimed"

            # Handle parental PIN
            if cfg.eg_parentalpin:
                pin_entered = await safe_eval(
                    self.page,
                    f"""
                    (() => {{
                        const inp = document.querySelector('input.payment-pin-code__input, input[type="password"]');
                        if (inp && inp.offsetParent !== null) {{
                            inp.focus();
                            inp.value = {json.dumps(cfg.eg_parentalpin)};
                            inp.dispatchEvent(new Event('input', {{ bubbles: true }}));
                            inp.dispatchEvent(new Event('change', {{ bubbles: true }}));
                            return true;
                        }}
                        return false;
                    }})()
                    """,
                    timeout=5.0,
                )
                if pin_entered:
                    await click_by_text(
                        self.page,
                        ["continue", "submit"],
                        exact=False,
                        selector="button, [role='button']",
                        timeout=5.0,
                    )

            # EULA acceptance checkbox
            await safe_eval(
                self.page,
                """
                (() => {
                    const cb = document.querySelector('input#agree, input[type="checkbox"]');
                    if (cb && !cb.checked && cb.offsetParent !== null) cb.click();
                })()
                """,
                timeout=5.0,
            )

            # Click action buttons across main doc and iframe targets via click_by_text
            # Priority:
            # 1. Device unsupported warning: Continue / Yes, buy now
            # 2. Terms agreement: I Accept / I Agree / Accept
            # 3. Checkout confirmation: Add to library / Place Order
            clicked_cont = await click_by_text(
                self.page,
                ["continue", "yes, buy now"],
                exact=True,
                selector="button, [role='button']",
                browser=self.browser,
                timeout=6.0,
            )
            if clicked_cont:
                logger.info("Clicked '%s' dialog in checkout flow for '%s'", clicked_cont, title)
                await self.sleep(2)

            clicked_accept = await click_by_text(
                self.page,
                ["i accept", "i agree", "accept", "agree"],
                exact=True,
                selector="button, [role='button']",
                browser=self.browser,
                timeout=6.0,
            )
            if clicked_accept:
                logger.info("Clicked '%s' agreement in checkout flow for '%s'", clicked_accept, title)
                await self.sleep(2)

            clicked_action = await click_by_text(
                self.page,
                ["add to library", "place order", "order now", "buy now"],
                exact=False,
                selector="button, [role='button']",
                browser=self.browser,
                timeout=6.0,
            )
            if clicked_action:
                logger.info("Clicked '%s' in checkout flow for '%s'", clicked_action, title)
                await self.sleep(2)

            await self.sleep(1.5)

        logger.warning("Checkout state machine timed out after 45s for '%s'", title)
        await self.take_screenshot(f"epic_timeout_{filenamify(title)}")
        return "failed:timeout"

    async def _verify_ownership(self, product_url: str) -> bool:
        """Reload the product page and authoritatively check for 'In Library' or 'Owned' status."""
        try:
            await self.page.get(product_url)
            await self._wait_for_cloudflare()
            await self.sleep(2)

            return bool(
                await safe_eval(
                    self.page,
                    """
                    (() => {
                        const allBtns = [...document.querySelectorAll('button, [data-testid="purchase-cta-button"]')];
                        return allBtns.some(b => {
                            const t = (b.textContent || '').trim().toLowerCase();
                            return t === 'in library' || t === 'owned';
                        });
                    })()
                    """,
                    timeout=10.0,
                )
            )
        except Exception as e:
            logger.debug("Verification check error: %s", e)
            return False


async def claim_epic(manual_login: bool = False) -> dict:
    """Convenience entry point."""
    claimer = EpicGamesClaimer(manual_login=manual_login)
    await claimer.run()
    return {"store": "Epic Games", "user": claimer.user, "games": claimer.notify_games}
