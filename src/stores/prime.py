"""Prime Gaming (Amazon) module – claims free games from the Prime Gaming catalogue."""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone

import nodriver as uc
import pyotp

from src.core.claimer import BaseClaimer, now_str, filenamify
from src.core.browser_utils import safe_eval, dismiss_blockers, click_by_text, wait_until
from src.core.config import cfg
from src.core.database import async_session, get_or_create
from src.core.notifier import notify, format_game_list

logger = logging.getLogger("fgc.prime")

# Prime Gaming claims page URL (shows all available free games)
BASE_URL = "https://luna.amazon.com"
URL_CLAIM = f"{BASE_URL}/claims/home"

# Path to the JSON file where we export claimed games with codes
JSON_FILE = cfg._data_dir / "prime-gaming.json"


def _save_to_json(title: str, *, code: str = "", store: str = "", url: str = "", status: str = "") -> None:
    """Append/update a game entry in prime-gaming.json alongside the SQLite DB."""
    try:
        data: dict = {}
        if JSON_FILE.exists():
            data = json.loads(JSON_FILE.read_text(encoding="utf-8"))
        if title in data and data[title].get("code"):
            return
        data[title] = {
            "code": code,
            "store": store,
            "url": url,
            "status": status,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        JSON_FILE.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    except Exception:
        logger.debug("Failed to write to %s", JSON_FILE, exc_info=True)


class PrimeGamingClaimer(BaseClaimer):
    store_name = "prime"

    async def run(self) -> None:
        """Main entry point: find and claim free games from Prime Gaming."""
        logger.debug("Starting Prime Gaming claiming flow")
        fallback_user = cfg.pg_email or self.get_fallback_user()
        self.user = fallback_user

        try:
            await self.clear_login_issue(fallback_user)

            # Step 1: Open a browser and navigate to Prime Gaming claims page
            await self.start_browser()
            await self.page.get(URL_CLAIM)
            await self.sleep(4)

            # Step 2: Make sure we are logged into Amazon
            if not await self._ensure_logged_in():
                logger.error("Aborting Prime Gaming claim flow due to login failure.")
                await self.report_login_issue(fallback_user, "Failed to sign in")
                return

            if self.user:
                await self.clear_login_issue(self.user)

            # Step 3: Find and claim all available free games
            await self._claim_games_flow()

        except Exception as exc:
            logger.exception("Fatal error in Prime Gaming claimer")
            await self.report_login_issue(self.user or fallback_user, str(exc))
            if cfg.notify_errors:
                await notify(f"prime-gaming failed: {exc}")
        finally:
            try:
                await self._export_legacy_json()
            except Exception as e:
                logger.error("Failed to export legacy JSON: %s", e)

            # Deduplicate notify_games by title before finishing
            seen_titles = set()
            unique_notify = []
            for g in self.notify_games:
                t = g.get("title")
                if t and t not in seen_titles:
                    seen_titles.add(t)
                    unique_notify.append(g)
            self.notify_games = unique_notify

            if self.notify_games and cfg.notify_summary:
                self.logger.info("Prime Gaming claimer finished with %d game notification(s).", len(self.notify_games))

            await self.close_browser()

    # ------------------------------------------------------------------
    # Legacy JSON export
    # ------------------------------------------------------------------

    async def _export_legacy_json(self) -> None:
        """Export claimed games from DB to legacy JSON files via unified database exporter."""
        from src.core.database import export_legacy_jsons
        await export_legacy_jsons()

    # ------------------------------------------------------------------
    # Login
    # ------------------------------------------------------------------

    async def _ensure_logged_in(self, *, silent_if_logged_in: bool = False) -> bool:
        """Check if logged into Amazon. If not, try automatic login or VNC fallback."""
        await self._ensure_page_alive()
        await self.sleep(2)

        async def _is_logged_in() -> bool:
            result = await safe_eval(
                self.page,
                """
                JSON.stringify((() => {
                    const el = document.querySelector('[data-a-target="user-dropdown-first-name-text"]');
                    if (el) {
                        const text = (el.textContent || '').trim();
                        if (text.length > 0) return { loggedIn: true, user: text };
                    }
                    return { loggedIn: false, user: '' };
                })())
                """,
                timeout=5.0,
            )
            try:
                data = json.loads(result) if isinstance(result, str) else {}
            except (json.JSONDecodeError, TypeError):
                data = {}
            if data.get("loggedIn"):
                self.user = cfg.pg_email or data.get("user", "") or "PrimeUser"
                return True
            return False

        async def _has_sign_in_button() -> bool:
            result = await safe_eval(
                self.page,
                """
                JSON.stringify({
                    found: !!Array.from(document.querySelectorAll('button, a'))
                        .find(b => (b.textContent || '').trim() === 'Sign in')
                })
                """,
                timeout=5.0,
            )
            try:
                data = json.loads(result) if isinstance(result, str) else {}
            except (json.JSONDecodeError, TypeError):
                data = {}
            return data.get("found", False)

        if await _is_logged_in():
            if not silent_if_logged_in:
                self.log_signed_in()
            return True

        if silent_if_logged_in:
            logger.warning("Session lost mid-operation! Attempting re-login…")

        email, password = cfg.pg_email, cfg.pg_password
        max_attempts = 5

        for attempt in range(max_attempts):
            if not await _has_sign_in_button():
                await self.sleep(3)
                if await _is_logged_in():
                    break
                await self.page.get(URL_CLAIM)
                await self.sleep(4)
                if await _is_logged_in():
                    break
                continue

            logger.warning("'Sign in' button found (attempt %d/%d) – clicking…", attempt + 1, max_attempts)

            try:
                sign_in_clicked = await safe_eval(
                    self.page,
                    """
                    (() => {
                        const btn = Array.from(document.querySelectorAll('button, a'))
                            .find(b => (b.textContent || '').trim() === 'Sign in');
                        if (btn) { btn.click(); return true; }
                        return false;
                    })()
                    """,
                    timeout=5.0,
                )
                if not sign_in_clicked:
                    continue
            except Exception as e:
                logger.warning("Clicking 'Sign in' failed: %s", e)
                continue

            await self.sleep(4)
            await self._ensure_page_alive()

            # Manual login mode: skip automated typing and go directly to VNC
            if self.manual_login or not email or not password:
                if self.manual_login:
                    logger.info("Manual login mode active. Waiting for Amazon VNC login...")
                else:
                    logger.warning("PG_EMAIL/PG_PASSWORD missing. Waiting for VNC login...")
                logged_in = await self._wait_for_vnc_login(_is_logged_in)
                if not logged_in:
                    logger.warning("VNC login timed out – skipping.")
                    return False
                self.log_signed_in()
                return True

            # Automatic login
            try:
                await self._do_login()
            except Exception as exc:
                logger.warning("Automated login attempt failed: %s", exc)

            # Wait up to 30s to see if login finished
            for _ in range(15):
                await self.sleep(2)
                await self._ensure_page_alive()
                if await _is_logged_in():
                    self.log_signed_in()
                    return True

        logger.warning("Automated login exhausted. Falling back to VNC login...")
        logged_in = await self._wait_for_vnc_login(_is_logged_in)
        if logged_in:
            self.log_signed_in()
            return True
        return False

    async def _do_login(self) -> None:
        """Fill in email + password on the Amazon login page with passkey mitigation."""
        email = cfg.pg_email
        password = cfg.pg_password

        # 1. Email field
        email_input = await self.page.find("#ap_email", timeout=10)
        if not email_input:
            email_input = await self.page.find('[name="email"]', timeout=5)

        if email_input:
            await email_input.apply(
                '(el) => { let setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value").set; if(setter) setter.call(el, ""); el.dispatchEvent(new Event("input", {bubbles: true})); }'
            )
            await email_input.send_keys(email)
            continue_btn = await self.page.find("#continue", timeout=5)
            if continue_btn:
                await continue_btn.click()
                await self.sleep(2)

        # 2. Passkey sheet dismissal & password fallback
        await dismiss_blockers(self.page)

        # If Amazon showed a passkey prompt or option, click "Sign in with your password"
        passkey_alternatives = [
            "sign in with your password",
            "sign in with password",
            "other ways to sign in",
            "use password",
            "try another way",
        ]
        clicked_alt = await click_by_text(self.page, passkey_alternatives, exact=False, timeout=3.0)
        if clicked_alt:
            logger.debug("Clicked alternative login option: '%s'", clicked_alt)
            await self.sleep(2)

        # 3. Password field
        password_input = await self.page.find("#ap_password", timeout=15)
        if not password_input:
            password_input = await self.page.find('[name="password"]', timeout=5)

        if password_input:
            await password_input.apply(
                '(el) => { let setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value").set; if(setter) setter.call(el, ""); el.dispatchEvent(new Event("input", {bubbles: true})); }'
            )
            await password_input.send_keys(password)
            submit_btn = await self.page.find("#signInSubmit", timeout=5)
            if submit_btn:
                await submit_btn.click()
                await self.sleep(4)
        else:
            logger.warning("Password input not found within timeout. Dismissing blockers...")
            await dismiss_blockers(self.page)

        # 4. MFA (TOTP)
        if cfg.pg_otpkey:
            await self.sleep(2)
            try:
                otp_input = await self.page.find("input[name='otpCode']", timeout=5)
                if otp_input:
                    otp_code = pyotp.TOTP(cfg.pg_otpkey).now()
                    logger.debug("Entering MFA code")
                    await otp_input.send_keys(otp_code)
                    submit = await self.page.find('input[type="submit"]', timeout=5)
                    if submit:
                        await submit.click()
                        await self.sleep(4)
            except Exception as err:
                logger.warning("Failed to submit TOTP: %s", err)

        # 5. Handle security code verification challenge
        await self._handle_security_code_challenge()

    async def _handle_security_code_challenge(self) -> None:
        """Detect and handle Amazon's security code verification page via VNC."""
        await self.sleep(2)
        is_security_page = await safe_eval(
            self.page,
            """
            (() => {
                const body = (document.body?.innerText || '').toLowerCase();
                return body.includes('enter security code') ||
                       (body.includes('security code') && body.includes('verify')) ||
                       (body.includes('enter your code') && body.includes('amazon')) ||
                       body.includes('approval required') ||
                       body.includes('approve the notification');
            })()
            """,
            timeout=5.0,
        )

        if is_security_page:
            logger.warning("⚠ Amazon requires security verification! Enter the code via VNC.")
            if cfg.notify_login_request:
                await notify(f"**Prime Gaming** requires Amazon 2FA verification! Open http://{cfg.vnc_ip}:{cfg.novnc_port or 6080} to approve.")

            for _ in range(60):
                await self.sleep(2)
                await self._ensure_page_alive()
                done = await safe_eval(
                    self.page,
                    """
                    (() => {
                        const url = window.location.href;
                        return url.includes('claims/home') || url.includes('luna.amazon.com') && !url.includes('/ap/');
                    })()
                    """,
                    timeout=5.0,
                )
                if done:
                    logger.info("Security code verified successfully!")
                    return

    # ------------------------------------------------------------------
    # Scrolling & Tab Management
    # ------------------------------------------------------------------

    async def _ensure_page_alive(self) -> None:
        """Check if CDP session is responsive and re-apply tab stealth on recovery."""
        try:
            await safe_eval(self.page, "window.location.href", timeout=3.0)
        except Exception:
            logger.warning("CDP session lost — attempting to recover...")
            try:
                tabs = self.browser.tabs
                if tabs:
                    self.page = tabs[0]
                else:
                    self.page = await self.browser.get("about:blank")
                await self._setup_tab(self.page)
                logger.info("Recovered CDP session on tab: %s", getattr(self.page.target, "url", "unknown"))
            except Exception:
                logger.exception("Session recovery failed — opening fresh tab.")
                self.page = await self.browser.get("about:blank")
                await self._setup_tab(self.page)

    async def _scroll_until_stable(self) -> None:
        """Scroll through the games list until all lazy-loaded cards are visible."""
        logger.debug("Scrolling page to load all games...")
        try:
            await safe_eval(self.page, "document.querySelector('.tw-full-width')?.click()", timeout=3.0)
        except Exception:
            pass

        prev_height = None
        stable_count = 0
        for _ in range(40):
            height = await safe_eval(
                self.page,
                """
                (() => {
                    const container = document.querySelector('div[data-a-target="offer-list-FGWP_FULL"]');
                    return container ? container.children.length : 0;
                })()
                """,
                timeout=5.0,
            )
            if height == prev_height:
                stable_count += 1
                if stable_count >= 3:
                    break
            else:
                stable_count = 0
            prev_height = height

            await safe_eval(
                self.page,
                """
                (() => {
                    const container = document.querySelector('div[data-a-target="offer-list-FGWP_FULL"]');
                    if (container && container.lastElementChild) {
                        container.lastElementChild.scrollIntoView({ behavior: 'instant', block: 'end' });
                    }
                    window.scrollTo(0, document.body.scrollHeight);
                })()
                """,
                timeout=5.0,
            )
            await self.sleep(2)

    # ------------------------------------------------------------------
    # Claiming flow
    # ------------------------------------------------------------------

    async def _claim_games_flow(self) -> None:
        """Navigate to games tab, load cards, and process internal games followed by external games."""
        await self._ensure_page_alive()
        await self.page.get(URL_CLAIM)
        await self.sleep(4)

        # Click the "Game" filter tab
        for _ in range(3):
            game_tab = await self.page.find('button[data-type="Game"]', timeout=10)
            if game_tab:
                await game_tab.click()
                await self.sleep(3)
                break
            await self.sleep(2)

        # Scroll to load all cards
        await self._scroll_until_stable()

        # Parse cards
        stats_raw = await safe_eval(
            self.page,
            f"""
            JSON.stringify((() => {{
                const forceCheck = {str(cfg.pg_force_check_collected).lower()};
                const container = document.querySelector('div[data-a-target="offer-list-FGWP_FULL"]');
                if (!container) return {{ games: [] }};

                const actionCards = container.querySelectorAll('.item-card__action');
                const games = [];

                actionCards.forEach(card => {{
                    const btn = card.querySelector('button[data-a-target="FGWPOffer"]');
                    const link = card.querySelector('a[data-a-target="FGWPOffer"]');
                    const isUnclaimed = !!(btn || link);

                    let targetIsHowToPlay = false;
                    if (!isUnclaimed) {{
                        if (!forceCheck) return;
                        const htpBtn = Array.from(card.querySelectorAll('button, a')).find(
                            b => b.textContent && (b.textContent.toLowerCase().includes('how to play') || b.textContent.toLowerCase().includes('play game'))
                        );
                        if (!htpBtn) return;
                        targetIsHowToPlay = true;
                    }}

                    let p = card;
                    let titleText = 'Unknown';
                    while (p && p.tagName !== 'BODY') {{
                        const tEl = p.querySelector('.item-card-details__body__primary');
                        if (tEl && tEl.textContent.trim()) {{
                            titleText = tEl.textContent.trim();
                            break;
                        }}
                        if (p.getAttribute('aria-label')) {{
                            titleText = p.getAttribute('aria-label').replace('Claim ', '').trim();
                        }}
                        p = p.parentElement;
                    }}

                    const hrefValue = link ? link.getAttribute('href') : '';
                    let detailUrl = '';
                    const htpLink = card.querySelector('a[data-a-target="item-how-to-play"]');
                    if (htpLink) {{
                        detailUrl = htpLink.getAttribute('href') || '';
                    }}
                    if (!detailUrl) {{
                        let ancestor = card;
                        while (ancestor && ancestor.tagName !== 'BODY') {{
                            if (ancestor.tagName === 'A' && ancestor.getAttribute('data-a-target') === 'learn-more-card') {{
                                detailUrl = ancestor.getAttribute('href') || '';
                                break;
                            }}
                            const learnMore = ancestor.querySelector ? ancestor.querySelector('a[data-a-target="learn-more-card"]') : null;
                            if (learnMore) {{
                                detailUrl = learnMore.getAttribute('href') || '';
                                break;
                            }}
                            ancestor = ancestor.parentElement;
                        }}
                    }}
                    if (!detailUrl && hrefValue) {{
                        detailUrl = hrefValue;
                    }}

                    let platform = '';
                    const urlToCheck = detailUrl || hrefValue;
                    if (urlToCheck) {{
                        const slugMatch = urlToCheck.match(/\\/claims\\/(.+?)\\/dp\\//);
                        if (slugMatch) {{
                            const slug = slugMatch[1].toLowerCase();
                            const platformMap = {{
                                'epic': 'epic games',
                                'gog': 'gog',
                                'legacy': 'legacy games',
                                'aga': 'amazon',
                                'ms': 'microsoft',
                                'microsoft': 'microsoft',
                                'ea': 'ea',
                                'origin': 'ea',
                            }};
                            const parts = slug.split('-');
                            for (let i = parts.length - 1; i >= 0; i--) {{
                                if (platformMap[parts[i]]) {{
                                    platform = platformMap[parts[i]];
                                    break;
                                }}
                            }}
                        }}
                    }}

                    games.push({{
                        title: titleText,
                        href: hrefValue,
                        detailUrl: detailUrl,
                        platform: platform,
                        type: btn ? 'internal' : 'external',
                        alreadyCollected: targetIsHowToPlay,
                    }});
                }});

                return {{ games }};
            }})())
            """,
            timeout=15.0,
        )

        try:
            stats = json.loads(stats_raw) if isinstance(stats_raw, str) else {}
        except Exception:
            stats = {}

        all_games = stats.get("games", [])
        if not all_games:
            logger.info("No unclaimed games detected on Prime Gaming.")
            return

        # Partition: process internal games first, then external games
        internal_games = [g for g in all_games if g.get("type") == "internal" and not g.get("alreadyCollected")]
        external_games = [g for g in all_games if g not in internal_games]

        logger.info("Found %d internal game(s) and %d external game(s) to process.", len(internal_games), len(external_games))

        # ── Step A: Claim internal games ──
        for game_info in internal_games:
            await self._claim_single_internal(game_info)

        # ── Step B: Claim external games ──
        for game_info in external_games:
            await self._claim_single_external(game_info)

    async def _check_card_collected(self, title: str) -> bool:
        """Check if a card with the given title is now marked 'Collected' or has no active claim button."""
        res = await safe_eval(
            self.page,
            f"""
            (() => {{
                const cards = document.querySelectorAll('.item-card__action');
                for (const card of cards) {{
                    let p = card;
                    let text = 'Unknown';
                    while (p && p.tagName !== 'BODY') {{
                        const tEl = p.querySelector('.item-card-details__body__primary');
                        if (tEl && tEl.textContent.trim()) {{ text = tEl.textContent.trim(); break; }}
                        if (p.getAttribute('aria-label')) {{ text = p.getAttribute('aria-label'); }}
                        p = p.parentElement;
                    }}
                    if (text.includes({repr(title)}) || text === {repr(title)}) {{
                        const body = (card.innerText || '').toLowerCase();
                        if (body.includes('collected')) return true;
                        const btn = card.querySelector('button');
                        if (!btn || !btn.textContent.includes('Claim') || btn.disabled) return true;
                    }}
                }}
                return false;
            }})()
            """,
            timeout=5.0,
        )
        return bool(res)

    async def _claim_single_internal(self, game_info: dict) -> None:
        """Claim a single internal Prime Gaming game via button click with verification."""
        title = game_info.get("title", "Unknown")
        href = game_info.get("href", "")
        url = BASE_URL + href.split("?")[0] if href else URL_CLAIM
        user_key = cfg.pg_email or self.user or "PrimeUser"

        if cfg.dryrun:
            logger.info("DRYRUN – skipped internal '%s'.", title)
            return

        try:
            clicked = await safe_eval(
                self.page,
                f"""
                (() => {{
                    const cards = document.querySelectorAll('.item-card__action');
                    for (const card of cards) {{
                        let p = card;
                        let text = 'Unknown';
                        while (p && p.tagName !== 'BODY') {{
                            const tEl = p.querySelector('.item-card-details__body__primary');
                            if (tEl && tEl.textContent.trim()) {{ text = tEl.textContent.trim(); break; }}
                            if (p.getAttribute('aria-label')) {{ text = p.getAttribute('aria-label'); }}
                            p = p.parentElement;
                        }}
                        if (text.includes({repr(title)}) || text === {repr(title)}) {{
                            const btn = card.querySelector('button');
                            if (btn && btn.textContent.includes('Claim')) {{
                                btn.click();
                                return true;
                            }}
                        }}
                    }}
                    return false;
                }})()
                """,
                timeout=5.0,
            )

            if clicked:
                # Authoritatively verify that the card turned to 'Collected'
                verified = await wait_until(lambda: self._check_card_collected(title), timeout=10.0, interval=1.0)
                if verified:
                    logger.info("✓ [bold green]Claimed & verified internal game:[/bold green] '%s'", title)
                    async with async_session() as session:
                        obj, _ = await get_or_create(
                            session, store="prime", user=user_key,
                            game_id=title, title=title, url=url, status="claimed",
                        )
                        obj.status = "claimed"
                        await session.commit()
                    self.notify_games.append({"title": title, "url": url, "status": "claimed"})
                    await self.take_screenshot(f"prime_{filenamify(title)}")
                    return
                else:
                    logger.warning("Clicked claim for '%s' but card did not turn to Collected.", title)

            logger.warning("Could not complete claim for '%s'.", title)
            self.notify_games.append({"title": title, "url": url, "status": "failed"})

        except Exception:
            logger.exception("Failed to claim internal '%s'", title)
            self.notify_games.append({"title": title, "url": url, "status": "failed"})

    async def _claim_single_external(self, game_info: dict) -> None:
        """Claim an external Prime Gaming game, extract code, and re-scroll upon return."""
        title = game_info.get("title", "Unknown")
        href = game_info.get("href", "")
        detail_url = game_info.get("detailUrl", "")
        platform = game_info.get("platform", "")
        url = BASE_URL + href.split("?")[0] if href else URL_CLAIM
        user_key = cfg.pg_email or self.user or "PrimeUser"

        if cfg.dryrun:
            logger.info("DRYRUN – skipped external '%s'.", title)
            return

        try:
            nav_target = detail_url or href
            if nav_target:
                full_detail_url = BASE_URL + nav_target if nav_target.startswith("/") else nav_target
                await self.page.get(full_detail_url)
                await self.sleep(4)
                await self._ensure_page_alive()
            else:
                # Click on the claims page
                clicked = await safe_eval(
                    self.page,
                    f"""
                    (() => {{
                        const cards = document.querySelectorAll('.item-card__action');
                        for (const card of cards) {{
                            let p = card;
                            let text = 'Unknown';
                            while (p && p.tagName !== 'BODY') {{
                                const tEl = p.querySelector('.item-card-details__body__primary');
                                if (tEl && tEl.textContent.trim()) {{ text = tEl.textContent.trim(); break; }}
                                if (p.getAttribute('aria-label')) {{ text = p.getAttribute('aria-label'); }}
                                p = p.parentElement;
                            }}
                            if (text.includes({repr(title)}) || text === {repr(title)}) {{
                                const a = card.querySelector('a[data-a-target="FGWPOffer"], a[data-a-target="item-how-to-play"]');
                                if (a) {{ a.click(); return true; }}
                            }}
                        }}
                        return false;
                    }})()
                    """,
                    timeout=5.0,
                )
                if not clicked:
                    logger.warning("Could not navigate to external game '%s'", title)
                    self.notify_games.append({"title": title, "url": url, "status": "failed"})
                    return
                await self.sleep(4)

            # Click "Get game" / "Claim" / "Complete Claim" (up to 2 steps for linked accounts)
            for _ in range(2):
                clicked_claim = await safe_eval(
                    self.page,
                    """
                    (() => {
                        const texts = ["get game", "claim", "complete claim", "claim code", "claim now"];
                        const els = document.querySelectorAll('button, a');
                        for (const el of els) {
                            const txt = (el.textContent || '').trim().toLowerCase();
                            if (texts.includes(txt) && el.offsetParent !== null) {
                                el.click();
                                return true;
                            }
                        }
                        return false;
                    })()
                    """,
                    timeout=5.0,
                )
                if not clicked_claim:
                    break
                await self.sleep(4)

            # Determine platform/store
            store = platform or "unknown"
            if store == "unknown":
                live_url = await safe_eval(self.page, "window.location.href", timeout=5.0)
                for candidate_url in (url, detail_url, href, str(live_url or ""), str(self.page.url)):
                    if not candidate_url:
                        continue
                    slug_match = re.search(r"/claims/(.+?)/dp/", candidate_url)
                    if slug_match:
                        slug = slug_match.group(1).lower()
                        for part in reversed(slug.split("-")):
                            if part in ("epic", "gog", "legacy", "aga", "ms", "microsoft", "ea", "origin"):
                                store_map = {
                                    "gog": "gog",
                                    "epic": "epic games",
                                    "legacy": "legacy games",
                                    "aga": "amazon",
                                    "ms": "microsoft",
                                    "microsoft": "microsoft",
                                    "ea": "ea",
                                    "origin": "ea",
                                }
                                store = store_map[part]
                                break
                        if store != "unknown":
                            break

            if store == "unknown":
                detected_dom_store = await safe_eval(
                    self.page,
                    """
                    (() => {
                        const txt = (document.body?.innerText || '').toLowerCase();
                        if (txt.includes('legacy games') || txt.includes('legacygames.com')) return 'legacy games';
                        if (txt.includes('gog.com')) return 'gog';
                        if (txt.includes('epic games store') || txt.includes('epic games account')) return 'epic games';
                        if (txt.includes('microsoft store') || txt.includes('redeem.microsoft.com')) return 'microsoft';
                        if (txt.includes('amazon games app')) return 'amazon';
                        return '';
                    })()
                    """,
                    timeout=5.0,
                )
                if isinstance(detected_dom_store, str) and detected_dom_store:
                    store = detected_dom_store

            store_lower = str(store).lower()
            if any(kw in store_lower for kw in ("epic", "amazon", "luna")):
                logger.info("✓ [bold green]Claimed external linked game:[/bold green] '%s' (%s)", title, store)
                async with async_session() as session:
                    obj, _ = await get_or_create(
                        session, store="prime", user=user_key,
                        game_id=title, title=title, url=url, status="claimed",
                    )
                    obj.status = "claimed"
                    obj.extra = json.dumps({"external_store": store})
                    await session.commit()
                self.notify_games.append({"title": title, "url": url, "status": "claimed"})
                return

            # Scoped code extraction (avoid scanning every div on the page)
            code = await safe_eval(
                self.page,
                """
                (() => {
                    // Check explicit input field
                    const inputs = document.querySelectorAll('input[type="text"], input[readonly]');
                    for (const inp of inputs) {
                        const val = (inp.value || '').trim();
                        if (val.length >= 8 && /^[A-Z0-9-]{8,35}$/i.test(val)) return val;
                    }

                    // Check explicit ClaimCode data target
                    const codeEl = document.querySelector('[data-a-target*="ClaimCode"], [data-a-target*="claim-code"], .claim-code');
                    if (codeEl) {
                        const t = (codeEl.textContent || '').replace('Your code: ', '').trim();
                        if (t.length >= 8) return t;
                    }

                    // Check element immediately next to Copy / Claim Code button
                    const btns = Array.from(document.querySelectorAll('button, a'));
                    const copyBtn = btns.find(b => {
                        const t = (b.textContent || '').toLowerCase();
                        return t.includes('copy') || t.includes('claim code');
                    });
                    if (copyBtn && copyBtn.previousElementSibling) {
                        const txt = copyBtn.previousElementSibling.textContent.trim();
                        if (txt.length >= 8 && !txt.includes(' ')) return txt;
                    }

                    return null;
                })()
                """,
                timeout=10.0,
            )

            if isinstance(code, str) and code.strip():
                code = code.strip()
                if store == "unknown":
                    if len(code) == 18 and code.isalnum():
                        store = "gog"
                    elif re.match(r"^[A-Z0-9]{5}-[A-Z0-9]{5}-[A-Z0-9]{5}$", code, re.I):
                        store = "legacy games"
                    elif re.match(r"^[A-Z0-9]{5}(?:-[A-Z0-9]{5}){4}$", code, re.I):
                        store = "microsoft"

                logger.info("✓ [bold green]Retrieved code for '%s':[/bold green] %s (%s)", title, code, store)
                async with async_session() as session:
                    obj, _ = await get_or_create(
                        session, store="prime", user=user_key,
                        game_id=title, title=title, url=url, status="claimed", code=code,
                    )
                    obj.status = "claimed"
                    obj.code = code
                    obj.extra = json.dumps({"external_store": store})
                    await session.commit()

                if "gog" in str(store).lower():
                    self.notify_games.append({"title": title, "url": f"https://www.gog.com/redeem/{code}", "status": f"code: {code} (GOG, pending auto-redeem)"})
                else:
                    self.notify_games.append({"title": title, "url": url, "status": f"code: {code} ({store})"})
                await self.take_screenshot(f"prime_{filenamify(title)}")
            else:
                logger.warning("No code found for external game '%s'.", title)
                self.notify_games.append({"title": title, "url": url, "status": "failed"})

        except Exception:
            logger.exception("Failed to claim external '%s'", title)
            self.notify_games.append({"title": title, "url": url, "status": "failed"})
        finally:
            # Navigate back to claims page and re-scroll to stabilize the card list for subsequent external games
            try:
                await self.page.get(URL_CLAIM)
                await self.sleep(3)
                game_tab = await self.page.find('button[data-type="Game"]', timeout=5)
                if game_tab:
                    await game_tab.click()
                    await self.sleep(2)
                await self._scroll_until_stable()
            except Exception as e:
                logger.debug("Failed to re-scroll claims page after external game: %s", e)


async def claim_prime(manual_login: bool = False) -> dict:
    """Convenience entry point."""
    claimer = PrimeGamingClaimer(manual_login=manual_login)
    await claimer.run()
    return {"store": "Prime Gaming", "user": claimer.user, "games": claimer.notify_games}
