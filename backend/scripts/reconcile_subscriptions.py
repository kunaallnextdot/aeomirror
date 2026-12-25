"""Compare local subscriptions with the payment provider.

Versions before 2026-12 recorded a cancellation, refund, dispute or organization deletion
without telling Stripe, so some customers may still be charged. This lists every subscription
whose local and provider state disagree.

    python -m scripts.reconcile_subscriptions                      # report only, changes nothing
    python -m scripts.reconcile_subscriptions --apply sub_123      # fix one, to try it out
    python -m scripts.reconcile_subscriptions --apply-all          # fix every eligible one

Applying does exactly one thing: schedules, at the provider, a cancellation the customer
already asked for ("CANCEL REQUESTED, STILL RENEWING"). It never cancels immediately, never
refunds, never re-sends one that the provider had confirmed and that was then undone there,
and never touches the other findings, which need a person's decision:

  ENDED HERE, STILL BILLED        access ended here, but the provider still charges.
  ORGANIZATION DELETED, ...       the same, and nobody is left who could cancel.
  TOLD IT WAS CANCELLED, ...      we emailed a cancellation, but nothing records it now. The
                                  customer may have resumed since: ask, or check with Stripe.

"paid since" counts renewals recorded after the cancellation email: likely refunds.

Exit status: 0 nothing to do, 1 something needs attention, 2 the check itself was incomplete.
"""
from __future__ import annotations

import argparse
import sys

from app.billing.providers import get_provider
from app.billing.providers.base import ProviderError
from app.billing.service import _LOCAL_PREFIX, _apply_state
from app.config import settings
from app.db.models import (
    PAY_SUCCEEDED, SUB_CANCELED, Invoice, NotificationLog, Organization, Payment, Subscription,
)
from app.db.session import SessionLocal

CANCEL_REQUESTED = "CANCEL REQUESTED, STILL RENEWING"


def _told_cancelled_at(db, sub: Subscription):
    """When we last emailed this customer that the subscription was cancelled."""
    rows = (db.query(NotificationLog)
            .filter(NotificationLog.organization_id == sub.organization_id,
                    NotificationLog.kind == "subscription_cancelled")
            .order_by(NotificationLog.created_at.desc()).all())
    return next((n.created_at for n in rows if (n.meta or {}).get("subscription_id") == sub.id), None)


def _paid_since(db, sub: Subscription, since) -> int:
    return (db.query(Payment.id).join(Invoice, Invoice.payment_id == Payment.id)
            .filter(Invoice.subscription_id == sub.id, Payment.status == PAY_SUCCEEDED,
                    Payment.created_at > since).count()) if since else 0


def classify(db, sub: Subscription, state, told_at) -> str | None:
    if state.status == SUB_CANCELED:
        return None if sub.status == SUB_CANCELED else "ended at provider, still live here"
    if db.get(Organization, sub.organization_id) is None:
        return "ORGANIZATION DELETED, STILL BILLED"
    if sub.status == SUB_CANCELED:
        return "ENDED HERE, STILL BILLED"
    if not state.cancel_at_period_end:
        if sub.cancel_at_period_end and sub.cancel_confirmed_at is None:
            return CANCEL_REQUESTED
        if told_at and not sub.cancel_at_period_end:
            return "TOLD IT WAS CANCELLED, STILL RENEWING"
    if state.status != sub.status or bool(state.cancel_at_period_end) != bool(sub.cancel_at_period_end):
        return "status differs (corrects itself on the next webhook)"
    return None


def _apply(db, sub_id: str) -> bool:
    """Schedule the requested cancellation, unless the customer changed their mind while the
    report was running: the row is locked and read again first."""
    sub = (db.query(Subscription).filter(Subscription.id == sub_id)
           .populate_existing().with_for_update().one())
    if sub.status == SUB_CANCELED or not sub.cancel_at_period_end or sub.cancel_confirmed_at:
        db.rollback()
        return False
    state = get_provider(sub.provider).cancel_subscription(sub.provider_subscription_id, at_period_end=True)
    _apply_state(sub, state, authoritative=True)
    db.commit()
    return True


def reconcile(db, *, apply: bool = False, only: set[str] | None = None, out=print) -> dict:
    """`apply` fixes eligible findings, limited to the provider ids in `only` when given."""
    counts = {"checked": 0, "drift": 0, "fixed": 0, "errors": 0}
    ids = [r[0] for r in db.query(Subscription.id)
           .filter(Subscription.provider_subscription_id.isnot(None),
                   ~Subscription.provider_subscription_id.like(f"{_LOCAL_PREFIX}%"))
           .order_by(Subscription.created_at).all()]
    for sub_id in ids:
        sub = db.get(Subscription, sub_id)
        ref = sub.provider_subscription_id
        counts["checked"] += 1
        try:
            state = get_provider(sub.provider).fetch_subscription(ref)
            told_at = _told_cancelled_at(db, sub)
            problem = classify(db, sub, state, told_at)
            if not problem:
                continue
            counts["drift"] += 1
            paid = _paid_since(db, sub, told_at)
            out(f"org={sub.organization_id} subscription={ref} local={sub.status} "
                f"provider={state.status} period_end={state.current_period_end}: {problem}"
                + (f" | cancelled {told_at:%Y-%m-%d}, paid since: {paid}" if told_at else ""))
            if apply and problem == CANCEL_REQUESTED and (only is None or ref in only):
                if _apply(db, sub_id):
                    counts["fixed"] += 1
                    out("  -> cancellation scheduled at the provider")
                else:
                    out("  -> skipped: it changed while this was running")
        except (ProviderError, ValueError) as e:    # ValueError: a provider we don't know
            counts["errors"] += 1
            hint = (" (not found: is this the right Stripe account and mode?)"
                    if getattr(e, "status_code", None) == 404 else "")
            out(f"subscription={ref}: could not be checked: {e}{hint}")
        finally:
            db.rollback()       # release locks; the report itself never writes
    return counts


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--apply", nargs="+", metavar="SUBSCRIPTION_ID")
    group.add_argument("--apply-all", action="store_true")
    args = parser.parse_args()
    if not settings.stripe_configured:
        print("STRIPE_SECRET_KEY is not set: nothing can be checked.")
        return 2
    live = "_live_" in (settings.stripe_secret_key or "")
    print(f"Stripe mode: {'LIVE' if live else 'test'} | "
          f"{'APPLYING' if args.apply or args.apply_all else 'report only'}")
    db = SessionLocal()
    try:
        counts = reconcile(db, apply=bool(args.apply or args.apply_all),
                           only=set(args.apply) if args.apply else None)
    finally:
        db.close()
    print(counts)
    if counts["errors"]:
        return 2
    return 1 if counts["drift"] > counts["fixed"] else 0


if __name__ == "__main__":
    sys.exit(main())
