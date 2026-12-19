# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Shared Discord REST API client helpers for the discord pack."""

from __future__ import annotations

import os
import time
from typing import Any

import httpx

DEFAULT_API_URL = "https://discord.com/api/v10"


class DiscordAPIError(RuntimeError):
    """Raised when a Discord REST API call fails."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"Discord API error {status}: {message}")
        self.status = status
        self.message = message


def api_url() -> str:
    return (os.environ.get("DISCORD_API_URL") or DEFAULT_API_URL).rstrip("/")


def bot_token() -> str:
    token = os.environ.get("DISCORD_BOT_TOKEN") or ""
    if not token:
        raise DiscordAPIError(0, "DISCORD_BOT_TOKEN is not set")
    return token


def application_id() -> str:
    app_id = os.environ.get("DISCORD_APPLICATION_ID") or ""
    if not app_id:
        raise DiscordAPIError(0, "DISCORD_APPLICATION_ID is not set")
    return app_id


def public_key() -> str:
    key = os.environ.get("DISCORD_PUBLIC_KEY") or ""
    if not key:
        raise DiscordAPIError(0, "DISCORD_PUBLIC_KEY is not set")
    return key


def _scrub(text: str, secret: str) -> str:
    if secret and secret in text:
        return text.replace(secret, "[REDACTED]")
    return text


def request(
    method: str,
    path: str,
    body: Any = None,
    *,
    timeout: float = 2.0,
    retries: int = 0,
    auth: bool = True,
) -> Any:
    """Send a request to Discord's REST API, retrying transient failures."""
    token = bot_token() if auth else (os.environ.get("DISCORD_BOT_TOKEN") or "")
    url = f"{api_url()}/{path.lstrip('/')}"
    headers: dict[str, str] = {}
    if auth:
        headers["Authorization"] = f"Bot {token}"
    if body is not None:
        headers["Content-Type"] = "application/json"

    for attempt in range(retries + 1):
        try:
            response = httpx.request(method, url, json=body, headers=headers, timeout=timeout)
        except httpx.HTTPError as exc:
            if attempt < retries:
                time.sleep(0.25 * (2**attempt))
                continue
            raise DiscordAPIError(0, _scrub(str(exc), token)) from None

        if response.status_code >= 400:
            message = response.text
            retry_after: float | None = None
            try:
                data = response.json()
                if isinstance(data, dict):
                    if data.get("message"):
                        message = str(data["message"])
                    if response.status_code == 429 and data.get("retry_after") is not None:
                        retry_after = float(data["retry_after"])
            except Exception:
                pass
            if attempt < retries and (response.status_code == 429 or response.status_code >= 500):
                delay = retry_after if retry_after is not None else 0.25 * (2**attempt)
                time.sleep(max(0.0, min(delay, 10.0)))
                continue
            raise DiscordAPIError(response.status_code, _scrub(message, token))

        if not response.content:
            return None
        try:
            return response.json()
        except Exception:
            return response.text


def post_message(
    channel_id: str,
    content: str,
    *,
    components: list[dict[str, Any]] | None = None,
    timeout: float = 2.0,
    retries: int = 0,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"content": content}
    if components is not None:
        payload["components"] = components
    return request(
        "POST",
        f"/channels/{channel_id}/messages",
        payload,
        timeout=timeout,
        retries=retries,
    )


def create_thread(
    channel_id: str,
    message_id: str,
    name: str,
    *,
    timeout: float = 2.0,
    retries: int = 0,
) -> dict[str, Any]:
    thread_name = (name.strip() or "Modulus run")[:100]
    return request(
        "POST",
        f"/channels/{channel_id}/messages/{message_id}/threads",
        {"name": thread_name},
        timeout=timeout,
        retries=retries,
    )


def edit_interaction_reply(
    application_id: str,
    interaction_token: str,
    content: str,
    *,
    timeout: float = 10.0,
    retries: int = 2,
) -> Any:
    """Edit the original deferred interaction response via Discord's webhook."""
    return request(
        "PATCH",
        f"/webhooks/{application_id}/{interaction_token}/messages/@original",
        {"content": content[:2000]},
        timeout=timeout,
        retries=retries,
        auth=False,
    )


def get_messages(channel_id: str, limit: int = 20, *, timeout: float = 5.0) -> list[dict[str, Any]]:
    bounded = max(1, min(int(limit), 100))
    data = request("GET", f"/channels/{channel_id}/messages?limit={bounded}", timeout=timeout)
    return data if isinstance(data, list) else []
