"""Route durable demo jobs into the existing native reply dispatcher."""
from __future__ import annotations

import asyncio

from services.messenger.outbound import build_delivery_plan, UnsupportedMessengerDelivery
from services.messenger.reply_dispatcher import send_reply_bundle
from services.messenger.text_ui import MessengerReply


async def deliver_native_demo_replies(user_id: int, platform: str, replies: list[MessengerReply]) -> None:
    if platform not in {"max", "vk"}:
        raise ValueError("invalid native demo platform")
    plan = await asyncio.to_thread(build_delivery_plan, int(user_id), preferred_platform=platform)
    if plan.platform != platform or not plan.external_user_id:
        raise UnsupportedMessengerDelivery("scheduled demo messenger identity unavailable")
    # Engine's canonical provider scope carries the durable job ID across
    # retries. Never fall back to another messenger or a raw internal ID.
    await send_reply_bundle(platform, plan.external_user_id, int(user_id), replies, require_text_receipt=True)
