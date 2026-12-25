"""Stripe provider (Phase 9).

- create_checkout: when a Stripe key is configured, creates a real Checkout Session
  via the Stripe API; otherwise (dev/test) returns a URL to the local checkout-
  completion page so the flow is exercisable without Stripe.
- verify_and_parse_webhook: verifies the `Stripe-Signature` header using the webhook
  signing secret (the real Stripe scheme, implemented here so it is testable
  offline) and normalizes the event.

Signature scheme: header "t=<ts>,v1=<hexdigest>", digest = HMAC-SHA256(secret,
f"{ts}.{payload}").
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
from datetime import datetime, timezone

import httpx

from app.billing.providers.base import (
    CheckoutResult, PaymentProvider, ProviderError, ProviderEvent,
    ProviderSubscription, WebhookError,
)
from app.config import settings
from app.db.models import SUB_ACTIVE, SUB_CANCELED, SUB_INCOMPLETE, SUB_PAST_DUE

logger = logging.getLogger("aeomirror.billing.stripe")

STRIPE_API = "https://api.stripe.com/v1/checkout/sessions"
STRIPE_SUBSCRIPTIONS_API = "https://api.stripe.com/v1/subscriptions"
STRIPE_CHARGES_API = "https://api.stripe.com/v1/charges"
_SIG_TOLERANCE = 60 * 60 * 24   # 24h — generous; we don't reject on age in dev

# Stripe event type -> our normalized type.
EVENT_MAP = {
    "checkout.session.completed": "checkout_completed",
    "invoice.paid": "invoice_paid",
    "invoice.payment_succeeded": "invoice_paid",
    "customer.subscription.created": "subscription_created",
    "customer.subscription.updated": "subscription_updated",
    "customer.subscription.deleted": "subscription_cancelled",
    "invoice.payment_failed": "payment_failed",
    "charge.refunded": "refund",
    "charge.dispute.created": "chargeback",
}


# Stripe subscription status -> ours. Only SUB_ACTIVE grants Pro. `unpaid` and `paused`
# are still live at Stripe (and still cancellable) but unpaid, so they map to past_due.
STATUS_MAP = {
    "active": SUB_ACTIVE,
    "trialing": SUB_ACTIVE,
    "past_due": SUB_PAST_DUE,
    "unpaid": SUB_PAST_DUE,
    "paused": SUB_PAST_DUE,
    "incomplete": SUB_INCOMPLETE,
    "incomplete_expired": SUB_CANCELED,
    "canceled": SUB_CANCELED,
}


def _ts(value) -> datetime | None:
    """Unix seconds -> naive UTC (the convention of every DateTime column here)."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    return datetime.fromtimestamp(value, tz=timezone.utc).replace(tzinfo=None)


def _ref_id(value) -> str | None:
    """An id from a reference that is either the id itself or the expanded object."""
    if isinstance(value, dict):
        value = value.get("id")
    return value if isinstance(value, str) and value else None


def _first(container) -> dict:
    """First element of a Stripe list object ({"data": [...]}), or {}."""
    rows = container.get("data") if isinstance(container, dict) else None
    return rows[0] if isinstance(rows, list) and rows and isinstance(rows[0], dict) else {}


def make_stripe_signature(payload: bytes, secret: str, timestamp: int) -> str:
    signed = f"{timestamp}.".encode() + payload
    digest = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={digest}"


class StripeProvider(PaymentProvider):
    name = "stripe"

    def create_checkout(self, *, reference, kind, plan_code, amount_cents, currency,
                        customer_email, success_url, cancel_url, metadata) -> CheckoutResult:
        if not settings.stripe_configured:
            # Dev/test: the frontend completion page drives /billing/checkout/complete.
            url = f"{settings.app_base_url}/billing/complete?ref={reference}"
            return CheckoutResult(checkout_url=url, provider_ref=None, dev_mode=True)

        mode = "subscription" if kind == "subscription" else "payment"
        data = {
            "mode": mode,
            "success_url": success_url,
            "cancel_url": cancel_url,
            "client_reference_id": reference,
            "metadata[reference]": reference,
        }
        for k, v in (metadata or {}).items():
            data[f"metadata[{k}]"] = str(v)
            # Session metadata is not carried over to what the session creates, so set it
            # there too: later subscription and refund events must be traceable to us.
            child = "subscription_data" if mode == "subscription" else "payment_intent_data"
            data[f"{child}[metadata][{k}]"] = str(v)
        if customer_email:
            data["customer_email"] = customer_email
        if mode == "subscription" and settings.stripe_price_pro:
            data["line_items[0][price]"] = settings.stripe_price_pro
            data["line_items[0][quantity]"] = "1"
        else:
            data["line_items[0][price_data][currency]"] = currency
            data["line_items[0][price_data][product_data][name]"] = plan_code
            data["line_items[0][price_data][unit_amount]"] = str(amount_cents)
            if mode == "subscription":   # Stripe rejects a one-time price in this mode
                data["line_items[0][price_data][recurring][interval]"] = "month"
            data["line_items[0][quantity]"] = "1"
        try:
            resp = httpx.post(STRIPE_API, data=data,
                              headers={"Idempotency-Key": f"checkout-{reference}"},
                              auth=(settings.stripe_secret_key, ""), timeout=15.0)
            resp.raise_for_status()
            body = resp.json()
            return CheckoutResult(checkout_url=body["url"], provider_ref=body["id"], dev_mode=False)
        except Exception as e:  # surfaced by the endpoint as a 502
            logger.warning("Stripe checkout failed: %s", type(e).__name__)
            raise

    # ---- subscription management ----
    @property
    def configured(self) -> bool:
        return settings.stripe_configured

    def _call(self, method: str, object_id: str, data: dict | None = None, *,
              api: str = STRIPE_SUBSCRIPTIONS_API, what: str = "subscription") -> dict:
        if not settings.stripe_configured:
            raise ProviderError("Stripe is not configured")
        try:
            resp = httpx.request(method, f"{api}/{object_id}",
                                 data=data, auth=(settings.stripe_secret_key, ""), timeout=15.0)
        except httpx.HTTPError as e:
            raise ProviderError(f"Stripe {method} {what}: {type(e).__name__}") from e
        if resp.status_code >= 400:
            raise ProviderError(f"Stripe {method} {what}: http {resp.status_code}",
                                status_code=resp.status_code)
        try:
            body = resp.json()
        except ValueError as e:
            raise ProviderError(f"Stripe {method} {what}: invalid body") from e
        if not isinstance(body, dict):
            raise ProviderError(f"Stripe {method} {what}: invalid body")
        return body

    def _state(self, body: dict) -> ProviderSubscription:
        state = self.parse_subscription(body)
        if state is None:
            raise ProviderError("Stripe returned an unrecognized subscription")
        return state

    def fetch_subscription(self, provider_subscription_id):
        return self._state(self._call("GET", provider_subscription_id))

    def fetch_charge(self, charge_id):
        return self._call("GET", charge_id, api=STRIPE_CHARGES_API, what="charge")

    def cancel_subscription(self, provider_subscription_id, *, at_period_end):
        # No Idempotency-Key: both requests set an absolute state, and replaying a stored
        # response would turn cancel -> resume -> cancel into a silent no-op.
        try:
            if at_period_end:
                state = self._state(self._call("POST", provider_subscription_id,
                                               {"cancel_at_period_end": "true"}))
            else:
                state = self._state(self._call("DELETE", provider_subscription_id))
        except ProviderError as e:
            # Stripe refuses to change a subscription that has already ended. That is the
            # outcome we want, so ask instead of guessing; anything else stays an error.
            if e.status_code is None or not 400 <= e.status_code < 500:
                raise
            state = self.fetch_subscription(provider_subscription_id)
            if state.status != SUB_CANCELED:
                raise
        done = state.status == SUB_CANCELED or (at_period_end and state.cancel_at_period_end)
        if not done:
            raise ProviderError("Stripe did not confirm the cancellation")
        return state

    def resume_subscription(self, provider_subscription_id):
        state = self._state(self._call("POST", provider_subscription_id,
                                       {"cancel_at_period_end": "false"}))
        if state.status == SUB_CANCELED or state.cancel_at_period_end:
            raise ProviderError("Stripe did not confirm the resume")
        return state

    def parse_subscription(self, data):
        if not isinstance(data, dict) or not isinstance(data.get("id"), str):
            return None
        raw = data.get("status")
        if raw is not None and raw not in STATUS_MAP:
            logger.warning("unrecognized Stripe subscription status %r", raw)
        # API versions from 2025-03-31 report the period on the subscription's items.
        item = _first(data.get("items"))
        flag = data.get("cancel_at_period_end")
        pending = None if flag is None else (bool(flag) or bool(data.get("cancel_at")))
        return ProviderSubscription(
            id=data["id"], status=STATUS_MAP.get(raw), cancel_at_period_end=pending,
            current_period_start=_ts(data.get("current_period_start") or item.get("current_period_start")),
            current_period_end=_ts(data.get("current_period_end") or item.get("current_period_end")),
            canceled_at=_ts(data.get("canceled_at")), customer_id=_ref_id(data.get("customer")),
            payment_failed=raw != "paused",
        )

    def parse_invoice(self, data):
        # API versions from 2025-03-31 moved `subscription` under `parent`.
        parent = (data.get("parent") or {}).get("subscription_details") or {}
        period = _first(data.get("lines")).get("period") or {}
        amount = data.get("amount_paid")
        url = data.get("hosted_invoice_url")    # Stripe's own page: pay with any card
        return {
            "id": data.get("id"),
            "subscription_id": _ref_id(data.get("subscription")) or _ref_id(parent.get("subscription")),
            "billing_reason": data.get("billing_reason"),
            "amount_cents": amount if isinstance(amount, int) else None,
            "amount_due_cents": data.get("amount_due") if isinstance(data.get("amount_due"), int) else None,
            "currency": data.get("currency"),
            "period_start": _ts(period.get("start")), "period_end": _ts(period.get("end")),
            "payment_intent": _ref_id(data.get("payment_intent")),
            "payment_url": url if isinstance(url, str) and url.startswith("https://") else None,
        }

    def verify_and_parse_webhook(self, payload: bytes, signature: str | None) -> ProviderEvent:
        secret = settings.stripe_webhook_secret
        if not secret:
            raise WebhookError("Webhook secret is not configured.")
        if not signature:
            raise WebhookError("Missing signature header.")
        pairs = [p.strip().split("=", 1) for p in signature.split(",") if "=" in p]
        ts = next((v for k, v in pairs if k == "t"), None)
        # Stripe sends one v1 per active secret while a signing secret is being rolled.
        sigs = [v for k, v in pairs if k == "v1" and v]
        if not ts or not sigs:
            raise WebhookError("Malformed signature header.")
        expected = hmac.new(secret.encode(), f"{ts}.".encode() + payload,
                            hashlib.sha256).hexdigest()
        if not any(hmac.compare_digest(expected.encode(), sig.encode()) for sig in sigs):
            raise WebhookError("Signature verification failed.")

        try:
            event = json.loads(payload.decode("utf-8"))
        except Exception:
            raise WebhookError("Invalid JSON payload.")
        raw_type = event.get("type", "")
        obj = (event.get("data") or {}).get("object") or {}
        return ProviderEvent(
            id=event.get("id") or "", type=EVENT_MAP.get(raw_type, raw_type),
            data=obj, provider="stripe", raw_type=raw_type,
        )
