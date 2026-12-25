"""Subscription lifecycle against a fake Stripe: cancelling and resuming must reach the
provider before anything is recorded, webhooks must survive duplicates, retries and
out-of-order delivery, and renewals must be recorded once with the provider's dates."""
import calendar
import json
from datetime import datetime, timedelta

import httpx
import pytest

from app.billing import service
from app.billing.providers import stripe_provider
from app.billing.providers.base import ProviderEvent
from app.billing.providers.stripe_provider import StripeProvider, make_stripe_signature
from app.config import settings
from app.db.models import (
    Invoice, NotificationLog, Organization, Payment, PaymentEvent, Subscription,
)
from app.db.session import SessionLocal
from tests.authutil import auth_client

SECRET = "whsec_test"
DAY = 86_400


def _unix(dt):
    return calendar.timegm(dt.timetuple())


class FakeStripe:
    """The subscription endpoints, with Stripe's own rules: an ended subscription can't be
    changed. `fail` makes every call return that status (or raise, for an exception)."""

    def __init__(self):
        self.subs, self.charges, self.calls, self.fail = {}, {}, [], None

    def add(self, sid, *, status="active", start=None, days=31, new_api=False, **extra):
        start = start or _unix(datetime.utcnow())
        period = {"current_period_start": start, "current_period_end": start + days * DAY}
        sub = {"id": sid, "object": "subscription", "status": status, "customer": f"cus_{sid}",
               "cancel_at_period_end": False, **extra}
        sub.update({"items": {"data": [period]}} if new_api else period)
        self.subs[sid] = sub
        return sub

    def request(self, method, url, data=None, auth=None, timeout=None):
        sid = url.rsplit("/", 1)[1]
        self.calls.append((method, sid, data))
        if isinstance(self.fail, Exception):
            raise self.fail
        req = httpx.Request(method, url)
        if self.fail:
            return httpx.Response(self.fail, json={"error": {}}, request=req)
        if "/charges/" in url:
            return httpx.Response(200, json=self.charges[sid], request=req)
        sub = self.subs.get(sid)
        if sub is None or (method != "GET" and sub["status"] == "canceled"):
            return httpx.Response(404, json={"error": {}}, request=req)
        if method == "DELETE":
            sub.update(status="canceled", canceled_at=_unix(datetime.utcnow()))
        elif method == "POST":
            sub["cancel_at_period_end"] = data["cancel_at_period_end"] == "true"
        return httpx.Response(200, json=sub, request=req)

    def writes(self):
        return [c for c in self.calls if c[0] != "GET"]


@pytest.fixture
def stripe(monkeypatch):
    fake = FakeStripe()
    monkeypatch.setattr(settings, "stripe_secret_key", "sk_test_fake")
    monkeypatch.setattr(settings, "stripe_webhook_secret", SECRET)
    monkeypatch.setattr(stripe_provider.httpx, "request", fake.request)
    monkeypatch.setattr(stripe_provider.httpx, "post", lambda url, **k: httpx.Response(
        200, json={"id": "cs_1", "url": "https://checkout.example"}, request=httpx.Request("POST", url)))
    return fake


def _hook(client, evt_type, obj, evt_id):
    payload = json.dumps({"id": evt_id, "type": evt_type, "data": {"object": obj}}).encode()
    return client.post("/billing/webhooks/stripe", content=payload, headers={
        "Stripe-Signature": make_stripe_signature(payload, SECRET, 1700000000),
        "Content-Type": "application/json"})


def _subscribe(client, fake, sid, **kw):
    """A real-provider checkout: session created, then the completion webhook."""
    fake.add(sid, **kw)
    ref = client.post("/billing/checkout", json={"plan_code": "pro"}).json()["reference"]
    r = _hook(client, "checkout.session.completed", {
        "id": "cs_1", "client_reference_id": ref, "subscription": sid,
        "customer": f"cus_{sid}", "invoice": f"in_first_{sid}"}, f"evt_co_{sid}")
    assert r.status_code == 200, r.text
    fake.calls.clear()
    return ref


def _sub(sid):
    db = SessionLocal()
    try:
        return db.query(Subscription).filter(Subscription.provider_subscription_id == sid).one()
    finally:
        db.close()


def _rows(model, org_id, **filters):
    db = SessionLocal()
    try:
        return db.query(model).filter_by(organization_id=org_id, **filters).all()
    finally:
        db.close()


def _plan(client):
    return client.get("/billing/subscription").json()["plan"]


# ------------------------------- cancellation -------------------------------
def test_cancel_at_period_end_reaches_stripe_and_keeps_access(stripe):
    client, _ = auth_client()
    _subscribe(client, stripe, "sub_pe")
    r = client.patch("/billing/subscription/cancel")
    assert r.status_code == 200
    assert stripe.writes() == [("POST", "sub_pe", {"cancel_at_period_end": "true"})]
    assert stripe.subs["sub_pe"]["cancel_at_period_end"] is True
    assert r.json()["subscription"]["cancel_at_period_end"] is True
    assert _plan(client) == "pro"           # paid through the end of the period

    r = client.patch("/billing/subscription/resume")
    assert r.json()["subscription"]["cancel_at_period_end"] is False
    assert stripe.subs["sub_pe"]["cancel_at_period_end"] is False


def test_period_end_cancellation_finishes_when_stripe_ends_it(stripe):
    client, body = auth_client()
    _subscribe(client, stripe, "sub_fin")
    client.patch("/billing/subscription/cancel")
    stripe.subs["sub_fin"]["status"] = "canceled"
    assert _hook(client, "customer.subscription.deleted", stripe.subs["sub_fin"], "evt_fin").status_code == 200
    assert _plan(client) == "free"
    subjects = [n.subject for n in _rows(NotificationLog, body["organization"]["id"], kind="subscription_cancelled")]
    assert len(subjects) == 2 and any("has ended" in s for s in subjects)


def test_immediate_cancel_ends_access_now(stripe):
    client, body = auth_client()
    _subscribe(client, stripe, "sub_now")
    r = client.patch("/billing/subscription/cancel", json={"at_period_end": False})
    assert r.status_code == 200 and r.json()["subscription"]["status"] == "canceled"
    assert stripe.writes() == [("DELETE", "sub_now", None)]
    assert _plan(client) == "free"
    # Stripe's own confirmation afterwards changes nothing and sends no second email.
    _hook(client, "customer.subscription.deleted", stripe.subs["sub_now"], "evt_now")
    assert len(_rows(NotificationLog, body["organization"]["id"], kind="subscription_cancelled")) == 1


@pytest.mark.parametrize("failure", [500, 401, httpx.ConnectTimeout("t")])
@pytest.mark.parametrize("at_period_end", [True, False])
def test_provider_failure_never_reports_a_cancellation(stripe, failure, at_period_end):
    client, body = auth_client()
    sid = f"sub_f_{body['organization']['id']}"
    _subscribe(client, stripe, sid)
    stripe.fail = failure
    r = client.patch("/billing/subscription/cancel", json={"at_period_end": at_period_end})
    assert r.status_code == 502
    sub = _sub(sid)
    assert sub.status == "active" and sub.cancel_at_period_end is False
    assert not _rows(NotificationLog, body["organization"]["id"], kind="subscription_cancelled")


def test_failed_resume_stays_cancelled(stripe):
    client, _ = auth_client()
    _subscribe(client, stripe, "sub_rf")
    client.patch("/billing/subscription/cancel")
    stripe.fail = 500
    assert client.patch("/billing/subscription/resume").status_code == 502
    assert _sub("sub_rf").cancel_at_period_end is True


def test_cancel_heals_a_flag_that_was_only_ever_local(stripe):
    """Older versions recorded the cancellation without telling Stripe."""
    client, _ = auth_client()
    _subscribe(client, stripe, "sub_old")
    db = SessionLocal()
    db.query(Subscription).filter_by(provider_subscription_id="sub_old").update({"cancel_at_period_end": True})
    db.commit(); db.close()
    assert client.patch("/billing/subscription/cancel").status_code == 200
    assert stripe.subs["sub_old"]["cancel_at_period_end"] is True


def test_cancelling_something_stripe_already_ended_succeeds(stripe):
    client, _ = auth_client()
    _subscribe(client, stripe, "sub_orgdel")
    stripe.subs["sub_orgdel"]["status"] = "canceled"
    r = client.patch("/billing/subscription/cancel")
    assert r.status_code == 200 and _plan(client) == "free"


def test_past_due_customer_can_cancel_but_not_buy_twice(stripe):
    client, _ = auth_client()
    _subscribe(client, stripe, "sub_pd")
    stripe.subs["sub_pd"]["status"] = "past_due"
    _hook(client, "customer.subscription.updated", stripe.subs["sub_pd"], "evt_pd")
    assert _sub("sub_pd").status == "past_due"
    assert client.post("/billing/checkout", json={"plan_code": "pro"}).status_code == 400
    assert client.patch("/billing/subscription/cancel", json={"at_period_end": False}).status_code == 200
    assert stripe.subs["sub_pd"]["status"] == "canceled"


def test_two_live_subscriptions_are_both_cancelled(stripe):
    client, _ = auth_client()
    refs = [client.post("/billing/checkout", json={"plan_code": "pro"}).json()["reference"] for _ in range(2)]
    for i, ref in enumerate(refs):
        stripe.add(f"sub_two_{i}")
        assert _hook(client, "checkout.session.completed", {
            "client_reference_id": ref, "subscription": f"sub_two_{i}"}, f"evt_two_{i}").status_code == 200
    client.patch("/billing/subscription/cancel", json={"at_period_end": False})
    assert [stripe.subs[f"sub_two_{i}"]["status"] for i in range(2)] == ["canceled", "canceled"]


def test_org_deletion_stops_billing_first(stripe):
    client, body = auth_client()
    _subscribe(client, stripe, "sub_org")
    org_id = body["organization"]["id"]
    db = SessionLocal()
    try:
        stripe.fail = 500
        with pytest.raises(service.ProviderError):
            service.end_subscriptions(db, org_id)
        db.rollback()
        stripe.fail = None
        assert service.end_subscriptions(db, org_id) == 1
    finally:
        db.close()
    assert stripe.subs["sub_org"]["status"] == "canceled"


def test_deleting_the_last_member_stops_billing_first(stripe):
    from app.db.models import User
    from tests.test_admin import admin_client
    admin, _ = admin_client()
    client, body = auth_client()
    _subscribe(client, stripe, "sub_user")
    db = SessionLocal()
    try:
        stripe.fail = 500
        assert admin.delete(f"/admin/users/{body['user']['id']}").status_code == 502
        assert db.get(User, body["user"]["id"]) is not None
        stripe.fail = None
        assert admin.delete(f"/admin/users/{body['user']['id']}").status_code == 200
    finally:
        db.close()
    assert stripe.subs["sub_user"]["status"] == "canceled"


# ------------------------------- renewal -------------------------------
def _invoice(iid, sid, *, reason="subscription_cycle", new_api=False, **extra):
    link = ({"parent": {"type": "subscription_details", "subscription_details": {"subscription": sid}}}
            if new_api else {"subscription": sid})
    return {"id": iid, "object": "invoice", "billing_reason": reason, "amount_paid": 4900,
            "amount_due": 4900, "currency": "usd", **link, **extra}


@pytest.mark.parametrize("new_api", [False, True])
def test_renewal_is_recorded_once_with_stripes_dates(stripe, new_api):
    client, body = auth_client()
    org_id, sid = body["organization"]["id"], f"sub_rn_{new_api}"
    _subscribe(client, stripe, sid, new_api=new_api)
    start = _unix(datetime.utcnow()) + 31 * DAY
    stripe.add(sid, start=start, days=28, new_api=new_api)      # next period
    inv = _invoice(f"in_rn_{new_api}", sid, new_api=new_api)
    # Stripe sends both types for one payment.
    assert _hook(client, "invoice.paid", inv, f"evt_a_{new_api}").json()["outcome"] == "processed"
    assert _hook(client, "invoice.payment_succeeded", inv, f"evt_b_{new_api}").status_code == 200
    renewals = _rows(Payment, org_id, provider_invoice_id=inv["id"])
    assert [(p.status, p.amount_cents) for p in renewals] == [("succeeded", 4900)]
    assert len(_rows(Invoice, org_id)) == 2         # checkout + one renewal
    assert _unix(_sub(sid).current_period_end) == start + 28 * DAY


def test_first_invoice_does_not_double_count_the_checkout(stripe):
    client, body = auth_client()
    _subscribe(client, stripe, "sub_first")
    _hook(client, "invoice.paid", _invoice("in_first_sub_first", "sub_first", reason="subscription_create"), "evt_f1")
    assert len(_rows(Payment, body["organization"]["id"], status="succeeded")) == 1


def _age(sid, **delta):
    """Pretend the payment failed that long ago."""
    db = SessionLocal()
    db.query(Subscription).filter_by(provider_subscription_id=sid).update(
        {"past_due_since": datetime.utcnow() - timedelta(**delta)})
    db.commit(); db.close()


def _sync_now():
    db = SessionLocal()
    try:
        return service.sync_overdue_subscriptions(db, limit=1000)
    finally:
        db.close()


def _fail_payment(client, stripe, sid, n=1):
    stripe.subs[sid]["status"] = "past_due"
    inv = _invoice(f"in_{sid}", sid, hosted_invoice_url="https://invoice.stripe.com/i/x")
    assert _hook(client, "invoice.payment_failed", inv, f"evt_{sid}_{n}").status_code == 200
    return inv


def test_grace_period_keeps_pro_then_downgrades_then_restores(stripe):
    client, body = auth_client()
    org_id = body["organization"]["id"]
    _subscribe(client, stripe, "sub_gr")
    inv = _fail_payment(client, stripe, "sub_gr")
    sub = client.get("/billing/subscription").json()["subscription"]
    assert _plan(client) == "pro" and sub["status"] == "past_due"
    assert sub["payment_url"] == "https://invoice.stripe.com/i/x"
    ends = datetime.fromisoformat(sub["grace_ends_at"])
    assert timedelta(days=6, hours=23) < ends - datetime.utcnow() <= timedelta(days=7)

    _age("sub_gr", days=6, hours=20)
    since = _sub("sub_gr").past_due_since
    _fail_payment(client, stripe, "sub_gr", n=2)        # a retry doesn't restart the clock
    _hook(client, "customer.subscription.updated", stripe.subs["sub_gr"], "evt_gr_upd")
    assert _sub("sub_gr").past_due_since == since and _plan(client) == "pro"

    _age("sub_gr", days=7, minutes=1)
    assert _plan(client) == "free"
    for _ in range(2):
        _sync_now()
    assert len(_rows(NotificationLog, org_id, kind="grace_period_ended")) == 1

    stripe.subs["sub_gr"]["status"] = "active"
    for n in range(2):
        _hook(client, "invoice.paid", inv, f"evt_gr_paid_{n}")
    assert _plan(client) == "pro"
    s = _sub("sub_gr")
    assert (s.past_due_since, s.payment_url, s.grace_ended_notice_at) == (None, None, None)
    assert len(_rows(Payment, org_id, provider_invoice_id="in_sub_gr", status="succeeded")) == 1
    _fail_payment(client, stripe, "sub_gr", n=9)        # a later failure gets its own 7 days
    assert _sub("sub_gr").past_due_since > datetime.utcnow() - timedelta(minutes=1)


def test_a_lost_recovery_webhook_is_caught_before_the_downgrade(stripe):
    client, body = auth_client()
    _subscribe(client, stripe, "sub_gl")
    _fail_payment(client, stripe, "sub_gl")
    stripe.subs["sub_gl"]["status"] = "active"      # paid, but we never heard
    _age("sub_gl", days=6, hours=23)
    _sync_now()
    assert _sub("sub_gl").status == "active" and _plan(client) == "pro"
    assert _rows(NotificationLog, body["organization"]["id"], kind="grace_period_ended") == []


@pytest.mark.parametrize("status, plan", [("unpaid", "pro"), ("paused", "free"), ("canceled", "free")])
def test_grace_applies_only_while_stripe_keeps_a_failed_subscription_open(stripe, status, plan):
    client, _ = auth_client()
    sid = f"sub_g_{status}"
    _subscribe(client, stripe, sid)
    stripe.subs[sid]["status"] = status
    _hook(client, "customer.subscription.updated", stripe.subs[sid], f"evt_{sid}")
    assert _plan(client) == plan


def test_stripe_giving_up_sends_one_ended_email(stripe):
    client, body = auth_client()
    _subscribe(client, stripe, "sub_gu")
    stripe.subs["sub_gu"]["status"] = "canceled"
    _hook(client, "invoice.payment_failed", _invoice("in_gu", "sub_gu"), "evt_gu_1")
    _hook(client, "customer.subscription.deleted", stripe.subs["sub_gu"], "evt_gu_2")
    org_id = body["organization"]["id"]
    assert len(_rows(NotificationLog, org_id, kind="subscription_cancelled")) == 1
    assert _rows(NotificationLog, org_id, kind="payment_failed") == []


def test_past_due_from_before_the_grace_period_existed_stays_downgraded(stripe):
    client, _ = auth_client()
    _subscribe(client, stripe, "sub_old")
    db = SessionLocal()
    db.query(Subscription).filter_by(provider_subscription_id="sub_old").update({"status": "past_due"})
    db.commit(); db.close()
    _fail_payment(client, stripe, "sub_old")
    assert _plan(client) == "free"


def test_failed_renewal_then_recovery(stripe):
    client, body = auth_client()
    org_id = body["organization"]["id"]
    _subscribe(client, stripe, "sub_rec")
    inv = _invoice("in_rec", "sub_rec")
    stripe.subs["sub_rec"]["status"] = "past_due"
    for n in range(3):      # Stripe's own payment retries
        assert _hook(client, "invoice.payment_failed", inv, f"evt_pf_{n}").status_code == 200
    assert _plan(client) == "pro"           # in the grace period
    assert len(_rows(Payment, org_id, status="failed")) == 1
    assert len(_rows(NotificationLog, org_id, kind="payment_failed")) == 1
    stripe.subs["sub_rec"]["status"] = "active"
    _hook(client, "invoice.paid", inv, "evt_ok")
    assert _plan(client) == "pro"


# ------------------------------- webhook failures -------------------------------
def test_failed_event_succeeds_when_redelivered(stripe):
    client, body = auth_client()
    _subscribe(client, stripe, "sub_retry")
    inv = _invoice("in_retry", "sub_retry")
    stripe.fail = 503
    assert _hook(client, "invoice.paid", inv, "evt_retry").status_code == 500
    assert not _rows(Payment, body["organization"]["id"], provider_invoice_id="in_retry")
    stripe.fail = None
    assert _hook(client, "invoice.paid", inv, "evt_retry").json()["outcome"] == "processed"
    assert _hook(client, "invoice.paid", inv, "evt_retry").json()["outcome"] == "duplicate"
    assert len(_rows(Payment, body["organization"]["id"], provider_invoice_id="in_retry")) == 1
    db = SessionLocal()
    row = db.query(PaymentEvent).filter_by(provider_event_id="evt_retry").one()
    assert row.processed and row.error is None
    db.close()


def test_checkout_is_all_or_nothing(stripe, monkeypatch):
    client, body = auth_client()
    stripe.add("sub_atomic")
    ref = client.post("/billing/checkout", json={"plan_code": "pro"}).json()["reference"]
    obj = {"client_reference_id": ref, "subscription": "sub_atomic"}
    real = service._create_invoice
    monkeypatch.setattr(service, "_create_invoice", lambda *a, **k: 1 / 0)
    assert _hook(client, "checkout.session.completed", obj, "evt_atomic").status_code == 500
    assert not _rows(Payment, body["organization"]["id"], status="succeeded")
    assert _plan(client) == "free"
    monkeypatch.setattr(service, "_create_invoice", real)
    assert _hook(client, "checkout.session.completed", obj, "evt_atomic").status_code == 200
    assert _plan(client) == "pro"


def test_email_failure_does_not_fail_the_event(stripe, monkeypatch):
    client, _ = auth_client()
    monkeypatch.setattr(service.emails, "send_receipt", lambda *a, **k: 1 / 0)
    _subscribe(client, stripe, "sub_mail")
    assert _plan(client) == "pro"


def test_late_event_cannot_revive_an_ended_subscription(stripe):
    client, _ = auth_client()
    _subscribe(client, stripe, "sub_late")
    stale = dict(stripe.subs["sub_late"])       # still says active
    client.patch("/billing/subscription/cancel", json={"at_period_end": False})
    assert _hook(client, "customer.subscription.updated", stale, "evt_late").status_code == 200
    assert _plan(client) == "free"


def test_late_event_is_ignored_without_provider_credentials(stripe, monkeypatch):
    client, _ = auth_client()
    _subscribe(client, stripe, "sub_nokey")
    stale = dict(stripe.subs["sub_nokey"])
    monkeypatch.setattr(settings, "stripe_secret_key", None)
    _hook(client, "customer.subscription.deleted", {**stale, "status": "canceled"}, "evt_nk1")
    _hook(client, "customer.subscription.updated", stale, "evt_nk2")
    assert _plan(client) == "free"


def test_event_for_an_unknown_subscription_touches_nobody(stripe):
    client, body = auth_client()
    _subscribe(client, stripe, "sub_mine")
    r = _hook(client, "customer.subscription.deleted", {
        "id": "sub_someone_else", "status": "canceled",
        "metadata": {"org_id": body["organization"]["id"]}}, "evt_unknown")
    assert r.status_code == 200 and r.json()["outcome"] == "unmatched"
    assert _plan(client) == "pro"


def test_checkout_without_subscription_id_fails_visibly(stripe):
    client, _ = auth_client()
    ref = client.post("/billing/checkout", json={"plan_code": "pro"}).json()["reference"]
    assert _hook(client, "checkout.session.completed", {"client_reference_id": ref}, "evt_nosub").status_code == 500


# ------------------------------- refunds + disputes -------------------------------
def test_renewal_refund_stops_billing_at_stripe(stripe):
    client, body = auth_client()
    _subscribe(client, stripe, "sub_rfd")
    db = SessionLocal()     # the checkout was a month ago
    db.query(Payment).filter_by(organization_id=body["organization"]["id"]).update(
        {"created_at": datetime.utcnow() - timedelta(days=31)})
    db.commit(); db.close()
    _hook(client, "invoice.paid", _invoice("in_rfd", "sub_rfd", new_api=True), "evt_rfd_paid")
    charge = {"id": "ch_1", "payment_intent": "pi_x", "customer": "cus_sub_rfd", "amount": 4900,
              "created": _unix(datetime.utcnow())}
    _hook(client, "charge.refunded", {**charge, "refunded": False}, "evt_partial")
    assert _plan(client) == "pro"           # partial refund: still a customer
    _hook(client, "charge.refunded", {**charge, "refunded": True}, "evt_full")
    assert _plan(client) == "free" and stripe.subs["sub_rfd"]["status"] == "canceled"


def test_dispute_stops_billing_at_stripe(stripe):
    client, _ = auth_client()
    ref = _subscribe(client, stripe, "sub_dsp")
    _hook(client, "charge.dispute.created", {"id": "dp_1", "metadata": {"reference": ref}}, "evt_dsp")
    assert stripe.subs["sub_dsp"]["status"] == "canceled" and _plan(client) == "free"


def _two_subs(client, stripe, a, b):
    """Two finished checkouts, the first one a little older."""
    refs = [client.post("/billing/checkout", json={"plan_code": "pro"}).json()["reference"] for _ in range(2)]
    for sid, ref in zip((a, b), refs):
        stripe.add(sid)
        assert _hook(client, "checkout.session.completed", {
            "client_reference_id": ref, "subscription": sid, "customer": f"cus_{sid}",
            "amount_total": 5390}, f"evt_{sid}").status_code == 200
    return refs


def test_a_paid_subscription_outranks_a_past_due_duplicate(stripe):
    client, _ = auth_client()
    _two_subs(client, stripe, "sub_ok", "sub_dup")
    stripe.subs["sub_dup"]["status"] = "past_due"
    _hook(client, "invoice.payment_failed", _invoice("in_dup", "sub_dup"), "evt_dup_fail")
    assert _sub("sub_dup").status == "past_due"
    assert _plan(client) == "pro"


@pytest.mark.parametrize("refunded", [0, 1])
@pytest.mark.parametrize("event", ["charge.refunded", "charge.dispute.created"])
def test_reversing_a_duplicate_ends_only_that_subscription(stripe, refunded, event):
    client, _ = auth_client()
    sids = [f"sub_{x}_{refunded}_{event[7:10]}" for x in "ab"]
    _two_subs(client, stripe, *sids)
    charge = {"id": f"ch_{sids[refunded]}", "payment_intent": "pi_unknown", "amount": 5390,
              "customer": f"cus_{sids[refunded]}", "created": _unix(datetime.utcnow())}
    # A real dispute names the charge but neither the customer nor our reference.
    stripe.charges[charge["id"]] = charge
    obj = charge if event == "charge.refunded" else {
        "id": "dp_x", "charge": charge["id"], "payment_intent": "pi_unknown", "amount": 5390}
    r = _hook(client, event, obj, f"evt_rev_{sids[refunded]}")
    assert r.json()["outcome"] == "processed"
    assert stripe.subs[sids[refunded]]["status"] == "canceled"
    assert stripe.subs[sids[1 - refunded]]["status"] == "active"
    assert _plan(client) == "pro"


# ------------------------------- lost webhooks -------------------------------
def test_overdue_subscriptions_are_reread_from_the_provider(stripe):
    client, _ = auth_client()
    _subscribe(client, stripe, "sub_lost")
    stripe.subs["sub_lost"]["status"] = "canceled"      # the webhook never arrived
    db = SessionLocal()
    try:
        service.sync_overdue_subscriptions(db)
        assert _sub("sub_lost").status == "active"      # not overdue yet: not asked about
        db.query(Subscription).filter_by(provider_subscription_id="sub_lost").update(
            {"current_period_end": datetime.utcnow() - timedelta(days=2)})
        db.commit()
        assert service.sync_overdue_subscriptions(db) >= 1
    finally:
        db.close()
    assert _plan(client) == "free"


# ------------------------------- provider details -------------------------------
def test_checkout_tags_what_stripe_creates(monkeypatch):
    sent = {}
    monkeypatch.setattr(settings, "stripe_secret_key", "sk_test_fake")
    monkeypatch.setattr(settings, "stripe_price_pro", None)

    def post(url, **k):
        sent.update(k)
        return httpx.Response(200, json={"id": "cs", "url": "u"}, request=httpx.Request("POST", url))
    monkeypatch.setattr(stripe_provider.httpx, "post", post)
    kw = dict(reference="r1", plan_code="pro", amount_cents=1, currency="usd", customer_email=None,
              success_url="s", cancel_url="c", metadata={"org_id": "o1"})
    StripeProvider().create_checkout(kind="subscription", **kw)
    assert sent["data"]["subscription_data[metadata][org_id]"] == "o1"
    assert sent["data"]["line_items[0][price_data][recurring][interval]"] == "month"
    assert sent["headers"]["Idempotency-Key"] == "checkout-r1"
    StripeProvider().create_checkout(kind="one_time_report", **kw)
    assert sent["data"]["payment_intent_data[metadata][org_id]"] == "o1"


def test_signature_accepted_while_secret_is_rolled(monkeypatch):
    monkeypatch.setattr(settings, "stripe_webhook_secret", SECRET)
    payload = b'{"id": "e", "type": "x", "data": {"object": {}}}'
    good = make_stripe_signature(payload, SECRET, 1700000000)
    assert StripeProvider().verify_and_parse_webhook(payload, good + ",v1=deadbeef").id == "e"


def test_invoice_numbers_do_not_repeat_after_a_gap():
    db = SessionLocal()
    try:
        year = datetime.utcnow().year
        db.add(Invoice(organization_id="gap", number=f"AEO-{year}-99990"))
        db.commit()
        assert service._next_invoice_number(db) == f"AEO-{year}-99991"
        db.query(Invoice).filter_by(organization_id="gap").delete()
        db.commit()
    finally:
        db.close()


def test_reconcile_is_read_only_by_default_and_applies_only_requested_cancellations(stripe):
    from scripts.reconcile_subscriptions import reconcile
    sids = ["sub_req", "sub_req2", "sub_ended", "sub_told", "sub_orphan", "sub_fine"]
    orgs = {}
    for sid in sids:
        client, body = auth_client()
        _subscribe(client, stripe, sid)
        orgs[sid] = body["organization"]["id"]
    db = SessionLocal()
    try:
        # Other tests' rows are "errors" here: the fake provider doesn't know them.
        def local(sid, **values):
            db.query(Subscription).filter_by(provider_subscription_id=sid).update(values)
        local("sub_req", cancel_at_period_end=True)
        local("sub_req2", cancel_at_period_end=True)
        local("sub_ended", status="canceled")
        db.add(NotificationLog(organization_id=orgs["sub_told"], kind="subscription_cancelled", status="sent",
                               created_at=datetime.utcnow() - timedelta(days=40),
                               meta={"subscription_id": _sub("sub_told").id}))
        db.query(Organization).filter_by(id=orgs["sub_orphan"]).delete()
        db.commit()
        before = {sid: (_sub(sid).status, _sub(sid).cancel_at_period_end, _sub(sid).updated_at) for sid in sids}

        lines = []
        assert reconcile(db, out=lines.append)["fixed"] == 0
        assert stripe.writes() == []
        assert before == {sid: (_sub(sid).status, _sub(sid).cancel_at_period_end, _sub(sid).updated_at) for sid in sids}
        found = {sid: [ln for ln in lines if f"subscription={sid} " in ln] for sid in sids}
        for sid, expected in (("sub_req", "CANCEL REQUESTED"), ("sub_ended", "ENDED HERE"),
                              ("sub_told", "paid since: 1"), ("sub_orphan", "ORGANIZATION DELETED")):
            assert expected in found[sid][0]
        assert found["sub_fine"] == []

        assert reconcile(db, apply=True, only={"sub_req", "sub_ended"}, out=lines.append)["fixed"] == 1
        assert stripe.writes() == [("POST", "sub_req", {"cancel_at_period_end": "true"})]
        assert reconcile(db, apply=True, out=lines.append)["fixed"] == 1      # sub_req2; sub_req is done
        assert {c[1] for c in stripe.writes()} == {"sub_req", "sub_req2"}
    finally:
        db.close()


def test_reconcile_respects_a_customer_who_resumed_meanwhile(stripe):
    from scripts.reconcile_subscriptions import _apply
    client, _ = auth_client()
    _subscribe(client, stripe, "sub_mind")      # not flagged: they resumed after the report
    db = SessionLocal()
    try:
        assert _apply(db, _sub("sub_mind").id) is False and stripe.writes() == []
    finally:
        db.close()


def test_a_cancellation_that_was_never_sent_survives_until_it_is(stripe):
    """Older versions only flagged it here. Syncing must not erase the customer's request."""
    from scripts.reconcile_subscriptions import reconcile
    client, _ = auth_client()
    _subscribe(client, stripe, "sub_leg")
    db = SessionLocal()
    try:
        db.query(Subscription).filter_by(provider_subscription_id="sub_leg").update({
            "cancel_at_period_end": True, "current_period_end": datetime.utcnow() - timedelta(days=3)})
        db.commit()
        _sync_now()
        _hook(client, "customer.subscription.updated", dict(stripe.subs["sub_leg"]), "evt_leg")
        _hook(client, "invoice.paid", _invoice("in_leg", "sub_leg"), "evt_leg_paid")
        assert _sub("sub_leg").cancel_at_period_end is True and stripe.writes() == []
        assert reconcile(db, apply=True, only={"sub_leg"}, out=lambda _: None)["fixed"] == 1
        assert stripe.subs["sub_leg"]["cancel_at_period_end"] is True
        assert _sub("sub_leg").cancel_confirmed_at is not None

        # Once confirmed, undoing it at Stripe is respected, by syncing and by the script.
        stripe.subs["sub_leg"]["cancel_at_period_end"] = False
        stripe.calls.clear()
        reconcile(db, apply=True, only={"sub_leg"}, out=lambda _: None)
        assert stripe.writes() == []
        _hook(client, "customer.subscription.updated", dict(stripe.subs["sub_leg"]), "evt_leg2")
        s = _sub("sub_leg")
        assert (s.cancel_at_period_end, s.cancel_confirmed_at) == (False, None)
    finally:
        db.close()


def test_resuming_withdraws_a_cancellation_that_was_never_sent(stripe):
    client, _ = auth_client()
    _subscribe(client, stripe, "sub_lr")
    db = SessionLocal()
    db.query(Subscription).filter_by(provider_subscription_id="sub_lr").update({"cancel_at_period_end": True})
    db.commit(); db.close()
    assert client.patch("/billing/subscription/resume").status_code == 200
    assert _sub("sub_lr").cancel_at_period_end is False


def test_a_late_failure_for_a_settled_payment_alarms_nobody(stripe):
    client, body = auth_client()
    _subscribe(client, stripe, "sub_lf")        # Stripe already reports it as active
    _hook(client, "invoice.payment_failed", _invoice("in_lf", "sub_lf"), "evt_lf")
    org_id = body["organization"]["id"]
    assert _rows(NotificationLog, org_id, kind="payment_failed") == []
    assert _rows(Payment, org_id, status="failed") == [] and _plan(client) == "pro"
