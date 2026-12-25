"""Service layer for answer tracking: ownership lookups, the pre-run cost estimate,
the cost guards (dedup interval + monthly run limit), and the scheduling due-logic.

`create_run` is the one gate every live run passes, manual or scheduled: plan, run already
in progress, minimum interval, monthly quota, provider setup and AI budget. Answer Simulator
runs share the prompt_runs table but make no provider calls, so nothing here counts them.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.billing import entitlements
from app.billing.plans import ENTITLEMENTS
from app.config import settings
from app.core import ai_usage
from app.db.models import (
    RUN_COMPLETED, RUN_FAILED, RUN_PARTIAL, RUN_PENDING, RUN_RUNNING,
    USAGE_ANSWER_TRACKING_RUN,
    Monitor, Organization, PromptRun, PromptSet, Subscription, TrackedPrompt, UsageEvent,
)

from . import providers as provider_registry
from .errors import RunRefused

log = logging.getLogger("app.answer_tracking.service")

# Runs whose cost has already been spent — used for dedup + cadence anchoring.
_CONSUMING_STATUSES = (RUN_COMPLETED, RUN_PARTIAL)
_LIVE = PromptRun.run_mode == "provider_tracking"      # excludes Answer Simulator runs


# --------------------------- ownership ---------------------------
def owned_prompt_set(db: Session, org_id: str, prompt_set_id: str) -> PromptSet | None:
    ps = db.get(PromptSet, prompt_set_id)
    if not ps or ps.organization_id != org_id:
        return None
    return ps


def owned_monitor(db: Session, org_id: str, monitor_id: str) -> Monitor | None:
    m = db.get(Monitor, monitor_id)
    if not m or m.organization_id != org_id:
        return None
    return m


def prompt_set_for_monitor(db: Session, org_id: str, monitor_id: str,
                           *, create: bool = True) -> PromptSet | None:
    """The ONE prompt list for a site. A monitor has exactly one prompt set (the concept is
    hidden from the user); this resolves it, creating it lazily when `create`. Deterministic:
    if a monitor somehow has several legacy sets, the earliest-created is canonical (the others
    are never deleted, just not surfaced). Returns None when the monitor isn't owned."""
    monitor = owned_monitor(db, org_id, monitor_id)
    if monitor is None:
        return None
    ps = (db.query(PromptSet)
          .filter(PromptSet.organization_id == org_id, PromptSet.monitor_id == monitor_id)
          .order_by(PromptSet.created_at).first())
    if ps is None and create:
        ps = PromptSet(organization_id=org_id, monitor_id=monitor_id,
                       name=(monitor.name or monitor.normalized_url or "Prompts"))
        db.add(ps)
        db.commit()
        db.refresh(ps)
    return ps


def _domain_root(value: str | None) -> str:
    """Second-level label of a domain/url ('acme' from https://www.acme.com/x)."""
    d = (value or "").strip().lower()
    if not d:
        return ""
    d = d.split("//")[-1].split("/")[0]
    if d.startswith("www."):
        d = d[4:]
    labels = [p for p in d.split(".") if p]
    return labels[-2] if len(labels) >= 2 else (labels[0] if labels else "")


def suggest_prompts(monitor: Monitor) -> list[str]:
    """Three category-style starter prompts seeded from the site's brand name / domain, as
    one-tap starting points when adding a prompt (CHANGE 4). NOTE: there is no detected-category
    field in the scan model, so these are brand/domain-seeded templates, not category-derived."""
    brand = (monitor.brand_name or monitor.name or "").strip()
    label = brand or _domain_root(monitor.brand_domain or monitor.normalized_url).title() or "your brand"
    return [
        f"best alternatives to {label}",
        f"top {label} competitors compared",
        f"what are the best tools like {label} for teams",
    ]


def active_prompts(db: Session, prompt_set_id: str) -> list[TrackedPrompt]:
    return (db.query(TrackedPrompt)
            .filter(TrackedPrompt.prompt_set_id == prompt_set_id,
                    TrackedPrompt.is_active.is_(True))
            .order_by(TrackedPrompt.created_at)
            .all())[:settings.answer_tracking_max_prompts]


def prompt_count(db: Session, prompt_set_id: str) -> int:
    """Total prompts in a set (active + inactive) — the hard cap counts every prompt."""
    return (db.query(TrackedPrompt)
            .filter(TrackedPrompt.prompt_set_id == prompt_set_id).count())


# --------------------------- estimate ---------------------------
def estimate_run(db: Session, prompt_set: PromptSet) -> dict:
    """Projected call count + estimated USD for ONE run of this set. Includes BOTH phases:
    the answer-provider calls AND the extraction pass (one extraction call per stored
    answer). Counts BASE runs only — the adaptive third run is conditional and cannot be
    projected, so actual cost may run slightly higher (documented tolerance)."""
    prompts = active_prompts(db, prompt_set.id)
    providers = provider_registry.enabled_providers()
    runs_per = max(1, settings.answer_tracking_runs_per_prompt)
    search = settings.answer_tracking_enable_search
    calls_per_provider = len(prompts) * runs_per
    # Answer calls use the SEARCH rate when web search is enabled (FIX: search is billed);
    # extraction (below) always uses the base rate.
    per_provider = [
        {"provider": p.name, "model": p.model, "calls": calls_per_provider,
         "cost_usd": round(calls_per_provider * provider_registry.call_rate(p.name, search), 6)}
        for p in providers
    ]
    answer_calls = calls_per_provider * len(providers)
    answer_cost = round(sum(pp["cost_usd"] for pp in per_provider), 6)

    # Extraction: ONE call per stored answer (FIX3 — this was previously ignored, making
    # the estimate ~half the real cost). Priced at the extraction provider's rate.
    ex_provider = settings.answer_tracking_extraction_provider.strip().lower()
    extraction_calls = answer_calls
    extraction_cost = round(extraction_calls * provider_registry.rate_for(ex_provider), 6)
    total_cost = round(answer_cost + extraction_cost, 6)

    return {
        "prompt_set_id": prompt_set.id,
        "active_prompts": len(prompts),
        "runs_per_prompt": runs_per,
        "providers": [p.name for p in providers],
        "call_count": answer_calls,                 # answer-provider calls
        "search_enabled": search,                   # answer calls priced with search when true
        "answer_cost_usd": answer_cost,
        "extraction_calls": extraction_calls,
        "extraction_provider": ex_provider,
        "extraction_cost_usd": extraction_cost,
        "estimated_cost_usd": total_cost,           # answer + extraction (the real total)
        "per_provider": per_provider,
        "note": "Base runs only; the adaptive third run is conditional and not included, "
                "so actual cost may be a little higher.",
    }


# --------------------------- run guards ---------------------------
def _month_start(now: datetime) -> datetime:
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def runs_this_month(db: Session, org_id: str, now: datetime) -> int:
    return entitlements.answer_tracking_runs_since(db, org_id, _month_start(now))


def last_consuming_run(db: Session, prompt_set_id: str) -> PromptRun | None:
    return (db.query(PromptRun)
            .filter(PromptRun.prompt_set_id == prompt_set_id, _LIVE,
                    PromptRun.status.in_(_CONSUMING_STATUSES))
            .order_by(PromptRun.created_at.desc())
            .first())


def _run_in_progress(db: Session, prompt_set_id: str) -> bool:
    """Whether a live run of this set is executing. Runs older than the timeout belong to a
    process that died: they are closed as failed so they can't block the set forever."""
    cutoff = datetime.utcnow() - timedelta(minutes=settings.answer_tracking_inflight_timeout_minutes)
    busy = False
    for run in (db.query(PromptRun)
                .filter(PromptRun.prompt_set_id == prompt_set_id, _LIVE,
                        PromptRun.status.in_((RUN_PENDING, RUN_RUNNING))).all()):
        if (run.started_at or run.created_at) < cutoff:
            run.status, run.completed_at = RUN_FAILED, datetime.utcnow()
            log.warning("answer-tracking: closing abandoned run=%s", run.id)
        else:
            busy = True
    return busy


def create_run(db: Session, prompt_set: PromptSet, *, now: datetime | None = None,
               can_override: bool = False, override: bool = False,
               actor_user_id: str | None = None, scheduled: bool = False) -> PromptRun:
    """Create a PENDING run after enforcing the guards, and count it against the month's
    quota in the same transaction. Raises RunRefused when a guard blocks it. `override`
    (honored only when `can_override`) bypasses the dedup INTERVAL — never the plan, the
    monthly limit or the budget — and every applied override is logged."""
    now = now or datetime.utcnow()
    # One decision at a time per org, held until commit/rollback: two simultaneous requests
    # can't both see the last free slot. (A no-op on SQLite, which has no row locks.)
    db.query(Organization.id).filter(
        Organization.id == prompt_set.organization_id).with_for_update().first()
    try:
        _check_run_allowed(db, prompt_set, now, can_override=can_override, override=override,
                           actor_user_id=actor_user_id, scheduled=scheduled)
    except RunRefused:
        db.commit()     # releases the lock; keeps any abandoned run closed above
        raise

    run = PromptRun(organization_id=prompt_set.organization_id, prompt_set_id=prompt_set.id,
                    monitor_id=prompt_set.monitor_id)
    db.add(run)
    db.add(UsageEvent(organization_id=prompt_set.organization_id, kind=USAGE_ANSWER_TRACKING_RUN,
                      created_at=now))
    db.commit()
    db.refresh(run)
    return run


def _check_run_allowed(db: Session, prompt_set: PromptSet, now: datetime, *, can_override: bool,
                       override: bool, actor_user_id: str | None, scheduled: bool) -> None:
    org_id = prompt_set.organization_id
    access = entitlements.answer_tracking_access(db, org_id)

    # 1) Plan — recurring runs are a paid feature.
    if scheduled and not access["scheduled"]:
        raise RunRefused("Scheduled Answer Tracking is a Pro feature.", reason="plan", status_code=402)

    # 2) One run of a set at a time.
    if _run_in_progress(db, prompt_set.id):
        raise RunRefused("A run for this prompt set is already in progress.",
                         reason="in_progress", status_code=409)

    # 3) Dedup interval — refuse if a run of this set completed too recently.
    interval = timedelta(hours=settings.answer_tracking_min_run_interval_hours)
    last = last_consuming_run(db, prompt_set.id)
    if last is not None:
        anchor = last.completed_at or last.started_at or last.created_at
        next_eligible = anchor + interval
        if now < next_eligible:
            if override and can_override:
                log.warning(
                    "answer-tracking: interval override applied org=%s prompt_set=%s "
                    "user=%s next_eligible=%s",
                    prompt_set.organization_id, prompt_set.id, actor_user_id,
                    next_eligible.isoformat(),
                )
            else:
                raise RunRefused(
                    f"A run for this prompt set completed recently. Next run allowed at "
                    f"{next_eligible.isoformat()}Z.",
                    reason="interval", next_eligible=next_eligible,
                )

    # 4) Monthly quota — the plan's allowance, capped by the operational limit.
    limit = access["monthly_runs"]
    if limit is not None and runs_this_month(db, org_id, now) >= limit:
        upgrade = " Upgrade to Pro for more runs and automatic tracking." if access["plan_limited"] else ""
        raise RunRefused(
            f"Monthly run limit reached ({limit} run{'' if limit == 1 else 's'} this month for "
            f"this organization).{upgrade}",
            reason="monthly_limit", status_code=402 if access["plan_limited"] else 429,
        )

    # 5) A run that would make no calls must not use up quota or start the schedule.
    estimate = estimate_run(db, prompt_set)
    if not estimate["active_prompts"]:
        raise RunRefused("Add at least one active prompt before running.",
                         reason="no_prompts", status_code=409)
    active = (db.query(TrackedPrompt).filter(TrackedPrompt.prompt_set_id == prompt_set.id,
                                             TrackedPrompt.is_active.is_(True)).count())
    if access["prompts_plan_limited"] and active > access["max_prompts"]:
        # Refused rather than cut short: the customer chooses which prompts matter.
        raise RunRefused(
            f"Runs on your plan cover up to {access['max_prompts']} active prompts, and this set "
            f"has {active}. Turn some off, or upgrade to Pro to run them all.",
            reason="prompt_limit", status_code=402)
    if not estimate["providers"]:
        raise RunRefused("No AI providers are configured for Answer Tracking.",
                         reason="no_providers", status_code=409)

    # 6) AI budget — the whole projected run has to fit.
    blocked = ai_usage.budget_block(db, org_id, expected_usd=estimate["estimated_cost_usd"])
    if blocked:
        raise RunRefused("Answer Tracking is paused because this month's AI budget has been "
                         "reached. It resumes next month.", reason=blocked)


# --------------------------- scheduling due-logic ---------------------------
def is_due(db: Session, prompt_set: PromptSet, now: datetime) -> bool:
    """True when this set is due for a scheduled run: it has had at least one prior run
    and at least ANSWER_TRACKING_FREQUENCY_DAYS have elapsed since that run started.
    biweekly => 14 days apart (NOT twice per week). The very first run is manual, so a
    set with no prior run is never auto-scheduled."""
    last = last_consuming_run(db, prompt_set.id)
    if last is None or last.started_at is None:
        return False
    elapsed = now - last.started_at
    return elapsed >= timedelta(days=settings.answer_tracking_frequency_days)


def due_prompt_sets(db: Session, now: datetime) -> list[PromptSet]:
    """Sets due for a scheduled run, longest-waiting first, in orgs whose plan includes
    scheduling. One query: this runs on every scheduler pass. A set with any live run in
    the last ANSWER_TRACKING_SCHEDULE_RETRY_HOURS is left alone, so a provider outage can't
    burn the month's quota in a few passes."""
    last_ok = (db.query(PromptRun.prompt_set_id.label("set_id"),
                        func.max(PromptRun.started_at).label("started_at"))
               .filter(_LIVE, PromptRun.status.in_(_CONSUMING_STATUSES))
               .group_by(PromptRun.prompt_set_id).subquery())
    tried_recently = (db.query(PromptRun.prompt_set_id)
                      .filter(_LIVE, PromptRun.started_at > now - timedelta(
                          hours=settings.answer_tracking_schedule_retry_hours)))
    q = (db.query(PromptSet)
         .join(last_ok, last_ok.c.set_id == PromptSet.id)
         .filter(last_ok.c.started_at <= now - timedelta(days=settings.answer_tracking_frequency_days),
                 PromptSet.id.notin_(tried_recently)))
    if settings.billing_enforced:
        plans = [code for code, ent in ENTITLEMENTS.items() if ent.get("answer_tracking_scheduled")]
        q = q.filter(PromptSet.organization_id.in_(
            db.query(Subscription.organization_id)
            .filter(entitlements.grants_access(now), Subscription.plan_code.in_(plans))))
    return q.order_by(last_ok.c.started_at).all()
