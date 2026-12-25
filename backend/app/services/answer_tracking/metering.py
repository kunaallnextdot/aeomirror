"""The one way Answer Tracking calls a provider: reserve the cost, call, settle.

Every attempt is recorded before it is sent (see app/core/ai_usage.py), so a run or an
analysis that is interrupted can't lose what it already spent."""
from __future__ import annotations

import asyncio

from app.config import settings
from app.core import ai_usage

from . import providers as provider_registry
from .providers import ProviderResult

_DEFAULT_MAX_OUTPUT = 2000      # projection only, for providers without an output cap


async def query(provider, prompt: str, *, timeout: int, search: bool | None = None) -> ProviderResult:
    """`provider.query`, metered against the current `ai_usage.context`. Raises
    ai_usage.LimitReached, without calling the provider, when a spending limit is reached."""
    searches = (max(1, settings.answer_tracking_anthropic_max_searches)
                if search and provider.name == "anthropic" else 0)
    # The ledger is always used from a thread: waiting for the database must not stop the loop.
    reservation = await asyncio.to_thread(
        ai_usage.reserve, provider.name, provider.model, prompt_chars=len(prompt),
        max_output_tokens=getattr(provider, "max_output_tokens", _DEFAULT_MAX_OUTPUT),
        max_searches=searches, per_call_rate=provider_registry.call_rate(provider.name, bool(search)))
    try:
        res = await provider.query(prompt, timeout=timeout, **({} if search is None else {"search": search}))
    except Exception as exc:
        await asyncio.to_thread(ai_usage.release_if_unbilled, reservation, exc)
        raise
    await asyncio.to_thread(ai_usage.settle, reservation, res.model, res.tokens)
    return res
