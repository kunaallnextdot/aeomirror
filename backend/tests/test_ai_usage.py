"""AI cost controls: token accounting, configured prices only, spending limits enforced
before the call, and no duplicate or repeated paid calls."""
import sys
import threading
import time
import types

import pytest
from pydantic import ValidationError

from app.config import Settings, settings
from app.core import ai, ai_usage, inflight
from app.db.models import AiUsage, Scan
from app.db.session import SessionLocal
from app.reports import ai_writer
from app.reports import service as report_service
from tests.authutil import auth_client
from tests.test_monitoring import good_bundle, set_fetch

PRICES = '{"m-1": {"input": 2, "output": 10, "web_search_per_1000": 10}}'


class FakeAnthropic(types.ModuleType):
    """Stands in for the SDK module. `errors` are raised by successive calls first."""

    def __init__(self, *, text="ok", errors=()):
        super().__init__("anthropic")
        self.calls, self.client_kwargs, self.errors = 0, None, list(errors)
        outer = self

        class Anthropic:
            def __init__(self, **kw):
                outer.client_kwargs = kw
                self.messages = self

            def create(self, **kw):
                outer.calls += 1
                if outer.errors:
                    raise outer.errors.pop(0)
                return types.SimpleNamespace(
                    model=kw["model"], usage=types.SimpleNamespace(input_tokens=1000, output_tokens=200),
                    content=[types.SimpleNamespace(type="text", text=text)])
        self.Anthropic = Anthropic


@pytest.fixture
def sdk(monkeypatch):
    fake = FakeAnthropic()
    monkeypatch.setitem(sys.modules, "anthropic", fake)
    monkeypatch.setattr(settings, "anthropic_api_key", "test-key")
    monkeypatch.setattr(settings, "ai_model", "m-1")
    monkeypatch.setattr(ai, "_RETRY_BACKOFF_SECONDS", 0)
    return fake


def _rows(org):
    db = SessionLocal()
    try:
        return db.query(AiUsage).filter_by(organization_id=org).all()
    finally:
        db.close()


# ------------------------------- accounting -------------------------------
def test_tokens_are_recorded_and_cost_unknown_without_a_price(sdk):
    with ai_usage.context("org-a1", "report_narrative"):
        assert ai.complete("s", "u") == "ok"
    (row,) = _rows("org-a1")
    assert (row.feature, row.provider, row.model) == ("report_narrative", "anthropic", "m-1")
    assert (row.input_tokens, row.output_tokens) == (1000, 200)
    assert row.cost_usd is None and row.cost_source is None      # never a guess


def test_cost_uses_configured_prices(sdk, monkeypatch):
    monkeypatch.setattr(settings, "ai_token_prices_json", PRICES)
    with ai_usage.context("org-a2", "x"):
        ai.complete("s", "u")
    assert _rows("org-a2")[0].cost_usd == pytest.approx(0.004)       # 1000*$2/M + 200*$10/M
    assert ai_usage.cost_of("m-1", {"input": 0, "output": 0, "web_searches": 3})[0] == pytest.approx(0.03)
    assert ai_usage.cost_of("m-1-20260101", {"input": 1000, "output": 200})[1] == "tokens"
    assert ai_usage.cost_of("m-2", {"input": 1, "output": 1}) == (None, None)
    assert ai_usage.cost_of("m-2", {"input": 1, "output": 1}, per_call_rate=0.02) == (0.02, "per_call_rate")


def test_an_alias_is_priced_as_the_model_that_was_requested(sdk, monkeypatch):
    monkeypatch.setattr(settings, "ai_token_prices_json", PRICES)
    with ai_usage.context("org-alias", "x"):
        r = ai_usage.reserve("anthropic", "m-1", prompt_chars=10, max_output_tokens=10)
    ai_usage.settle(r, "something-else-20260101", {"input": 1000, "output": 200})
    (row,) = _rows("org-alias")
    assert row.model == "something-else-20260101" and row.cost_usd == pytest.approx(0.004)


def test_unusable_responses_are_still_recorded(monkeypatch, sdk):
    monkeypatch.setitem(sys.modules, "anthropic", FakeAnthropic(text=""))
    with ai_usage.context("org-a3", "x"):
        assert ai.complete_with_usage("s", "u") == (None, None)
    assert len(_rows("org-a3")) == 1


def test_one_retry_only_and_none_inside_the_sdk(monkeypatch, sdk):
    err = type("RateLimitError", (Exception,), {"status_code": 429})
    fake = FakeAnthropic(errors=[err(), err(), err()])
    monkeypatch.setitem(sys.modules, "anthropic", fake)
    with ai_usage.context("org-a4", "x"):
        assert ai.complete("s", "u") is None
    assert fake.calls == 2 and fake.client_kwargs["max_retries"] == 0
    assert _rows("org-a4") == []


def _error(name, **attrs):
    return type(name, (Exception,), attrs)()


@pytest.mark.parametrize("error, kept", [
    (_error("APITimeoutError"), 1), (_error("APIStatusError", status_code=504), 1),   # maybe billed
    (_error("BadRequestError", status_code=400), 0)])                                 # certainly not
def test_a_call_without_an_answer_keeps_its_projected_cost_unless_unbilled(sdk, monkeypatch, error, kept):
    monkeypatch.setattr(settings, "ai_token_prices_json", PRICES)
    sdk.errors = [error]
    org = f"org-e-{type(error).__name__}"
    with ai_usage.context(org, "x"):
        ai.complete("s", "u", max_tokens=1000, retry_timeouts=False)
    rows = [r for r in _rows(org) if r.cost_source == "reserved"]
    assert len(rows) == kept and all(r.cost_usd >= 0.01 for r in rows)      # 1000 out * $10/M


def test_a_timed_out_attempt_is_not_repeated_when_asked_not_to(sdk):
    sdk.errors = [_error("APITimeoutError")] * 2
    assert ai.complete("s", "u", retry_timeouts=False) is None and sdk.calls == 1
    sdk.calls = 0
    sdk.errors = [_error("APITimeoutError")]
    assert ai.complete("s", "u") == "ok" and sdk.calls == 2


def test_missing_usage_is_not_free(sdk, monkeypatch):
    monkeypatch.setattr(settings, "ai_token_prices_json", PRICES)
    with ai_usage.context("org-nousage", "x"):
        r = ai_usage.reserve("anthropic", "m-1", prompt_chars=3000, max_output_tokens=1000)
    ai_usage.settle(r, "m-1", {"input": None, "output": None})
    (row,) = _rows("org-nousage")
    assert row.cost_usd > 0.01 and row.cost_source == "reserved"


# ------------------------------- limits -------------------------------
def test_shipped_limits_and_prices(monkeypatch):
    for name in ("AI_MONTHLY_SPEND_LIMIT_USD", "AI_ORG_MONTHLY_SPEND_LIMIT_USD"):
        monkeypatch.delenv(name)
    s = Settings(_env_file=None)
    assert (s.ai_monthly_spend_limit_usd, s.ai_org_monthly_spend_limit_usd) == (100, 5)
    assert s.answer_tracking_anthropic_max_searches == 5 and s.url_crawl_ai_org_daily_cap == 150
    assert (s.free_monthly_answer_tracking_runs, s.answer_tracking_monthly_reanalysis_limit) == (1, 8)
    monkeypatch.setattr(settings, "ai_token_prices_json", "")
    assert ai_usage.price_for(s.ai_model)["output"] == 5     # AI keeps working with limits on
    monkeypatch.setenv("AI_MONTHLY_SPEND_LIMIT_USD", "")     # blank must not remove the limit
    monkeypatch.setenv("AI_ORG_MONTHLY_SPEND_LIMIT_USD", "off")
    s = Settings(_env_file=None)
    assert (s.ai_monthly_spend_limit_usd, s.ai_org_monthly_spend_limit_usd) == (100, None)
    for bad in ("-1", "nan", "inf", "lots"):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, ai_monthly_spend_limit_usd=bad)


def test_calls_in_flight_count_toward_the_limit(monkeypatch):
    monkeypatch.setattr(settings, "ai_token_prices_json", PRICES)
    monkeypatch.setattr(settings, "ai_org_monthly_spend_limit_usd", 0.025)
    with ai_usage.context("org-fly", "x"):
        for _ in range(2):      # about $0.01 each, neither finished
            ai_usage.reserve("anthropic", "m-1", prompt_chars=3, max_output_tokens=1000)
        with pytest.raises(ai_usage.LimitReached, match="org_budget"):
            ai_usage.reserve("anthropic", "m-1", prompt_chars=3, max_output_tokens=1000)


def _spend(org, usd):
    db = SessionLocal()
    db.add(AiUsage(organization_id=org, feature="x", provider="p", model="m", cost_usd=usd))
    db.commit(); db.close()


def test_global_limit_blocks_before_the_call(sdk, monkeypatch):
    monkeypatch.setattr(settings, "ai_token_prices_json", PRICES)
    _spend("org-b0", 1.0)
    monkeypatch.setattr(settings, "ai_monthly_spend_limit_usd", 0.5)
    with ai_usage.context("org-b1", "x"):       # a different org: the limit is platform-wide
        assert ai.complete("s", "u") is None
    assert sdk.calls == 0


def test_org_limit_blocks_only_that_org(sdk, monkeypatch):
    monkeypatch.setattr(settings, "ai_token_prices_json", PRICES)
    monkeypatch.setattr(settings, "ai_org_monthly_spend_limit_usd", 0.5)
    _spend("org-c1", 0.6)
    for org, expected in (("org-c1", None), ("org-c2", "ok")):
        with ai_usage.context(org, "x"):
            assert ai.complete("s", "u") == expected


def test_a_limit_without_prices_refuses_rather_than_not_counting(sdk, monkeypatch):
    monkeypatch.setattr(settings, "ai_monthly_spend_limit_usd", 1_000_000)
    assert ai.complete("s", "u") is None and sdk.calls == 0


def test_org_daily_call_limit(sdk, monkeypatch):
    monkeypatch.setattr(settings, "ai_org_daily_call_limit", 2)
    with ai_usage.context("org-d1", "x"):
        assert [ai.complete("s", "u") for _ in range(3)] == ["ok", "ok", None]
    assert sdk.calls == 2


@pytest.mark.parametrize("bad", ["not json", "[]", '{"m": {"input": 1}}', '{"m": {"input": -1, "output": 1}}',
                                 '{"m": {"input": "1", "output": 1}}', '{"m": {"input": 0, "output": 0}}'])
def test_bad_prices_stop_startup(bad):
    with pytest.raises(ValidationError):
        Settings(ai_token_prices_json=bad)


# ------------------------------- no duplicate work -------------------------------
def test_single_flight_expires_and_only_releases_its_own_claim():
    first = inflight.acquire("k1", 30)
    assert first and inflight.acquire("k1", 30) is None
    inflight.release("k1", "someone-else")
    assert inflight.acquire("k1", 30) is None
    inflight.release("k1", first)
    assert inflight.acquire("k1", 0) and inflight.acquire("k1", 30)


def _scan(monkeypatch, url):
    set_fetch(monkeypatch, good_bundle)
    client, _ = auth_client()
    return client.post("/v1/scan", json={"url": url}).json()["scan_id"]


def _generate(scan_id, out):
    db = SessionLocal()
    try:
        user = types.SimpleNamespace(email_verified=True)
        out.append(report_service.generate_report(db, db.get(Scan, scan_id), user=user)[0].get("ai"))
    finally:
        db.close()


def test_simultaneous_report_views_pay_for_one_narrative(monkeypatch):
    scan_id = _scan(monkeypatch, "http://narr1.example/")
    monkeypatch.setattr(settings, "anthropic_api_key", "test-key")
    calls = []

    def slow(report, *, tier):
        calls.append(tier); time.sleep(0.4)
        return {"executive_summary": "hello"}
    monkeypatch.setattr(ai_writer, "write_narrative", slow)
    out = []
    threads = [threading.Thread(target=_generate, args=(scan_id, out)) for _ in range(3)]
    [t.start() for t in threads]; [t.join() for t in threads]
    assert len(calls) == 1
    assert [a and a["executive_summary"] for a in out] == ["hello"] * 3
    for _ in range(3):          # whichever row is latest, later views reuse it too
        _generate(scan_id, out)
    assert len(calls) == 1 and all(out)


def test_failed_narrative_is_not_retried_on_every_view(monkeypatch):
    scan_id = _scan(monkeypatch, "http://narr2.example/")
    monkeypatch.setattr(settings, "anthropic_api_key", "test-key")
    calls = []
    monkeypatch.setattr(ai_writer, "write_narrative", lambda report, *, tier: calls.append(1))
    for _ in range(3):
        _generate(scan_id, [])
    assert len(calls) == 1


def test_content_insight_double_click_pays_once(monkeypatch):
    client, _ = auth_client()
    set_fetch(monkeypatch, good_bundle)
    scan_id = client.post("/v1/scan", json={"url": "http://dbl.example/"}).json()["scan_id"]
    url = client.get(f"/api/scans/{scan_id}").json()["url"]
    token = inflight.acquire(f"content-insight:{scan_id}:{url}", 30)
    try:
        assert client.post(f"/api/scans/{scan_id}/content-insights", json={}).status_code == 409
    finally:
        inflight.release(f"content-insight:{scan_id}:{url}", token)


def test_an_insight_that_outlasts_its_request_is_saved_and_not_paid_for_again(monkeypatch):
    from fastapi.testclient import TestClient
    from app.api import routes_dashboard
    from app.main import app
    from app.scanner import ai_content
    client, _ = auth_client()
    set_fetch(monkeypatch, good_bundle)
    scan_id = client.post("/v1/scan", json={"url": "http://slowinsight.example/"}).json()["scan_id"]

    async def page(url, retries=0):
        return good_bundle(url)
    monkeypatch.setattr(routes_dashboard, "fetch", page)
    monkeypatch.setattr(settings, "content_insight_budget_seconds", 0.2)
    calls = []

    def slow(*a, **k):
        calls.append(1)
        time.sleep(1.0)
        return {"tone": "ok"}
    monkeypatch.setattr(ai_content, "analyze_content", slow)
    path = f"/api/scans/{scan_id}/content-insights"
    with TestClient(app, headers=dict(client.headers), cookies=client.cookies) as c:   # one event loop, as in production
        assert c.post(path, json={}).status_code == 504
        assert c.post(path, json={}).status_code == 409         # still working on it
        deadline = time.time() + 10
        while (r := c.post(path, json={})).status_code == 409 and time.time() < deadline:
            time.sleep(0.05)
    assert r.status_code == 200 and r.json()["cached"] is True
    assert len(calls) == 1


@pytest.mark.parametrize("limit, counted", [(0.0, 0), (5.0, 1)])
def test_a_refused_page_analysis_does_not_use_the_shared_daily_allowance(sdk, monkeypatch, limit, counted):
    from app.db.models import CrawlJob, CrawlUrl, UsageEvent
    from app.services.url_intelligence import ai_analysis
    monkeypatch.setattr(settings, "ai_token_prices_json", PRICES)
    monkeypatch.setattr(settings, "ai_org_monthly_spend_limit_usd", limit)
    org = f"org-page-{counted}"

    def row(model, **values):       # fill whatever else the table requires
        for c in model.__table__.columns:
            if not c.nullable and c.default is None and c.name not in values:
                values[c.name] = "x"
        db.add(obj := model(**values)); db.commit()
        return obj
    db = SessionLocal()
    try:
        job = row(CrawlJob, organization_id=org)
        page = row(CrawlUrl, crawl_job_id=job.id, normalized_key=org, template_id="t",
                   content_fingerprint=org, evidence={"title": "x"})
        ai_analysis.analyze_template(db, job, page, affected_url_count=1)
        assert (sdk.calls, job.ai_calls_total,
                db.query(UsageEvent).filter_by(organization_id=org).count()) == (counted,) * 3
    finally:
        db.close()


def test_a_claim_is_seen_by_other_processes_without_redis():
    """Production runs two web processes: a claim kept in memory would not stop the other."""
    import os
    import subprocess
    import sys
    code = "from app.core import inflight; print('got', inflight.acquire('k-proc', 30) is not None)"

    def other_process():
        env = {**os.environ, "TEST_DATABASE_URL": settings.database_url}
        out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60)
        return out.stdout.strip()
    token = inflight.acquire("k-proc", 30)
    assert other_process() == "got False"
    inflight.release("k-proc", token)
    assert other_process() == "got True"
