"""Browser utilities for Free Games Claimer.

Provides shared helpers for:
  - safe_eval: page.evaluate wrapped in asyncio.wait_for with blocker dismissal
  - dismiss_blockers: multi-layer dismissal for JS alerts, Escape keypresses, and native xdotool dialogs
  - click_by_text: visibility-aware and exact-text clicking via CDP mouse events
  - frame_eval: CDP evaluation inside out-of-process iframes
  - wait_until: polling condition helper
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from typing import Any, Callable

import nodriver as uc

logger = logging.getLogger("fgc.browser_utils")


def _convert_deep_value(node: Any) -> Any:
    """Recursively convert CDP DeepSerializedValue dicts/lists into native Python types."""
    if isinstance(node, uc.cdp.runtime.DeepSerializedValue):
        t = node.type_
        v = node.value
    elif isinstance(node, dict) and "type" in node and set(node.keys()) <= {"type", "value", "objectId", "weakLocalObjectReference"}:
        t = node["type"]
        v = node.get("value")
    else:
        return node

    if t in ("null", "undefined"):
        return None
    if t in ("string", "number", "boolean", "bigint"):
        return v
    if t == "array" and isinstance(v, list):
        return [_convert_deep_value(item) for item in v]
    if t == "object" and isinstance(v, list):
        out = {}
        for pair in v:
            if isinstance(pair, (list, tuple)) and len(pair) == 2:
                k, val_node = pair
                out[_convert_deep_value(k)] = _convert_deep_value(val_node)
        return out
    return v


def unwrap_cdp_result(res: Any) -> Any:
    """Unwrap nodriver RemoteObject / ExceptionDetails caused by falsy or deep-serialized JS return values."""
    if isinstance(res, uc.cdp.runtime.ExceptionDetails):
        logger.debug("JS evaluation returned ExceptionDetails: %s", getattr(res, "text", res))
        return None
    if isinstance(res, uc.cdp.runtime.RemoteObject):
        if res.subtype == "null" or res.type_ == "undefined":
            return None
        if res.value is not None:
            return res.value
        if res.deep_serialized_value is not None:
            return _convert_deep_value(res.deep_serialized_value)
        return None
    return res


_orig_tab_evaluate = uc.Tab.evaluate


async def _patched_tab_evaluate(
    self: uc.Tab,
    expression: str,
    await_promise: bool = False,
    return_by_value: bool = False,
) -> Any:
    ser = None
    if not return_by_value:
        ser = uc.cdp.runtime.SerializationOptions(
            serialization="deep",
            max_depth=10,
            additional_parameters={"maxNodeDepth": 10, "includeShadowTree": "all"},
        )
    remote_object, errors = await self.send(
        uc.cdp.runtime.evaluate(
            expression=expression,
            user_gesture=True,
            await_promise=await_promise,
            return_by_value=return_by_value,
            allow_unsafe_eval_blocked_by_csp=True,
            serialization_options=ser,
        )
    )
    if errors:
        return unwrap_cdp_result(errors)
    return unwrap_cdp_result(remote_object)


uc.Tab.evaluate = _patched_tab_evaluate



async def dismiss_blockers(page: uc.Tab | None = None, *, send_escape: bool = True) -> None:
    """Dismiss any blocking native or JavaScript dialogs.

    Three layers:
      1. CDP Page.handleJavaScriptDialog(accept=True) for JS alerts/confirms/prompts.
      2. CDP Input.dispatchKeyEvent(Escape) for web-level modals and dialogs.
      3. Native xdotool key Escape on DISPLAY (default :1) for native Chrome dialogs
         like the WebAuthn passkey sheet, which CDP cannot reach.
    """
    if page:
        # Layer 1: JS dialog
        try:
            await page.send(uc.cdp.page.handle_java_script_dialog(accept=True))
            logger.debug("Dismissed JS dialog via CDP.")
        except Exception:
            pass

        if send_escape:
            # Layer 2: CDP Escape key
            try:
                await page.send(
                    uc.cdp.input_.dispatch_key_event(
                        type_="rawKeyDown",
                        windows_virtual_key_code=27,
                        key="Escape",
                        code="Escape",
                    )
                )
                await page.send(
                    uc.cdp.input_.dispatch_key_event(
                        type_="keyUp",
                        windows_virtual_key_code=27,
                        key="Escape",
                        code="Escape",
                    )
                )
                logger.debug("Dispatched Escape key via CDP.")
            except Exception:
                pass

    if send_escape:
        # Layer 3: Native xdotool on DISPLAY
        try:
            display = os.environ.get("DISPLAY", ":1")
            env = os.environ.copy()
            env["DISPLAY"] = display
            proc = await asyncio.create_subprocess_exec(
                "xdotool", "key", "Escape",
                env=env,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(proc.wait(), timeout=2.0)
            logger.debug("Dispatched native Escape via xdotool on %s", display)
        except FileNotFoundError:
            pass  # xdotool not installed (e.g. running outside container)
        except Exception as e:
            logger.debug("xdotool key Escape failed: %s", e)


async def safe_eval(
    page: uc.Tab,
    js: str,
    timeout: float = 15.0,
    await_promise: bool = False,
    return_by_value: bool = True,
) -> Any:
    """Wrap page.evaluate in a timeout. On timeout, dismiss JS dialog blockers and retry once."""
    try:
        res = await asyncio.wait_for(
            page.evaluate(js, await_promise=await_promise, return_by_value=return_by_value),
            timeout=timeout,
        )
        return unwrap_cdp_result(res)
    except asyncio.TimeoutError:
        logger.warning("safe_eval timed out after %.1fs; dismissing JS dialogs and retrying once...", timeout)
        await dismiss_blockers(page, send_escape=False)
        res = await asyncio.wait_for(
            page.evaluate(js, await_promise=await_promise, return_by_value=return_by_value),
            timeout=timeout,
        )
        return unwrap_cdp_result(res)


async def wait_until(
    predicate: Callable[[], Any],
    timeout: float = 30.0,
    interval: float = 1.0,
) -> Any:
    """Poll a sync or async condition until truthy or timeout is reached."""
    loop = asyncio.get_running_loop()
    start = loop.time()
    while (loop.time() - start) < timeout:
        try:
            res = predicate()
            if asyncio.iscoroutine(res):
                res = await res
            if res:
                return res
        except Exception as e:
            logger.debug("wait_until predicate error: %s", e)
        await asyncio.sleep(interval)
    return None


async def frame_eval(
    browser: uc.Browser,
    url_substr: str,
    js: str,
    timeout: float = 15.0,
    await_promise: bool = False,
    return_by_value: bool = True,
) -> Any:
    """Find an out-of-process iframe target matching url_substr and evaluate JS inside it."""
    try:
        targets = await browser.send(uc.cdp.target.get_targets())
    except Exception as e:
        logger.debug("frame_eval: failed to get targets: %s", e)
        return None

    target = None
    for t in targets:
        if url_substr.lower() in t.url.lower():
            target = t
            break

    if not target:
        return None

    # Locate or create Tab for this target
    tab = None
    for t in browser.targets:
        if t.target and t.target.target_id == target.target_id:
            tab = t
            break

    if not tab:
        tab = uc.Tab(target=target, parent=browser, auto_attach=False)
        await tab.attach()
        browser.targets.append(tab)
    elif not getattr(tab, "session_id", None):
        await tab.attach()

    return await safe_eval(
        tab,
        js,
        timeout=timeout,
        await_promise=await_promise,
        return_by_value=return_by_value,
    )


async def click_by_text(
    page: uc.Tab,
    texts: list[str] | str,
    *,
    exact: bool = True,
    visible_only: bool = True,
    selector: str = "button, a, [role='button'], input[type='submit'], input[type='button']",
    browser: uc.Browser | None = None,
    timeout: float = 10.0,
) -> str | None:
    """Find an element matching one of the given texts and click it via CDP mouse events.

    Args:
        page: Main tab to search.
        texts: Single string or list of text options (case-insensitive).
        exact: If True, element text must equal the target string.
               If False, element text must contain the target string.
        visible_only: Skip elements that are 0x0, display:none, visibility:hidden, etc.
        selector: CSS selector restricting candidate interactive elements.
        browser: If provided and no match is found on the main page, search iframe targets.
        timeout: Evaluation timeout.

    Returns:
        The matched text if clicked, otherwise None.
    """
    if isinstance(texts, str):
        target_list = [texts.strip().lower()]
    else:
        target_list = [t.strip().lower() for t in texts if t.strip()]

    def _build_js_find(do_dom_click: bool) -> str:
        return f"""
        (() => {{
            const targetTexts = {json.dumps(target_list)};
            const exact = {json.dumps(exact)};
            const visibleOnly = {json.dumps(visible_only)};
            const selector = {json.dumps(selector)};
            const doDomClick = {json.dumps(do_dom_click)};

            function isVisible(el) {{
                if (!visibleOnly) return true;
                const rect = el.getBoundingClientRect();
                if (rect.width <= 0 || rect.height <= 0) return false;
                const style = window.getComputedStyle(el);
                if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') return false;
                return true;
            }}

            const candidates = [];
            const elements = document.querySelectorAll(selector);
            for (const node of elements) {{
                if (node.disabled || node.getAttribute('aria-disabled') === 'true') continue;
                if (node.querySelector && node.querySelector('.payment-loading--loading')) continue;
                const text = (node.innerText || node.textContent || '').replace(/\\s+/g, ' ').trim().toLowerCase();
                if (!text || (!exact && text.length > 80)) continue;
                for (let idx = 0; idx < targetTexts.length; idx++) {{
                    const target = targetTexts[idx];
                    const matches = exact ? text === target : text.includes(target);
                    if (matches && isVisible(node)) {{
                        candidates.push({{
                            el: node,
                            target: target,
                            priority: idx,
                            isCta: node.getAttribute('data-testid') === 'purchase-cta-button' ? 0 : 1,
                            isBtn: (node.tagName === 'BUTTON' || node.getAttribute('role') === 'button') ? 0 : 1,
                            len: text.length
                        }});
                        break;
                    }}
                }}
            }}

            if (candidates.length === 0) return null;

            candidates.sort((a, b) => {{
                if (a.isCta !== b.isCta) return a.isCta - b.isCta;
                if (a.isBtn !== b.isBtn) return a.isBtn - b.isBtn;
                if (a.priority !== b.priority) return a.priority - b.priority;
                return a.len - b.len;
            }});
            const chosen = candidates[0].el;
            try {{
                chosen.scrollIntoView({{ block: 'center', behavior: 'instant' }});
            }} catch (e) {{}}
            const rect = chosen.getBoundingClientRect();
            if (doDomClick) {{
                try {{
                    chosen.click();
                }} catch (e) {{}}
            }}
            return {{
                x: rect.left + rect.width / 2,
                y: rect.top + rect.height / 2,
                matched: candidates[0].target
            }};
        }})()
        """

    js_find_main = _build_js_find(do_dom_click=False)
    js_find_frame = _build_js_find(do_dom_click=True)

    # 1. Search main page
    try:
        res = await safe_eval(page, js_find_main, timeout=timeout)
        if res and isinstance(res, dict) and "x" in res and "y" in res:
            x, y = float(res["x"]), float(res["y"])
            if x > 0 and y > 0:
                await page.send(
                    uc.cdp.input_.dispatch_mouse_event(
                        type_="mouseMoved",
                        x=x,
                        y=y,
                    )
                )
                await asyncio.sleep(0.05)
                await page.send(
                    uc.cdp.input_.dispatch_mouse_event(
                        type_="mousePressed",
                        x=x,
                        y=y,
                        button=uc.cdp.input_.MouseButton.LEFT,
                        click_count=1,
                    )
                )
                await asyncio.sleep(0.08)
                await page.send(
                    uc.cdp.input_.dispatch_mouse_event(
                        type_="mouseReleased",
                        x=x,
                        y=y,
                        button=uc.cdp.input_.MouseButton.LEFT,
                        click_count=1,
                    )
                )
            logger.debug("click_by_text clicked '%s' at (%.1f, %.1f) on main tab", res.get("matched"), x, y)
            return res.get("matched")
    except Exception as e:
        logger.debug("click_by_text on main tab failed: %s", e)

    # 2. Search child frames via CDP FrameTree + createIsolatedWorld (works for cross-origin payment iframes)
    try:
        frame_tree = await page.send(uc.cdp.page.get_frame_tree())
        child_frames = getattr(frame_tree, "child_frames", None) or []
        queue = list(child_frames)
        while queue:
            child = queue.pop(0)
            sub = getattr(child, "child_frames", None) or []
            queue.extend(sub)
            frame_id = getattr(getattr(child, "frame", None), "id_", None)
            if not frame_id:
                continue
            try:
                ctx_id = await page.send(
                    uc.cdp.page.create_isolated_world(
                        frame_id=frame_id,
                        grant_univeral_access=True,
                    )
                )
                raw_res = await page.send(
                    uc.cdp.runtime.evaluate(
                        expression=js_find_frame,
                        context_id=ctx_id,
                        return_by_value=True,
                    )
                )
                remote_obj = raw_res[0] if isinstance(raw_res, tuple) else raw_res
                f_res = unwrap_cdp_result(remote_obj)
                if f_res and isinstance(f_res, dict) and f_res.get("matched"):
                    logger.debug("click_by_text clicked '%s' inside isolated world frame %s", f_res.get("matched"), frame_id)
                    return f_res.get("matched")
            except Exception:
                pass
    except Exception as e:
        logger.debug("click_by_text frame_tree search failed: %s", e)

    # 3. Search connected iframes if browser is provided
    if browser:
        try:
            targets = await browser.send(uc.cdp.target.get_targets())
            for t in targets:
                if t.type_ == "iframe":
                    tab = None
                    for existing in browser.targets:
                        if existing.target and existing.target.target_id == t.target_id:
                            tab = existing
                            break
                    if not tab:
                        tab = uc.Tab(target=t, parent=browser, auto_attach=False)
                        await tab.attach()
                        browser.targets.append(tab)
                    elif not getattr(tab, "session_id", None):
                        await tab.attach()

                    res = await safe_eval(tab, js_find_frame, timeout=timeout)
                    if res and isinstance(res, dict) and "x" in res and "y" in res:
                        logger.debug("click_by_text clicked '%s' inside iframe (%s)", res.get("matched"), t.url)
                        return res.get("matched")
        except Exception as e:
            logger.debug("click_by_text iframe search failed: %s", e)

    return None
