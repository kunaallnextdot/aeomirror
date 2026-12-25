"""AI usage ledger and spending limits.

Every paid model call is one `ai_usage` row, written BEFORE the call is sent:
  reserve()  checks the limits and records the call at its projected cost;
  settle()   replaces that with the reported tokens and actual cost;
  release()  removes it, when the call certainly wasn't billed.
A call that times out, or whose process dies, keeps its reservation: money that was
probably spent stays on the books instead of disappearing.

cost_source says where a cost comes from, always operator-configured or published prices:
  - "tokens"         the model's token price times the tokens the provider reported.
  - "per_call_rate"  no token price, but the caller has a configured flat rate per call
                     (Answer Tracking's ANSWER_TRACKING_*_RATE_* settings).
  - "reserved"       still the projection: the outcome was never reported.
  - None             no price is known. Only possible while no spending limit is set.

Limits, per calendar month in UTC: AI_MONTHLY_SPEND_LIMIT_USD for the whole platform and
AI_ORG_MONTHLY_SPEND_LIMIT_USD per org. Check and reservation are one step, so simultaneous
calls can't all take the last dollar; a limit can only be passed by the amount one call
costs above its projection. A call with no known price is refused while a limit is set.
"""
from __future__ import annotations

import logging
import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import case, func, text
from sqlalchemy.orm import Session

from app.config import settings
from app.db.models import AiUsage

log = logging.getLogger("app.ai.usage")


@dataclass
class Tally:
    """What happened to the calls made inside one `context` block."""
    sent: int = 0
    refused: int = 0

    @property
    def blocked(self) -> bool:
        """Our own limits stopped the work before anything was sent."""
        return self.refused > 0 and self.sent == 0


_ctx: ContextVar[tuple[str | None, str, Tally | None]] = ContextVar(
    "ai_usage_ctx", default=(None, "other", None))
_LIMIT_LOCK = 0x41454F02     # Postgres advisory lock: one check-and-reserve at a time
_CHARS_PER_TOKEN = 3         # cautious: English text averages about four
# A dated release of a model ("-20251001" / "-2025-10-01") is priced like its base name.
_DATE_SUFFIX = re.compile(r"-\d{4}-?\d{2}-?\d{2}$")


@contextmanager
def context(org_id: str | None, feature: str):
    """Attribute the AI calls made inside this block to an org and a feature. Carried
    into threads started with run_in_threadpool / asyncio.to_thread. Yields its Tally."""
    tally = Tally()
    token = _ctx.set((org_id, feature, tally))
    try:
        yield tally
    finally:
        _ctx.reset(token)


def current() -> tuple[str | None, str]:
    return _ctx.get()[:2]


# ------------------------------- cost -------------------------------
def price_for(model: str | None) -> dict | None:
    prices = settings.ai_token_prices
    name = (model or "").strip()
    return prices.get(name) or prices.get(_DATE_SUFFIX.sub("", name))


def cost_of(model: str | None, usage: dict | None, *, per_call_rate: float | None = None):
    """(cost_usd, source); (None, None) when no configured price applies."""
    price, usage = price_for(model), usage or {}
    tokens_in, tokens_out = usage.get("input"), usage.get("output")
    if price and tokens_in is not None and tokens_out is not None:
        searches = usage.get("web_searches") or 0
        search_price = price.get("web_search_per_1000")
        if not searches or search_price is not None:
            cost = (tokens_in * price["input"] + tokens_out * price["output"]) / 1_000_000
            return round(cost + searches * (search_price or 0) / 1000, 8), "tokens"
    if per_call_rate:
        return per_call_rate, "per_call_rate"
    return None, None


def projected_cost(model: str | None, *, prompt_chars: int, max_output_tokens: int,
                   max_searches: int = 0, per_call_rate: float | None = None) -> float | None:
    """What a call may cost before it is made, assuming it uses its full output and search
    allowance. None when no price is known."""
    cost, _ = cost_of(model, {"input": prompt_chars // _CHARS_PER_TOKEN + 1,
                              "output": max_output_tokens, "web_searches": max_searches})
    known = [c for c in (cost, per_call_rate) if c]
    return max(known) if known else None


# ------------------------------- ledger -------------------------------
class LimitReached(Exception):
    """A paid call was not made. `reason`: global_budget | org_budget | org_daily_calls |
    unpriced_model | limit_check_failed."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Reservation:
    id: str
    model: str
    per_call_rate: float | None


def reserve(provider: str, model: str, **call) -> Reservation:
    """Check the limits and record the call about to be made in the current context (`call`:
    see _reserve). Raises LimitReached when it must not be made, including when it can't be
    recorded."""
    tally = _ctx.get()[2] or Tally()
    try:
        reservation = _reserve(provider, model, **call)
    except LimitReached:
        tally.refused += 1
        raise
    tally.sent += 1
    return reservation


def _reserve(provider: str, model: str, *, prompt_chars: int, max_output_tokens: int,
             max_searches: int = 0, per_call_rate: float | None = None) -> Reservation:
    from app.db.session import LedgerSession
    org_id, feature = current()
    limited = limits_active()
    cost = projected_cost(model, prompt_chars=prompt_chars, max_output_tokens=max_output_tokens,
                          max_searches=max_searches, per_call_rate=per_call_rate)
    if limited and cost is None:
        log.error("AI call refused: no price is known for model %s (feature=%s). "
                  "Add it to AI_TOKEN_PRICES_JSON.", model, feature)
        raise LimitReached("unpriced_model")
    try:
        with LedgerSession() as db:
            if limited:
                if db.get_bind().dialect.name == "postgresql":
                    db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _LIMIT_LOCK})
                if reason := budget_block(db, org_id, expected_usd=cost):
                    raise LimitReached(reason)
            if (org_id and not feature.startswith("answer_tracking")    # has its own monthly quota
                    and _calls_today(db, org_id) >= settings.ai_org_daily_call_limit):
                log.warning("AI call refused: org %s reached its daily call limit", org_id)
                raise LimitReached("org_daily_calls")
            row = AiUsage(organization_id=org_id, feature=feature, provider=provider, model=model or "",
                          cost_usd=cost, cost_source=None if cost is None else "reserved")
            db.add(row)
            db.commit()
            return Reservation(row.id, model, per_call_rate)
    except LimitReached:
        raise
    except Exception as exc:  # noqa: BLE001 — nothing is spent that can't be accounted for
        log.error("AI call refused: it could not be recorded (%s)", type(exc).__name__)
        raise LimitReached("limit_check_failed") from exc


def settle(res: Reservation, model: str | None, usage: dict | None) -> None:
    """Record what the provider reported. If it named a model we have no price for (an
    alias), the requested model's price applies; if it reported no usage, the reserved cost
    stands. Never raises."""
    from app.db.session import LedgerSession
    usage = usage or {}
    model = model or res.model
    cost, source = cost_of(model if price_for(model) else res.model, usage,
                           per_call_rate=res.per_call_rate)
    values = {"model": model, "input_tokens": usage.get("input"),
              "output_tokens": usage.get("output"), "web_searches": usage.get("web_searches")}
    if cost is not None:
        values.update(cost_usd=cost, cost_source=source)
    try:
        with LedgerSession() as db:
            db.query(AiUsage).filter(AiUsage.id == res.id).update(values, synchronize_session=False)
            db.commit()
    except Exception as exc:  # noqa: BLE001 — the reservation still stands
        log.error("AI usage could not be updated (%s); its reserved cost is kept", type(exc).__name__)


def release_if_unbilled(res: Reservation, exc: BaseException) -> None:
    """After a failed call: drop the reservation if the provider answered with an error, or
    was never reached. Anything else (a timeout, a dropped connection) may have been billed,
    so it stays. Never raises."""
    from app.db.session import LedgerSession
    status = getattr(exc, "status_code", None)
    refused = isinstance(status, int) and status not in (408, 504)      # those are timeouts too
    unsent = type(exc.__cause__).__name__ in ("ConnectError", "ConnectTimeout", "PoolTimeout")
    if not (refused or unsent):
        return
    try:
        with LedgerSession() as db:
            db.query(AiUsage).filter(AiUsage.id == res.id).delete(synchronize_session=False)
            db.commit()
    except Exception as e:  # noqa: BLE001
        log.error("AI reservation could not be released (%s)", type(e).__name__)


# ------------------------------- limits -------------------------------
def month_start(now: datetime | None = None) -> datetime:
    now = now or datetime.utcnow()
    return datetime(now.year, now.month, 1)


def spent_this_month(db: Session, org_id: str | None = None) -> float:
    """Recorded cost this month, reservations included: for one org, or the whole platform."""
    q = db.query(func.coalesce(func.sum(AiUsage.cost_usd), 0.0)).filter(AiUsage.created_at >= month_start())
    if org_id:
        q = q.filter(AiUsage.organization_id == org_id)
    return float(q.scalar() or 0.0)


def budget_block(db: Session, org_id: str | None, *, expected_usd: float = 0.0) -> str | None:
    """Why new AI work must not start ("global_budget" | "org_budget"), or None.
    `expected_usd` is the projected cost of a batch about to start."""
    for limit, scope, reason in (
            (settings.ai_monthly_spend_limit_usd, None, "global_budget"),
            (settings.ai_org_monthly_spend_limit_usd, org_id, "org_budget")):
        if limit is None or (reason == "org_budget" and not org_id):
            continue
        spent = spent_this_month(db, scope)
        if spent >= limit or spent + expected_usd > limit:
            log.error("AI spending limit reached: %s limit=%.2f spent=%.2f org=%s",
                      reason, limit, spent, org_id)
            return reason
    return None


def _calls_today(db: Session, org_id: str) -> int:
    now = datetime.utcnow()
    return (db.query(func.count(AiUsage.id))
            .filter(AiUsage.organization_id == org_id,
                    AiUsage.feature.notlike("answer_tracking%"),
                    AiUsage.created_at >= datetime(now.year, now.month, now.day)).scalar() or 0)


def limits_active() -> bool:
    return (settings.ai_monthly_spend_limit_usd is not None
            or settings.ai_org_monthly_spend_limit_usd is not None)


def unpriced_models() -> list[str]:
    """Configured Claude models that will be refused because no price is known."""
    if not (limits_active() and settings.ai_enabled):
        return []
    return [] if price_for(settings.ai_model) else [settings.ai_model]


def month_summary(db: Session) -> dict:
    """This month's usage by feature and model, for operators."""
    rows = (db.query(AiUsage.feature, AiUsage.provider, AiUsage.model, func.count(AiUsage.id),
                     func.sum(AiUsage.input_tokens), func.sum(AiUsage.output_tokens),
                     func.sum(AiUsage.web_searches), func.sum(AiUsage.cost_usd),
                     func.sum(case((AiUsage.cost_usd.is_(None), 1), else_=0)),
                     func.sum(case((AiUsage.cost_source == "reserved", 1), else_=0)))
            .filter(AiUsage.created_at >= month_start())
            .group_by(AiUsage.feature, AiUsage.provider, AiUsage.model).all())
    return {
        "month_start": month_start(),
        "known_cost_usd": round(spent_this_month(db), 4),
        "limit_usd": settings.ai_monthly_spend_limit_usd,
        "org_limit_usd": settings.ai_org_monthly_spend_limit_usd,
        "calls_without_known_cost": int(sum(r[8] or 0 for r in rows)),
        # Timed out or interrupted: counted at their projected cost.
        "calls_at_reserved_cost": int(sum(r[9] or 0 for r in rows)),
        "unpriced_models": unpriced_models(),
        "by_model": [{"feature": r[0], "provider": r[1], "model": r[2], "calls": r[3],
                      "input_tokens": r[4] or 0, "output_tokens": r[5] or 0,
                      "web_searches": r[6] or 0, "known_cost_usd": round(r[7] or 0.0, 4)}
                     for r in rows],
    }
