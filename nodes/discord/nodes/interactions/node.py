# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""Discord HTTP Interactions source node (discord.interactions)."""

from __future__ import annotations

import importlib.util
import threading
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from modulus.core.nodes import HttpRequest, HttpResponse, SourceContext

_API_PATH = Path(__file__).resolve().parents[2] / "_api.py"
_SPEC = importlib.util.spec_from_file_location("discord_pack_api", _API_PATH)
assert _SPEC is not None and _SPEC.loader is not None
_api = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_api)

_THREADS_PATH = Path(__file__).resolve().parents[2] / "_threads.py"
_THREADS_SPEC = importlib.util.spec_from_file_location("discord_pack_threads", _THREADS_PATH)
assert _THREADS_SPEC is not None and _THREADS_SPEC.loader is not None
_threads = importlib.util.module_from_spec(_THREADS_SPEC)
_THREADS_SPEC.loader.exec_module(_threads)

_EPHEMERAL = 64
_DISCORD_LIMIT = 2000
_ACTIVE_STATUSES = frozenset({"running", "waiting", "active", "queued"})


def _ephemeral(content: str) -> dict[str, Any]:
    return {"type": 4, "data": {"content": content, "flags": _EPHEMERAL}}


def _deferred() -> dict[str, Any]:
    return {"type": 5, "data": {"flags": _EPHEMERAL}}


def _verify_signature(request: HttpRequest) -> bool:
    headers = {k.lower(): v for k, v in request.headers.items()}
    signature_hex = headers.get("x-signature-ed25519", "")
    timestamp = headers.get("x-signature-timestamp", "")
    if not signature_hex or not timestamp:
        return False
    try:
        key_hex = _api.public_key()
        key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(key_hex))
        signature = bytes.fromhex(signature_hex)
        key.verify(signature, timestamp.encode("utf-8") + request.body)
        return True
    except (ValueError, InvalidSignature, _api.DiscordAPIError):
        return False


def _user_info(payload: dict[str, Any]) -> tuple[str, str]:
    member = payload.get("member")
    raw_user = member.get("user") if isinstance(member, dict) else None
    if not isinstance(raw_user, dict):
        fallback = payload.get("user")
        raw_user = fallback if isinstance(fallback, dict) else {}
    return str(raw_user.get("id") or ""), str(raw_user.get("username") or "user")


def _option_value(data: dict[str, Any], name: str) -> str:
    for opt in data.get("options") or []:
        if isinstance(opt, dict) and opt.get("name") == name:
            return str(opt.get("value") or "")
    return ""


def _format_template(template: str, **values: str) -> str:
    try:
        return template.format(**values)
    except (KeyError, ValueError):
        return template


def _start_thread_run(
    ctx: SourceContext,
    *,
    app_id: str,
    interaction_token: str,
    guild_id: str,
    channel_id: str,
    user_id: str,
    user_name: str,
    channel_post: str,
    thread_name: str,
    run_text: str,
) -> dict[str, Any]:
    def _worker() -> None:
        try:
            msg = _api.post_message(channel_id, channel_post[:2000], timeout=10.0, retries=3)
            thread_id = str(msg["id"])
            _api.create_thread(channel_id, thread_id, thread_name, timeout=10.0, retries=3)
            guild_part = guild_id or "@me"
            thread_url = f"https://discord.com/channels/{guild_part}/{thread_id}"
            reply_to = {
                "application_id": app_id,
                "guild_id": guild_id,
                "channel_id": channel_id,
                "thread_id": thread_id,
                "user_id": user_id,
                "user_name": user_name,
                "thread_url": thread_url,
            }
            ctx.start_run(run_text, reply_to=reply_to)
            reply_text = f"Started in <#{thread_id}> ({thread_url})"
        except _api.DiscordAPIError as exc:
            detail = f"{exc.status} {exc.message}" if exc.status else exc.message
            if exc.status == 403:
                detail = f"{detail}: the bot can't post in this channel"
            reply_text = f"Couldn't start the request ({detail}). You can send it again."
        except Exception as exc:
            reply_text = f"Couldn't start the request ({exc}). You can send it again."

        try:
            _api.edit_interaction_reply(app_id, interaction_token, reply_text)
        except Exception as edit_exc:
            ctx.log(f"discord.interactions: failed to edit deferred reply: {edit_exc}")

    threading.Thread(target=_worker, daemon=True).start()
    return _deferred()


def _handle_status(ctx: SourceContext) -> dict[str, Any]:
    runs = [r for r in ctx.runs() if r.get("status") in _ACTIVE_STATUSES]
    if not runs:
        return _ephemeral("No active or waiting runs.")
    lines: list[str] = []
    for run in runs:
        short_id = str(run.get("id") or "")[:6]
        status = str(run.get("status") or "unknown")
        step = run.get("step")
        detail = f" ({step})" if step else ""
        lines.append(f"- `{short_id}`: {status}{detail}")
    return _ephemeral("\n".join(lines))


def _handle_cancel(ctx: SourceContext, run_ref: str) -> dict[str, Any]:
    ref = run_ref.strip()
    if not ref:
        return _ephemeral("Please provide a run ID.")
    runs = ctx.runs()
    exact = [r["id"] for r in runs if r.get("id") == ref]
    if exact:
        target = exact[0]
    else:
        matches = [r["id"] for r in runs if str(r.get("id") or "").startswith(ref)]
        if len(matches) == 1:
            target = matches[0]
        elif len(matches) > 1:
            return _ephemeral(f"Run ID prefix `{ref}` matches multiple runs.")
        else:
            target = ref
    stopped = ctx.stop(target)
    if stopped:
        return _ephemeral(f"Stopped run `{target[:6]}`.")
    return _ephemeral(f"No active or waiting run found for `{ref}`.")


def _answered_content(payload: dict[str, Any], user_id: str, answer: str) -> str:
    answer_line = f"Answered by <@{user_id}>: {answer}"
    message = payload.get("message")
    question = str(message.get("content") or "") if isinstance(message, dict) else ""
    if not question:
        return answer_line[:_DISCORD_LIMIT]
    full = f"{question}\n\n{answer_line}"
    if len(full) <= _DISCORD_LIMIT:
        return full
    available = _DISCORD_LIMIT - len(answer_line) - 2
    if available <= 3:
        return answer_line[:_DISCORD_LIMIT]
    # As clip() of core/text.py does, but packs import only the public modules
    return f"{question[: available - 3]}...\n\n{answer_line}"


def _handle_button(
    ctx: SourceContext,
    custom_id: str,
    user_id: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    if custom_id.startswith("a:"):
        wait_key = custom_id[2:]
        return {
            "type": 9,
            "data": {
                "custom_id": f"m:{wait_key}",
                "title": "Answer",
                "components": [
                    {
                        "type": 1,
                        "components": [
                            {
                                "type": 4,
                                "custom_id": "answer",
                                "label": "Your answer",
                                "style": 2,
                                "required": True,
                            }
                        ],
                    }
                ],
            },
        }
    if custom_id.startswith("c:"):
        parts = custom_id.split(":", 3)
        if len(parts) == 4:
            wait_key, choice = parts[1], parts[3]
            try:
                ctx.resume_waiting(wait_key, choice)
            except KeyError:
                return _ephemeral("This question was already answered.")
            return {
                "type": 7,
                "data": {
                    "content": _answered_content(payload, user_id, choice),
                    "components": [],
                },
            }
    return _ephemeral("This question was already answered.")


def _handle_modal(
    ctx: SourceContext,
    data: dict[str, Any],
    user_id: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    custom_id = str(data.get("custom_id") or "")
    wait_key = custom_id[2:] if custom_id.startswith("m:") else custom_id
    answer = ""
    for row in data.get("components") or []:
        if not isinstance(row, dict):
            continue
        for comp in row.get("components") or []:
            if isinstance(comp, dict) and "value" in comp:
                answer = str(comp.get("value") or "")
                break
        if answer:
            break
    try:
        ctx.resume_waiting(wait_key, answer)
    except KeyError:
        return _ephemeral("This question was already answered.")
    return {
        "type": 7,
        "data": {
            "content": _answered_content(payload, user_id, answer),
            "components": [],
        },
    }


def routes(config: dict[str, Any], ctx: SourceContext):
    commands: dict[str, str] = dict(config.get("commands") or {})
    message_command = str(config.get("message_command") or "").strip()
    channels = [str(c) for c in (config.get("channels") or []) if c]
    status_commands = bool(config.get("status_commands", True))

    def handle(request: HttpRequest) -> Any:
        if not _verify_signature(request):
            return HttpResponse(401, {"error": "invalid signature"})

        payload = request.json()
        if not isinstance(payload, dict):
            return HttpResponse(400, {"error": "invalid payload"})

        interaction_type = payload.get("type")
        if interaction_type == 1:
            return {"type": 1}

        user_id, user_name = _user_info(payload)
        data = payload.get("data") or {}

        if interaction_type == 3:
            return _handle_button(ctx, str(data.get("custom_id") or ""), user_id, payload)

        if interaction_type == 5:
            return _handle_modal(ctx, data, user_id, payload)

        if interaction_type == 2:
            channel_id = str(payload.get("channel_id") or "")
            guild_id = str(payload.get("guild_id") or "")
            app_id = str(payload.get("application_id") or "")
            interaction_token = str(payload.get("token") or "")
            if channels and channel_id not in channels:
                return _ephemeral("Commands are not enabled in this channel.")

            cmd_name = str(data.get("name") or "")
            cmd_type = int(data.get("type") or 1)

            if status_commands and cmd_type == 1 and cmd_name == "status":
                return _handle_status(ctx)

            if status_commands and cmd_type == 1 and cmd_name == "cancel":
                return _handle_cancel(ctx, _option_value(data, "run"))

            if cmd_type == 1 and cmd_name in commands:
                description = _option_value(data, "description")
                run_text = _format_template(
                    commands[cmd_name],
                    user=user_name,
                    description=description,
                    user_id=user_id,
                    channel_id=channel_id,
                )
                return _start_thread_run(
                    ctx,
                    app_id=app_id,
                    interaction_token=interaction_token,
                    guild_id=guild_id,
                    channel_id=channel_id,
                    user_id=user_id,
                    user_name=user_name,
                    channel_post=f"**/{cmd_name}** from <@{user_id}>: {description}",
                    thread_name=f"{cmd_name}: {description}",
                    run_text=run_text,
                )

            if cmd_type == 3 and message_command and cmd_name == message_command:
                target_id = str(data.get("target_id") or "")
                resolved = (data.get("resolved") or {}).get("messages") or {}
                target_msg = resolved.get(target_id) if isinstance(resolved, dict) else None
                target_msg = target_msg if isinstance(target_msg, dict) else {}
                content = str(target_msg.get("content") or "")
                raw_author = target_msg.get("author")
                author: dict[str, Any] = raw_author if isinstance(raw_author, dict) else {}
                author_name = str(author.get("username") or "unknown")
                run_text = f"Message from {author_name} (sent by {user_name}): {content}"
                return _start_thread_run(
                    ctx,
                    app_id=app_id,
                    interaction_token=interaction_token,
                    guild_id=guild_id,
                    channel_id=channel_id,
                    user_id=user_id,
                    user_name=user_name,
                    channel_post=f"**{message_command}** from <@{user_id}>: {content}",
                    thread_name=content or message_command,
                    run_text=run_text,
                )

            return _ephemeral(f"Unknown command: {cmd_name}")

        return HttpResponse(400, {"error": f"unsupported interaction type: {interaction_type}"})

    return [("POST", "/interactions", handle)]


# The conversation with whoever started a run (see modulus.core.nodes): it happens in the run's thread


def progress(reply_to: Any, event: dict[str, Any], config: dict[str, Any], ctx: Any) -> None:
    _threads.progress(reply_to, event, config, ctx)


def ask(reply_to: Any, question: str, choices: list[str] | None, wait_key: str, config: dict[str, Any], ctx: Any) -> None:
    _threads.ask(reply_to, question, choices, wait_key, config, ctx)


def failed(reply_to: Any, error: str, config: dict[str, Any], ctx: Any) -> None:
    _threads.failed(reply_to, error, config, ctx)


def notify(reply_to: Any, message: str, config: dict[str, Any], ctx: Any) -> None:
    _threads.notify(reply_to, message, config, ctx)
