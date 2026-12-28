"""Shared exact messenger acknowledgement contract (no provider I/O)."""
from __future__ import annotations

import hashlib
from typing import Any


def receipt_digest(platform: str, external: str, result: Any) -> str | None:
    """Accept only a concrete provider message reference and matching recipient where supplied."""
    reference = None
    if platform == "vk" and type(result) is int and result > 0:
        reference = str(result)  # response to the exact user_id request
    elif platform == "max" and isinstance(result, dict):
        recipient, body = result.get("recipient"), result.get("body")
        if (isinstance(recipient, dict) and recipient.get("chat_type") == "dialog"
                and str(recipient.get("user_id")) == external and isinstance(body, dict)
                and isinstance(body.get("mid"), str) and 0 < len(body["mid"].strip()) <= 256):
            reference = body["mid"]
    elif platform == "telegram":
        chat = getattr(result, "chat", None)
        message = getattr(result, "message_id", None)
        if chat is not None and getattr(chat, "type", "") == "private" and str(getattr(chat, "id", "")) == external and type(message) is int and message > 0:
            reference = str(message)
    return hashlib.sha256(f"{platform}:{external}:{reference}".encode()).hexdigest() if reference is not None else None
