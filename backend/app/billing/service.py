"""Billing service (Phase 9): checkout creation, webhook event processing, invoice
generation and subscription lifecycle. All provider webhooks funnel through the
single, idempotent `process_event` so state changes are consistent and a duplicate
webhook can never double-apply. Frontend-reported status is never trusted — only
verified provider events (or the dev-completion path) change state.

The payment provider is the source of truth for a subscription. Cancelling and resuming
call the provider first and are recorded only once it confirms; webhook handlers re-read
the subscription from the provider, because events can arrive late, twice or out of order.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from sqlalchemy import and_, func, or_, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.billing import emails
from app.billing.plans import PLAN_DEFS, PLAN_PRO, PLAN_REPORT, plan_price_cents
from app.billing.providers import get_provider, provider_names
from app.billing.providers.base import (
    PaymentProvider, ProviderError, ProviderEvent, ProviderSubscription,
)
from app.config import settings
from app.core.security import generate_token
from app.db.models import (
    KIND_ONE_TIME_REPORT, KIND_SUBSCRIPTION, PAY_DISPUTED, PAY_FAILED,
    PAY_PENDING, PAY_REFUNDED, PAY_SUCCEEDED,
    SUB_ACTIVE, SUB_CANCELED, SUB_PAST_DUE, Invoice, Organization, Payment,
    PaymentEvent, Scan, Subscription,
)

logger = logging.getLogger("aeomirror.billing")

_PERIOD_DAYS = 30            # fallback only: the provider's own dates are used when known
_LIVE = (SUB_ACTIVE, SUB_PAST_DUE)   # the provider may still charge for these
_LOCAL_PREFIX = "dev_sub_"   # dev-completed checkouts: no subscription exists anywhere else
# How long past its period end a subscription may go before we ask the provider about it.
_OVERDUE_GRACE = timedelta(days=1)
_GRACE_CHECK_AHEAD = timedelta(hours=2)     # the sync runs hourly
_INVOICE_NUMBER_LOCK = 0x41454F01   # arbitrary, but unique among this app's advisory locks


# ------------------------------- checkout -------------------------------
def create_checkout(db: Session, *, org: Organization, user, plan_code: str,
                    scan_id: str | None = None, provider_name: str | None = None) -> dict:
    plan = next((p for p in PLAN_DEFS if p["code"] == plan_code), None)
    if not plan or plan_code not in (PLAN_PRO, PLAN_REPORT):
        raise ValueError("Only 'pro' and 'report' are purchasable.")

    kind = KIND_SUBSCRIPTION if plan_code == PLAN_PRO else KIND_ONE_TIME_REPORT
    if kind == KIND_ONE_TIME_REPORT:
        if not scan_id:
            raise ValueError("A scan_id is required to buy a one-time report.")
        scan = db.get(Scan, scan_id)
        if not scan or scan.organization_id != org.id:
            raise ValueError("Scan not found for this organization.")

    if plan_code == PLAN_PRO and current_active_pro(db, org.id):
        raise ValueError("This organization already has an active Pro subscription.")
    if plan_code == PLAN_PRO and live_subscriptions(db, org.id):
        # Still open at the provider: a second checkout would bill the customer twice.
        raise ValueError("This organization has a Pro subscription with an unpaid invoice. "
                         "Cancel it before starting a new one.")

    amount = plan_price_cents(plan_code)
    reference = generate_token()[:32]
    payment = Payment(
        organization_id=org.id, user_id=getattr(user, "id", None),
        provider=(provider_name or settings.payment_provider), kind=kind,
        plan_code=plan_code, scan_id=scan_id, amount_cents=amount,
        currency=settings.billing_currency, status=PAY_PENDING, reference=reference,
        description=f"{plan['name']} purchase",
    )
    db.add(payment)
    db.commit()
    db.refresh(payment)

    provider = get_provider(provider_name)
    result = provider.create_checkout(
        reference=reference, kind=kind, plan_code=plan_code, amount_cents=amount,
        currency=settings.billing_currency,
        customer_email=getattr(user, "email", None),
        success_url=f"{settings.app_base_url}/billing?status=success",
        cancel_url=f"{settings.app_base_url}/billing?status=cancelled",
        metadata={"reference": reference, "org_id": org.id,
                  "plan": plan_code, "kind": kind, "scan_id": scan_id or ""},
    )
    if result.provider_ref:
        payment.provider_payment_id = result.provider_ref
        db.commit()
    return {"checkout_url": result.checkout_url, "reference": reference,
            "payment_id": payment.id, "dev_mode": result.dev_mode}


def current_active_pro(db: Session, org_id: str) -> Subscription | None:
    return (db.query(Subscription)
            .filter(Subscription.organization_id == org_id,
                    Subscription.plan_code == PLAN_PRO,
                    Subscription.status == SUB_ACTIVE)
            .first())


def live_subscriptions(db: Session, org_id: str, *, lock: bool = False) -> list[Subscription]:
    """Pro subscriptions the provider may still be charging for, newest first. Normally at
    most one; two finished checkouts can produce two."""
    q = (db.query(Subscription)
         .filter(Subscription.organization_id == org_id, Subscription.plan_code == PLAN_PRO,
                 Subscription.status.in_(_LIVE))
         .order_by(Subscription.created_at.desc()))
    return (q.populate_existing().with_for_update() if lock else q).all()


# ------------------------------- provider state -------------------------------
def _is_local(ref: str | None) -> bool:
    """True when there is no provider-side subscription behind this id."""
    return not ref or ref.startswith(_LOCAL_PREFIX)


def _provider_for(name: str | None) -> PaymentProvider:
    """The provider that owns a record ("dev" events belong to the configured one)."""
    return get_provider(name if name in provider_names() else None)


def _apply_state(sub: Subscription, state: ProviderSubscription, *, authoritative: bool) -> None:
    """Copy provider state onto the local row. `authoritative` = just read from the
    provider; otherwise it comes from an event payload that may be out of date, which can
    neither revive an ended subscription nor move its period backwards."""
    if not authoritative and sub.status == SUB_CANCELED:
        return
    before = sub.status
    if state.status:
        sub.status = state.status
    if sub.status != SUB_PAST_DUE:
        sub.past_due_since = sub.payment_url = sub.grace_ended_notice_at = None
    elif before != SUB_PAST_DUE and state.payment_failed:
        # The grace period starts once per failure: later retries don't extend it.
        sub.past_due_since = datetime.utcnow()
    if state.cancel_at_period_end:
        sub.cancel_at_period_end = True
        sub.cancel_confirmed_at = sub.cancel_confirmed_at or datetime.utcnow()
    elif state.cancel_at_period_end is False:
        if (sub.cancel_at_period_end and sub.cancel_confirmed_at is None
                and not _is_local(sub.provider_subscription_id) and sub.status != SUB_CANCELED):
            # The provider never heard of it. Keep the customer's request, or nothing would
            # be left to show that it still has to be sent (scripts/reconcile_subscriptions.py).
            logger.error("subscription %s: a requested cancellation was never sent to the provider", sub.id)
        else:
            sub.cancel_at_period_end, sub.cancel_confirmed_at = False, None
    if state.current_period_end and (
            authoritative or not sub.current_period_end
            or state.current_period_end >= sub.current_period_end):
        sub.current_period_start = state.current_period_start or sub.current_period_start
        sub.current_period_end = state.current_period_end
    if state.customer_id:
        sub.provider_customer_id = state.customer_id
    if sub.status == SUB_CANCELED:
        sub.canceled_at = sub.canceled_at or state.canceled_at or datetime.utcnow()
    else:
        sub.canceled_at = None
    sub.updated_at = datetime.utcnow()


def _sync(sub: Subscription, payload: ProviderSubscription | None) -> None:
    """Bring `sub` up to date from the provider, or from the event payload when no
    provider credentials are configured. A provider failure raises: the event then fails
    and is redelivered, rather than being applied from possibly stale data."""
    provider = _provider_for(sub.provider)
    if provider.configured and not _is_local(sub.provider_subscription_id):
        _apply_state(sub, provider.fetch_subscription(sub.provider_subscription_id), authoritative=True)
    elif payload is not None:
        _apply_state(sub, payload, authoritative=False)


def _end_now(sub: Subscription) -> None:
    """End a subscription immediately, at the provider first."""
    if _is_local(sub.provider_subscription_id):
        state = ProviderSubscription(id=sub.provider_subscription_id or "", status=SUB_CANCELED)
    else:
        state = _provider_for(sub.provider).cancel_subscription(
            sub.provider_subscription_id, at_period_end=False)
    _apply_state(sub, state, authoritative=True)


# ------------------------------- invoices -------------------------------
def _next_invoice_number(db: Session) -> str:
    # From the highest number issued, not a row count: a count repeats a number (and so
    # fails the UNIQUE constraint) as soon as any invoice row is missing.
    if db.get_bind().dialect.name == "postgresql":
        # One number at a time, until commit: two customers paying at the same moment must
        # not pick the same number, which would roll back one of their activations.
        db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _INVOICE_NUMBER_LOCK})
    prefix = f"AEO-{datetime.utcnow().year}-"
    last = (db.query(Invoice.number).filter(Invoice.number.like(f"{prefix}%"))
            .order_by(func.length(Invoice.number).desc(), Invoice.number.desc()).first())
    tail = last[0][len(prefix):] if last else ""
    return f"{prefix}{(int(tail) if tail.isdigit() else 0) + 1:05d}"


def _create_invoice(db: Session, *, org_id, payment, subscription=None,
                    period_start=None, period_end=None) -> Invoice:
    """Add an invoice to the current transaction (the caller commits)."""
    inv = Invoice(
        organization_id=org_id,
        subscription_id=getattr(subscription, "id", None),
        payment_id=getattr(payment, "id", None),
        number=_next_invoice_number(db),
        amount_cents=payment.amount_cents, currency=payment.currency,
        status="paid", period_start=period_start, period_end=period_end,
        description=payment.description,
    )
    db.add(inv)
    db.flush()
    return inv


# ------------------------------- webhook processing -------------------------------
def _ref_from(data: dict) -> str | None:
    if not isinstance(data, dict):
        return None
    return (data.get("reference") or data.get("client_reference_id")
            or (data.get("metadata") or {}).get("reference"))


def _id_of(value) -> str | None:
    """An object reference: the id itself, or the expanded object carrying it."""
    value = value.get("id") if isinstance(value, dict) else value
    return value if isinstance(value, str) and value else None


def _event_row(db: Session, event: ProviderEvent) -> PaymentEvent:
    """The ledger row for this event, reused when an earlier delivery already created it."""
    def existing():
        return (db.query(PaymentEvent)
                .filter(PaymentEvent.provider_event_id == event.id).first()) if event.id else None
    row = existing()
    if row is None:
        row = PaymentEvent(provider=event.provider, provider_event_id=event.id or None,
                           type=event.type, payload=event.data, processed=False)
        db.add(row)
        try:
            db.commit()
        except IntegrityError:      # the same event is being delivered twice at once
            db.rollback()
            row = existing()
            if row is None:
                raise
    return row


def process_event(db: Session, event: ProviderEvent) -> str:
    """Idempotently apply a normalized provider event. Returns 'processed' | 'duplicate' |
    'ignored' (a type we don't handle) | 'unmatched' (nothing of ours to apply it to).

    The event's effects and its `processed` mark are ONE transaction: a failure leaves
    nothing half-applied, so the provider's redelivery starts clean. Emails go out only
    after the commit, and a failed email never fails the event."""
    event_id = _event_row(db, event).id
    # Held until the commit below, so a concurrent delivery waits and then sees processed.
    row = (db.query(PaymentEvent).filter(PaymentEvent.id == event_id)
           .populate_existing().with_for_update().one())
    if row.processed:
        db.rollback()
        return "duplicate"

    after: list = []
    try:
        handler = _HANDLERS.get(event.type)
        outcome = (handler(db, event, after) or "processed") if handler else "ignored"
        row.processed = True
        row.error = None if outcome != "unmatched" else "unmatched: no local record"
        db.commit()
    except Exception as e:
        db.rollback()
        row = db.get(PaymentEvent, event_id)
        row.error = f"{type(e).__name__}: {e}"[:400]
        db.commit()
        logger.warning("billing event %s failed: %s", event.type, type(e).__name__)
        raise
    if outcome == "unmatched":
        logger.warning("billing event %s (%s) matched no local record", event.type, event.id)
    for notify in after:
        try:
            notify()
        except Exception:   # noqa: BLE001 — state is committed; email is best-effort
            db.rollback()
            logger.exception("billing email failed after %s", event.type)
    return outcome


def _org(db, org_id):
    return db.get(Organization, org_id)


def _on_checkout_completed(db: Session, event: ProviderEvent, after: list) -> str | None:
    data = event.data
    ref = _ref_from(data)
    payment = (db.query(Payment).filter(Payment.reference == ref)
               .populate_existing().with_for_update().first()) if ref else None
    if not payment:
        # Raise rather than silently no-op: this previously returned quietly, which
        # made the webhook report "processed" even though NOTHING happened — a real
        # customer could pay Stripe and never get a Subscription row, with no visible
        # failure anywhere. Raising makes routes_billing.py's webhook handler return
        # 500, so Stripe shows this as a failed delivery (and retries it for up to 3
        # days) instead of a false success, and PaymentEvent.error records why.
        logger.warning("checkout_completed: no matching pending payment for ref=%s", ref)
        raise ValueError(f"No pending payment found for reference={ref!r}.")
    if payment.status in (PAY_REFUNDED, PAY_DISPUTED):
        return None
    if (payment.status == PAY_SUCCEEDED
            and db.query(Invoice.id).filter(Invoice.payment_id == payment.id).first()):
        return None  # already applied
    payment.status = PAY_SUCCEEDED
    if isinstance(data.get("amount_total"), int):
        payment.amount_cents = data["amount_total"]     # what was charged, after tax or discounts
    payment.provider_invoice_id = _id_of(data.get("invoice")) or payment.provider_invoice_id
    payment.provider_payment_intent_id = (_id_of(data.get("payment_intent"))
                                          or payment.provider_payment_intent_id)
    payment.updated_at = datetime.utcnow()
    org = _org(db, payment.organization_id)

    sub = None
    if payment.kind == KIND_SUBSCRIPTION:
        sub = _subscription_from_checkout(db, payment, data)
    # else: one-time report unlock — does NOT change the org's plan
    inv = _create_invoice(db, org_id=payment.organization_id, payment=payment, subscription=sub,
                          period_start=getattr(sub, "current_period_start", None),
                          period_end=getattr(sub, "current_period_end", None))
    if sub is not None and sub.status == SUB_ACTIVE:
        after.append(lambda: emails.send_subscription_activated(db, org, sub))
    after.append(lambda: emails.send_receipt(db, org, payment))
    after.append(lambda: emails.send_invoice(db, org, inv))
    return None


def _subscription_from_checkout(db: Session, payment: Payment, data: dict) -> Subscription:
    provider = _provider_for(payment.provider)
    ref = _id_of(data.get("subscription"))
    if ref is None:
        if provider.configured:
            # Without the id this subscription could never be cancelled at the provider.
            raise ValueError("Checkout completed without a provider subscription id.")
        ref = f"{_LOCAL_PREFIX}{payment.id}"

    live = live_subscriptions(db, payment.organization_id, lock=True)
    sub = (db.query(Subscription).filter(Subscription.provider_subscription_id == ref)
           .populate_existing().with_for_update().first())
    if sub is None and _is_local(ref):
        sub = next((s for s in live if _is_local(s.provider_subscription_id)), None)
    if sub is None:
        sub = Subscription(organization_id=payment.organization_id, plan_code=PLAN_PRO,
                           provider=payment.provider, provider_subscription_id=ref)
        db.add(sub)
        if live:
            # Tracked as its own row, so cancelling stops both instead of losing one.
            logger.error("org %s now has %d live subscriptions", payment.organization_id, len(live) + 1)
    now = datetime.utcnow()
    _apply_state(sub, ProviderSubscription(
        id=ref, status=SUB_ACTIVE, cancel_at_period_end=False, current_period_start=now,
        current_period_end=now + timedelta(days=_PERIOD_DAYS),
        customer_id=_id_of(data.get("customer"))), authoritative=True)
    _sync(sub, None)      # real status and dates when the provider is configured
    db.flush()
    return sub


def _sub_by_ref(db: Session, ref: str | None) -> Subscription | None:
    if not ref:
        return None
    return (db.query(Subscription).filter(Subscription.provider_subscription_id == ref)
            .populate_existing().with_for_update().first())


def _event_sub(db: Session, data: dict) -> Subscription | None:
    """The subscription a customer.subscription.* event is about. The metadata fallback is
    only for events that name no subscription: one naming an id we don't know must never be
    applied to a different subscription of the same org."""
    ref = _id_of(data.get("id")) or _id_of(data.get("subscription"))
    if ref:
        return _sub_by_ref(db, ref)
    org_id = (data.get("metadata") or {}).get("org_id")
    return current_active_pro(db, org_id) if org_id else None


def _recorded(db: Session, invoice_id: str | None, *statuses: str) -> Payment | None:
    if not invoice_id:
        return None
    return (db.query(Payment)
            .filter(Payment.provider_invoice_id == invoice_id, Payment.status.in_(statuses)).first())


def _on_invoice_paid(db: Session, event: ProviderEvent, after: list) -> str | None:
    """A paid subscription invoice: a renewal, or the first one (already recorded by the
    checkout). Stripe sends two event types per paid invoice, so each invoice is recorded
    once by its id; the row lock on the subscription serializes the two."""
    invoice = _provider_for(event.provider).parse_invoice(event.data)
    sub = _sub_by_ref(db, invoice.get("subscription_id"))
    if not sub:
        return "unmatched"
    now = datetime.utcnow()
    _sync(sub, ProviderSubscription(
        id=sub.provider_subscription_id, status=SUB_ACTIVE,
        current_period_start=invoice.get("period_start") or now,
        current_period_end=invoice.get("period_end") or now + timedelta(days=_PERIOD_DAYS)))

    invoice_id, intent = invoice.get("id"), invoice.get("payment_intent")
    known = _recorded(db, invoice_id, PAY_SUCCEEDED, PAY_REFUNDED, PAY_DISPUTED)
    if known is None and invoice.get("billing_reason") == "subscription_create":
        known = (db.query(Payment)
                 .filter(Payment.organization_id == sub.organization_id,
                         Payment.kind == KIND_SUBSCRIPTION, Payment.reference.isnot(None),
                         Payment.status == PAY_SUCCEEDED, Payment.provider_invoice_id.is_(None))
                 .order_by(Payment.created_at.desc()).first())
    if known is not None:
        known.provider_invoice_id = known.provider_invoice_id or invoice_id
        known.provider_payment_intent_id = known.provider_payment_intent_id or intent
        return None

    amount = invoice.get("amount_cents")
    payment = Payment(organization_id=sub.organization_id, provider=sub.provider,
                      provider_payment_id=invoice_id, provider_invoice_id=invoice_id,
                      provider_payment_intent_id=intent,
                      kind=KIND_SUBSCRIPTION, plan_code=PLAN_PRO,
                      amount_cents=plan_price_cents(PLAN_PRO) if amount is None else amount,
                      currency=invoice.get("currency") or settings.billing_currency,
                      status=PAY_SUCCEEDED, description="Pro subscription renewal")
    db.add(payment)
    db.flush()
    org = _org(db, sub.organization_id)
    inv = _create_invoice(db, org_id=sub.organization_id, payment=payment, subscription=sub,
                          period_start=invoice.get("period_start") or sub.current_period_start,
                          period_end=invoice.get("period_end") or sub.current_period_end)
    after.append(lambda: emails.send_receipt(db, org, payment))
    after.append(lambda: emails.send_invoice(db, org, inv))
    return None


def _on_subscription_updated(db: Session, event: ProviderEvent, after: list) -> str | None:
    sub = _event_sub(db, event.data)
    if not sub:
        # Usually `created` arriving before the checkout event, which reads the current state.
        return "unmatched"
    before = sub.status
    _sync(sub, _provider_for(event.provider).parse_subscription(
        {"id": sub.provider_subscription_id or "", **event.data}))
    if sub.status == SUB_CANCELED and before != SUB_CANCELED:
        after.append(lambda: emails.send_subscription_cancelled(db, _org(db, sub.organization_id), sub))
    return None


def _on_subscription_cancelled(db: Session, event: ProviderEvent, after: list) -> str | None:
    """The provider ended the subscription (immediately, or at period end)."""
    sub = _event_sub(db, event.data)
    if not sub:
        return "unmatched"
    if sub.status == SUB_CANCELED:
        return None     # we ended it ourselves and have already said so
    state = _provider_for(event.provider).parse_subscription(event.data)
    _apply_state(sub, ProviderSubscription(
        id=sub.provider_subscription_id or "", status=SUB_CANCELED,
        canceled_at=state.canceled_at if state else None), authoritative=True)
    after.append(lambda: emails.send_subscription_cancelled(db, _org(db, sub.organization_id), sub))
    return None


def _on_payment_failed(db: Session, event: ProviderEvent, after: list) -> str | None:
    invoice = _provider_for(event.provider).parse_invoice(event.data)
    sub = _sub_by_ref(db, invoice.get("subscription_id"))
    if not sub:
        return "unmatched"
    invoice_id = invoice.get("id")
    paid = _recorded(db, invoice_id, PAY_SUCCEEDED, PAY_REFUNDED, PAY_DISPUTED)
    before = sub.status
    # A late "failed" for an invoice that has since been paid must not suspend the customer.
    _sync(sub, None if paid else ProviderSubscription(
        id=sub.provider_subscription_id, status=SUB_PAST_DUE))
    if sub.status == SUB_PAST_DUE and not paid:
        sub.payment_url = invoice.get("payment_url") or sub.payment_url
    if sub.status == SUB_CANCELED:      # the provider gave up: its own event may come later
        if before != SUB_CANCELED:
            after.append(lambda: emails.send_subscription_cancelled(db, _org(db, sub.organization_id), sub))
        return None
    if sub.status == SUB_ACTIVE:
        return None     # already settled at the provider: nothing for the customer to do
    if paid or _recorded(db, invoice_id, PAY_FAILED):
        return None     # one record and one email per invoice, not per retry
    due = invoice.get("amount_due_cents")
    db.add(Payment(organization_id=sub.organization_id, provider=sub.provider,
                   provider_invoice_id=invoice_id, kind=KIND_SUBSCRIPTION, plan_code=PLAN_PRO,
                   amount_cents=plan_price_cents(PLAN_PRO) if due is None else due,
                   currency=invoice.get("currency") or settings.billing_currency,
                   status=PAY_FAILED, description="Failed Pro renewal"))
    after.append(lambda: emails.send_payment_failed(db, _org(db, sub.organization_id), sub))
    return None


def _subscription_id_of(db: Session, payment: Payment) -> str | None:
    """Our id of the subscription this payment was for."""
    row = (db.query(Invoice.subscription_id)
           .filter(Invoice.payment_id == payment.id, Invoice.subscription_id.isnot(None)).first())
    return row[0] if row else None


def _end_paid_by(db: Session, payment: Payment) -> None:
    """End the subscription this payment was for. Another one the org is paying for is left
    alone, unless we can't tell which it was: then none may go on billing."""
    sub_id = _subscription_id_of(db, payment)
    for sub in live_subscriptions(db, payment.organization_id, lock=True):
        if sub_id is None or sub.id == sub_id:
            _end_now(sub)


def _on_refund(db: Session, event: ProviderEvent, after: list) -> str | None:
    payment = _payment_from(db, event.data)
    if not payment:
        return "unmatched"
    if event.data.get("refunded") is False:
        logger.info("partial refund on payment %s: access unchanged", payment.id)
        return None
    payment.status = PAY_REFUNDED
    if payment.kind != KIND_SUBSCRIPTION:
        return None
    # Refunding the current period ends the subscription; refunding an older one doesn't.
    newer = (db.query(Payment.id)
             .filter(Payment.organization_id == payment.organization_id,
                     Payment.kind == KIND_SUBSCRIPTION, Payment.status == PAY_SUCCEEDED,
                     Payment.id != payment.id, Payment.created_at > payment.created_at))
    sub_id = _subscription_id_of(db, payment)
    if sub_id:
        newer = (newer.join(Invoice, Invoice.payment_id == Payment.id)
                 .filter(Invoice.subscription_id == sub_id))
    if not newer.first():
        _end_paid_by(db, payment)
    return None


def _on_chargeback(db: Session, event: ProviderEvent, after: list) -> str | None:
    payment = _payment_from(db, event.data)
    provider, charge_id = _provider_for(event.provider), _id_of(event.data.get("charge"))
    if not payment and charge_id and provider.configured:
        # A dispute names only the charge. The charge also names the customer.
        payment = _payment_from(db, provider.fetch_charge(charge_id))
    if not payment:
        return "unmatched"
    payment.status = PAY_DISPUTED
    if payment.kind == KIND_SUBSCRIPTION:
        _end_paid_by(db, payment)
    return None


def _payment_from(db, data):
    """The payment a refund/dispute reverses."""
    ref = _ref_from(data)
    if ref:
        p = db.query(Payment).filter(Payment.reference == ref).first()
        if p:
            return p
    settled = (PAY_SUCCEEDED, PAY_REFUNDED, PAY_DISPUTED)
    for column, value in ((Payment.provider_payment_intent_id, data.get("payment_intent")),
                          (Payment.provider_invoice_id, data.get("invoice")),
                          (Payment.provider_payment_id, data.get("payment_intent")),
                          (Payment.provider_payment_id, data.get("charge")),
                          (Payment.provider_payment_id, data.get("id"))):
        value = _id_of(value)
        if value:
            p = db.query(Payment).filter(column == value, Payment.status.in_(settled)).first()
            if p:
                return p
    # Newer Stripe invoices don't name their payment intent. The customer, the exact amount
    # and the charge date still identify a renewal.
    customer, amount, created = _id_of(data.get("customer")), data.get("amount"), data.get("created")
    if customer and isinstance(amount, int) and isinstance(created, int):
        at = datetime(1970, 1, 1) + timedelta(seconds=created)
        rows = (db.query(Payment)
                .join(Invoice, Invoice.payment_id == Payment.id)
                .join(Subscription, Subscription.id == Invoice.subscription_id)
                .filter(Subscription.provider_customer_id == customer,
                        Payment.kind == KIND_SUBSCRIPTION, Payment.status.in_(settled),
                        Payment.amount_cents == amount,
                        Payment.created_at.between(at - timedelta(days=4), at + timedelta(days=4))).all())
        if rows:
            return min(rows, key=lambda p: abs(p.created_at - at))
    return None


_HANDLERS = {
    "checkout_completed": _on_checkout_completed,
    "invoice_paid": _on_invoice_paid,
    "subscription_created": _on_subscription_updated,
    "subscription_updated": _on_subscription_updated,
    "subscription_cancelled": _on_subscription_cancelled,
    "payment_failed": _on_payment_failed,
    "refund": _on_refund,
    "chargeback": _on_chargeback,
}


# ------------------------------- subscription management -------------------------------
def cancel_subscription(db: Session, org: Organization, *, at_period_end: bool = True) -> Subscription:
    """Cancel the org's Pro subscription. By default access continues to the end of the
    paid period; at_period_end=False ends it now. Raises ValueError when there is nothing
    to cancel and ProviderError when the provider did not confirm — in which case the
    subscription is still being billed and nothing is recorded as cancelled."""
    subs = live_subscriptions(db, org.id, lock=True)
    if not subs:
        db.rollback()
        raise ValueError("No active subscription to cancel.")
    already_pending = all(s.cancel_at_period_end for s in subs)
    try:
        for sub in subs:
            if not at_period_end:
                _end_now(sub)
            elif _is_local(sub.provider_subscription_id):
                sub.cancel_at_period_end = True
                sub.updated_at = datetime.utcnow()
            else:
                # Sent even when already flagged locally: older versions set only the flag.
                state = _provider_for(sub.provider).cancel_subscription(
                    sub.provider_subscription_id, at_period_end=True)
                _apply_state(sub, state, authoritative=True)
            db.commit()     # per subscription: keep what the provider has confirmed
    except ProviderError as e:
        db.rollback()
        logger.error("cancel failed for org %s: %s", org.id, e)
        raise
    if not (at_period_end and already_pending):
        emails.send_subscription_cancelled(db, org, subs[0])
    return subs[0]


def resume_subscription(db: Session, org: Organization) -> Subscription:
    sub = next((s for s in live_subscriptions(db, org.id, lock=True) if s.cancel_at_period_end), None)
    if not sub:
        db.rollback()
        raise ValueError("No cancellation to resume.")
    if _is_local(sub.provider_subscription_id):
        sub.cancel_at_period_end = False
        sub.updated_at = datetime.utcnow()
    else:
        try:
            state = _provider_for(sub.provider).resume_subscription(sub.provider_subscription_id)
        except ProviderError as e:
            db.rollback()
            logger.error("resume failed for org %s: %s", org.id, e)
            raise
        sub.cancel_at_period_end = False        # withdrawn, even if it was never sent
        _apply_state(sub, state, authoritative=True)
    db.commit()
    return sub


def end_subscriptions(db: Session, org_id: str) -> int:
    """End every live subscription now, e.g. before the org is deleted. Raises
    ProviderError if the provider did not confirm one."""
    subs = live_subscriptions(db, org_id, lock=True)
    for sub in subs:
        _end_now(sub)
        db.commit()
    return len(subs)


def sync_overdue_subscriptions(db: Session, *, now: datetime | None = None, limit: int = 20,
                               keep_going=None) -> int:
    """Safety net for lost webhooks: re-reads from the provider every subscription whose
    period ended over a day ago with no renewal or cancellation recorded, and every one
    whose grace period is about to end, so nobody who has paid is downgraded. Tells the
    customer once when the grace period is over. Returns the number updated. One failure
    never blocks the rest."""
    now = now or datetime.utcnow()
    grace = timedelta(days=settings.billing_grace_period_days)
    rows = (db.query(Subscription.id)
            .filter(Subscription.status.in_(_LIVE), Subscription.provider_subscription_id.isnot(None),
                    ~Subscription.provider_subscription_id.like(f"{_LOCAL_PREFIX}%"),
                    or_(Subscription.current_period_end < now - _OVERDUE_GRACE,
                        and_(Subscription.status == SUB_PAST_DUE,
                             Subscription.grace_ended_notice_at.is_(None),
                             Subscription.past_due_since < now - grace + _GRACE_CHECK_AHEAD)))
            .order_by(Subscription.updated_at.asc()).limit(limit).all())
    synced = 0
    for (sub_id,) in rows:
        if keep_going and not keep_going():
            break
        sub = (db.query(Subscription).filter(Subscription.id == sub_id)
               .populate_existing().with_for_update().first())
        if sub is None or not _provider_for(sub.provider).configured:
            db.rollback()
            continue
        before, notify = sub.status, None
        try:
            _sync(sub, None)
            synced += 1
            if sub.status == SUB_CANCELED and before != SUB_CANCELED:
                notify = emails.send_subscription_cancelled
            elif (sub.status == SUB_PAST_DUE and sub.past_due_since and not sub.grace_ended_notice_at
                    and sub.past_due_since + grace <= now):
                sub.grace_ended_notice_at = now
                notify = emails.send_grace_ended
        except ProviderError as e:
            logger.warning("subscription %s could not be synced: %s", sub_id, e)
        sub.updated_at = now     # failures go to the back of the queue
        db.commit()
        if notify:
            try:
                notify(db, _org(db, sub.organization_id), sub)
            except Exception:   # noqa: BLE001 — the state is committed; email is best-effort
                db.rollback()
                logger.exception("billing email failed for subscription %s", sub_id)
    return synced


# ------------------------------- dev completion -------------------------------
def simulate_completion(db: Session, reference: str) -> str:
    """Dev/test only: complete a pending checkout as if the provider webhook fired.
    Never available in production or when a real Stripe key is configured."""
    event = ProviderEvent(id=f"dev_evt_{reference}", type="checkout_completed",
                          data={"reference": reference}, provider="dev")
    return process_event(db, event)
