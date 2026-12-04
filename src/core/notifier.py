"""Notifications – sends you messages when games are claimed or errors occur.

Supports two notification systems:
  - Discord webhooks (set DISCORD_WEBHOOK in your .env file)
  - Apprise (supports Telegram, Slack, Email, and 80+ other services)

Discord is tried first. If no Discord webhook is configured, it falls back to Apprise.
If neither is set, notifications are silently skipped (the bot still works fine).
"""

from __future__ import annotations

import asyncio
import logging
import json
from datetime import datetime, timezone
from pathlib import Path

import httpx
import apprise

from src.core.config import cfg

logger = logging.getLogger("fgc.notifier")


async def send_discord(
    message: str | None = None,
    *,
    embeds: list[dict] | None = None,
    screenshot_path: Path | None = None,
    username: str = "Free Games Claimer",
) -> None:
    """Send a message/embeds (and optional screenshot) to a Discord webhook."""
    webhook_url = cfg.discord_webhook
    if not webhook_url:
        logger.debug("DISCORD_WEBHOOK not set – skipping Discord notification.")
        return

    payload: dict = {"username": username}
    if message:
        payload["content"] = message
    if embeds:
        payload["embeds"] = embeds

    # Discord enforces a 2000-character limit per message.
    # Split long messages into chunks so nothing gets dropped.
    if message and not embeds and len(message) > 2000:
        chunks = []
        current = ""
        for line in message.split("\n"):
            # +1 accounts for the newline we'll re-add
            if len(current) + len(line) + 1 > 2000:
                if current:
                    chunks.append(current)
                current = line
            else:
                current = f"{current}\n{line}" if current else line
        if current:
            chunks.append(current)

        async with httpx.AsyncClient(timeout=30) as client:
            for i, chunk in enumerate(chunks):
                data = {"content": chunk, "username": username}
                # Attach the screenshot only to the first chunk
                if i == 0 and screenshot_path and screenshot_path.exists():
                    files = {"file": (screenshot_path.name, screenshot_path.read_bytes(), "image/png")}
                    resp = await client.post(webhook_url, data=data, files=files)
                else:
                    resp = await client.post(webhook_url, json=data)

                if resp.status_code not in (200, 204):
                    logger.warning("Discord webhook returned %s: %s", resp.status_code, resp.text)
                else:
                    logger.info("Discord notification sent (%d/%d).", i + 1, len(chunks))
        return

    async with httpx.AsyncClient(timeout=30) as client:
        if screenshot_path and screenshot_path.exists():
            if embeds:
                for embed in embeds:
                    if "image" not in embed:
                        embed["image"] = {"url": f"attachment://{screenshot_path.name}"}
            files = {
                "file": (screenshot_path.name, screenshot_path.read_bytes(), "image/png"),
                "payload_json": (None, json.dumps(payload), "application/json")
            }
            resp = await client.post(webhook_url, files=files)
        else:
            resp = await client.post(webhook_url, json=payload)

        if resp.status_code not in (200, 204):
            logger.warning("Discord webhook returned %s: %s", resp.status_code, resp.text)
        else:
            logger.info("Discord notification sent successfully.")


async def send_apprise(message: str, *, title: str | None = None) -> None:
    """Send a notification via any Apprise-supported service (fallback)."""
    notify_url = cfg.notify_url
    if not notify_url:
        logger.debug("NOTIFY not set – skipping Apprise notification.")
        return

    ap = apprise.Apprise()
    ap.add(notify_url)

    # apprise is sync – run in executor to avoid blocking the loop
    loop = asyncio.get_running_loop()
    await loop.run_in_executor(
        None,
        lambda: ap.notify(body=message, title=title or "Free Games Claimer"),
    )
    logger.info("Apprise notification sent.")


async def notify(
    message: str,
    *,
    screenshot_path: Path | None = None,
    title: str | None = None,
    claimed_games: list[dict] | None = None,
    manual_games: list[dict] | None = None,
    failed_games: list[dict] | None = None,
) -> None:
    """Unified notification dispatcher – tries Discord first, then Apprise."""
    try:
        if claimed_games or manual_games or failed_games:
            claimed_games = claimed_games or []
            manual_games = manual_games or []
            failed_games = failed_games or []

            def _chunk_lines(lines: list[str], max_chars: int = 1000) -> list[str]:
                chunks: list[str] = []
                curr: list[str] = []
                curr_len = 0
                for line in lines:
                    if curr_len + len(line) + 1 > max_chars:
                        if curr:
                            chunks.append("\n".join(curr))
                        curr = [line]
                        curr_len = len(line)
                    else:
                        curr.append(line)
                        curr_len += len(line) + 1
                if curr:
                    chunks.append("\n".join(curr))
                return chunks

            # 1. Discord Webhook
            if cfg.discord_webhook:
                embed = {
                    "title": "🎮 Free Games Claimer Update",
                    "color": 0x8b5cf6,  # Purple accent
                    "description": "Daily automated claim process has finished.",
                    "fields": [],
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "footer": {
                        "text": "ppaul.ro Home Server"
                    }
                }

                if claimed_games:
                    lines = [f"**{g.get('title', 'Unknown')}** ({g.get('store', 'Store')})" for g in claimed_games]
                    for i, chunk in enumerate(_chunk_lines(lines)):
                        name = "✅ Successfully Claimed" if i == 0 else "✅ Successfully Claimed (cont.)"
                        embed["fields"].append({"name": name, "value": chunk, "inline": False})

                if manual_games:
                    lines = [f"**{g.get('title', 'Unknown')}** ({g.get('store', 'Store')}): `{g.get('code', 'N/A')}`\nRedeem on your dashboard." for g in manual_games]
                    for i, chunk in enumerate(_chunk_lines(lines)):
                        name = "🔑 Codes Generated (Manual Claim Required)" if i == 0 else "🔑 Codes Generated (cont.)"
                        embed["fields"].append({"name": name, "value": chunk, "inline": False})

                if failed_games:
                    lines = [f"**{g.get('title', 'Unknown')}** ({g.get('store', 'Store')}) - *{g.get('status', 'failed')}*" for g in failed_games]
                    for i, chunk in enumerate(_chunk_lines(lines)):
                        name = "❌ Failed Claims (Requires Interaction/VNC)" if i == 0 else "❌ Failed Claims (cont.)"
                        embed["fields"].append({"name": name, "value": chunk, "inline": False})

                await send_discord(embeds=[embed], screenshot_path=screenshot_path)
                return

            # 2. Apprise fallback
            if cfg.notify_url:
                parts = []
                if claimed_games:
                    parts.append("✅ Successfully Claimed:")
                    for g in claimed_games:
                        parts.append(f"  • {g.get('title', 'Unknown')} ({g.get('store', 'Store')})")
                if manual_games:
                    parts.append("\n🔑 Codes Generated (Manual Claim Required):")
                    for g in manual_games:
                        parts.append(f"  • {g.get('title', 'Unknown')} ({g.get('store', 'Store')}): {g.get('code', 'N/A')}")
                if failed_games:
                    parts.append("\n❌ Failed Claims (Requires Interaction/VNC):")
                    for g in failed_games:
                        parts.append(f"  • {g.get('title', 'Unknown')} ({g.get('store', 'Store')}) - {g.get('status', 'failed')}")

                fallback_message = "\n".join(parts)
                await send_apprise(fallback_message, title=title)
                return

            logger.debug("No notification service configured.")
            return

        # Simple text notification fallback
        if cfg.discord_webhook:
            await send_discord(message, screenshot_path=screenshot_path)
        elif cfg.notify_url:
            await send_apprise(message, title=title)
        else:
            logger.debug("No notification service configured.")
    except Exception:
        logger.exception("Failed to send notification")


def format_game_list(games: list[dict]) -> str:
    """Format a list of ``{title, url, status}`` dicts into a readable string."""
    lines: list[str] = []
    for g in games:
        url = g.get("url", "")
        title = g.get("title", "Unknown")
        status = g.get("status", "?")
        lines.append(f"• **[{title}]({url})** — {status}")
    return "\n".join(lines)
