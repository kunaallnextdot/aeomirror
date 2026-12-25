"""Payment-provider interface (Phase 9). A provider turns a checkout request into a
hosted checkout URL and verifies + parses incoming webhooks into a normalized
ProviderEvent. The billing service never talks to a provider SDK directly."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime


class WebhookError(Exception):
    """Raised when a webhook signature is missing/invalid or unparseable."""


class ProviderError(Exception):
    """A subscription-management call to the provider failed, so the provider's state is
    unchanged or unknown. Callers must NOT record the change locally. The message is for
    logs (status/type only) and never carries a key or a response body."""

    def __init__(self, message: str, *, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


@dataclass
class ProviderSubscription:
    """A subscription as the provider reports it, normalized. `status` is one of our
    SUB_* values, or None when the provider sent one we do not recognize."""
    id: str
    status: str | None = None
    cancel_at_period_end: bool | None = None
    current_period_start: datetime | None = None
    current_period_end: datetime | None = None
    canceled_at: datetime | None = None
    customer_id: str | None = None
    # Past due because a payment failed, so a grace period applies (not e.g. paused).
    payment_failed: bool = True


@dataclass
class CheckoutResult:
    checkout_url: str
    provider_ref: str | None = None
    dev_mode: bool = False


@dataclass
class ProviderEvent:
    """Normalized webhook event across providers."""
    id: str
    type: str                       # normalized: payment_succeeded | subscription_created | ...
    data: dict = field(default_factory=dict)
    provider: str = "stripe"
    raw_type: str | None = None     # the provider's original event type


class PaymentProvider(ABC):
    name: str = "base"

    @abstractmethod
    def create_checkout(self, *, reference: str, kind: str, plan_code: str,
                        amount_cents: int, currency: str, customer_email: str | None,
                        success_url: str, cancel_url: str,
                        metadata: dict) -> CheckoutResult:
        ...

    @abstractmethod
    def verify_and_parse_webhook(self, payload: bytes, signature: str | None) -> ProviderEvent:
        ...

    # ---- subscription management ----
    # `configured` is False in dev/test (no credentials): there is no remote state.
    @property
    def configured(self) -> bool:
        return False

    def cancel_subscription(self, provider_subscription_id: str, *,
                            at_period_end: bool) -> ProviderSubscription:
        """Stop future billing. at_period_end=False ends the subscription now. Safe to
        repeat. Raises ProviderError when the provider did not confirm it."""
        raise ProviderError(f"{self.name} does not support cancellation")

    def resume_subscription(self, provider_subscription_id: str) -> ProviderSubscription:
        """Undo a scheduled (not yet effective) cancellation."""
        raise ProviderError(f"{self.name} does not support resuming")

    def fetch_subscription(self, provider_subscription_id: str) -> ProviderSubscription:
        """The provider's current view: the source of truth for status and dates."""
        raise ProviderError(f"{self.name} does not support fetching subscriptions")

    def parse_subscription(self, data: dict) -> ProviderSubscription | None:
        """Normalize a subscription object carried by a webhook, or None if it isn't one."""
        return None

    def fetch_charge(self, charge_id: str) -> dict:
        """The provider's record of one charge, in the shape its refund events carry."""
        raise ProviderError(f"{self.name} does not support reading charges")

    def parse_invoice(self, data: dict) -> dict:
        """Normalize a webhook invoice: {id, subscription_id, billing_reason, amount_cents,
        currency, period_start, period_end, payment_intent}."""
        return {}
