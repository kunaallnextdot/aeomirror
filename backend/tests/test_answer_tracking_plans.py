"""Answer Tracking plan enforcement: what Free and Pro may run, that simulator runs never
touch the live quota or schedule, and that one run is paid for once."""
import asyncio
from datetime import datetime, timedelta

import pytest

from app.config import settings
from app.core import ai_usage, inflight
from app.db.models import (
    AiUsage, PLAN_PRO, PromptResult, PromptResultAnalysis, PromptRun, PromptSet, Subscription, TrackedPrompt,
    UsageEvent,
)
from app.db.session import SessionLocal
from app.services.answer_simulator.service import create_simulation_run
from app.services.answer_tracking import providers as at_providers
from app.services.answer_tracking import extraction, runner, scheduling, service
from app.services.answer_tracking.errors import RunRefused
from tests.authutil import auth_client
from tests.test_answer_tracking import FakeProvider, _make_set, _patch_providers


@pytest.fixture
def db():
    s = SessionLocal()
    yield s
    s.close()


@pytest.fixture(autouse=True)
def enforced(monkeypatch):
    monkeypatch.setattr(settings, "billing_enforced", True)


def _org(db, *, pro=False):
    client, body = auth_client()
    org_id = body["organization"]["id"]
    if pro:
        db.add(Subscription(organization_id=org_id, plan_code=PLAN_PRO, status="active"))
        db.commit()
    return client, org_id


def _past_run(db, ps, days=20, **kw):
    at = datetime.utcnow() - timedelta(days=days)
    run = PromptRun(organization_id=ps.organization_id, prompt_set_id=ps.id, status="completed",
                    extraction_status="complete", started_at=at, completed_at=at, created_at=at, **kw)
    db.add(run); db.commit()
    return run


def _due_ids(db, now=None):
    return {ps.id for ps in service.due_prompt_sets(db, now or datetime.utcnow())}


# ------------------------------- plans -------------------------------
def test_free_gets_its_manual_allowance_then_an_upgrade_prompt(db, monkeypatch):
    provider = FakeProvider()
    _patch_providers(monkeypatch, [provider])
    client, org = _org(db)
    a, b = _make_set(db, org, name="A").id, _make_set(db, org, name="B").id
    assert client.post(f"/prompt-sets/{a}/run").status_code == 200
    calls = provider.calls
    r = client.post(f"/prompt-sets/{b}/run?override=true")      # owner override can't lift a quota
    assert r.status_code == 402 and "Upgrade to Pro" in r.json()["detail"]
    assert provider.calls == calls
    q = client.get("/billing/subscription").json()["usage"]["answer_tracking"]
    assert (q["limit"], q["used"], q["remaining"]) == (1, 1, 0)


def test_free_is_never_scheduled_pro_is(db, monkeypatch):
    provider = FakeProvider()
    _patch_providers(monkeypatch, [provider])
    monkeypatch.setattr(settings, "answer_tracking_scheduled_batch_size", 1000)
    _, free = _org(db)
    _, pro = _org(db, pro=True)
    free_set, pro_set = _make_set(db, free), _make_set(db, pro)
    _past_run(db, free_set); _past_run(db, pro_set)
    due = _due_ids(db)
    assert pro_set.id in due and free_set.id not in due
    with pytest.raises(RunRefused) as e:        # and the gate itself refuses, not just the query
        service.create_run(db, free_set, scheduled=True)
    assert e.value.reason == "plan"
    asyncio.run(scheduling.run_scheduled(db))
    assert db.query(PromptRun).filter_by(prompt_set_id=pro_set.id).count() == 2
    assert db.query(PromptRun).filter_by(prompt_set_id=free_set.id).count() == 1


@pytest.mark.parametrize("status", ["canceled", "past_due"])
def test_schedule_stops_when_pro_ends(db, status):
    _, org = _org(db, pro=True)
    ps = _make_set(db, org)
    _past_run(db, ps)
    assert ps.id in _due_ids(db)
    db.query(Subscription).filter_by(organization_id=org).update({"status": status}); db.commit()
    assert ps.id not in _due_ids(db)


def test_pro_keeps_its_configured_monthly_limit(db, monkeypatch):
    _patch_providers(monkeypatch, [FakeProvider()])
    client, org = _org(db, pro=True)
    limit = settings.answer_tracking_monthly_run_limit
    for i in range(limit):
        assert client.post(f"/prompt-sets/{_make_set(db, org, name=str(i)).id}/run").status_code == 200
    r = client.post(f"/prompt-sets/{_make_set(db, org).id}/run")
    assert r.status_code == 429 and r.headers["X-Run-Refused-Reason"] == "monthly_limit"


def test_deleting_a_prompt_set_does_not_refund_quota(db, monkeypatch):
    _patch_providers(monkeypatch, [FakeProvider()])
    client, org = _org(db)
    first = _make_set(db, org).id
    client.post(f"/prompt-sets/{first}/run")
    assert client.delete(f"/prompt-sets/{first}").status_code == 200
    assert client.post(f"/prompt-sets/{_make_set(db, org).id}/run").status_code == 402


def test_quota_is_per_org_and_per_month(db):
    _, org = _org(db)
    _, other = _org(db)
    db.add(UsageEvent(organization_id=org, kind="answer_tracking_run", created_at=datetime(2001, 1, 5)))
    db.add(UsageEvent(organization_id=other, kind="answer_tracking_run"))
    db.commit()
    assert service.runs_this_month(db, org, datetime.utcnow()) == 0
    assert service.runs_this_month(db, other, datetime.utcnow()) == 1


# ------------------------------- simulator isolation -------------------------------
def test_simulator_runs_never_schedule_block_or_consume(db, monkeypatch):
    _patch_providers(monkeypatch, [FakeProvider()])
    client, org = _org(db, pro=True)
    ps = _make_set(db, org)
    _past_run(db, ps, run_mode="simulator")
    assert ps.id not in _due_ids(db) and service.is_due(db, ps, datetime.utcnow()) is False
    recent = create_simulation_run(db, ps, llm_step_requested=False)
    recent.status = "completed"
    recent.started_at = recent.completed_at = datetime.utcnow()
    create_simulation_run(db, ps, llm_step_requested=False)     # one still pending
    db.commit()
    assert service.runs_this_month(db, org, datetime.utcnow()) == 0
    assert client.post(f"/prompt-sets/{ps.id}/run").status_code == 200


# ------------------------------- duplicates + failures -------------------------------
def test_second_run_refused_while_one_is_in_progress(db, monkeypatch):
    _patch_providers(monkeypatch, [FakeProvider()])
    client, org = _org(db, pro=True)
    ps_id = _make_set(db, org).id
    first = service.create_run(db, db.get(PromptSet, ps_id))
    r = client.post(f"/prompt-sets/{ps_id}/run?override=true")
    assert r.status_code == 409 and r.headers["X-Run-Refused-Reason"] == "in_progress"
    # A run whose process died stops blocking after the timeout.
    first.created_at = datetime.utcnow() - timedelta(hours=2); db.commit()
    assert client.post(f"/prompt-sets/{ps_id}/run").status_code == 200
    db.expire_all()
    assert db.get(PromptRun, first.id).status == "failed"


def test_interrupted_run_is_closed_as_failed(db, monkeypatch):
    _patch_providers(monkeypatch, [FakeProvider()])
    _, org = _org(db, pro=True)
    run = service.create_run(db, _make_set(db, org))

    async def boom(*a, **k):
        raise asyncio.CancelledError
    monkeypatch.setattr(runner, "_run_calls", boom)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(runner.execute_run(db, run))
    db.refresh(run)
    assert run.status == "failed" and run.completed_at


def test_failed_scheduled_run_is_not_retried_every_pass(db, monkeypatch):
    _patch_providers(monkeypatch, [FakeProvider(error=at_providers.ProviderError("down", status_code=401))])
    monkeypatch.setattr(settings, "answer_tracking_scheduled_batch_size", 1000)
    _, org = _org(db, pro=True)
    ps = _make_set(db, org)
    _past_run(db, ps)
    for _ in range(3):
        asyncio.run(scheduling.run_scheduled(db))
    assert db.query(PromptRun).filter_by(prompt_set_id=ps.id, status="failed").count() == 1
    assert ps.id in _due_ids(db, datetime.utcnow() + timedelta(hours=25))


def test_a_pass_runs_at_most_one_batch(db, monkeypatch):
    _patch_providers(monkeypatch, [FakeProvider()])
    monkeypatch.setattr(settings, "answer_tracking_scheduled_batch_size", 2)
    _, org = _org(db, pro=True)
    for i in range(4):
        _past_run(db, _make_set(db, org, name=str(i)))
    assert asyncio.run(scheduling.run_scheduled(db)) == 2


@pytest.mark.parametrize("providers,active,reason", [([], True, "no_providers"), ([FakeProvider()], False, "no_prompts")])
def test_a_run_that_would_do_nothing_costs_no_quota(db, monkeypatch, providers, active, reason):
    _patch_providers(monkeypatch, providers)
    client, org = _org(db)
    ps = _make_set(db, org)
    db.query(TrackedPrompt).filter_by(prompt_set_id=ps.id).update({"is_active": active}); db.commit()
    r = client.post(f"/prompt-sets/{ps.id}/run")
    assert r.status_code == 409 and r.headers["X-Run-Refused-Reason"] == reason
    assert service.runs_this_month(db, org, datetime.utcnow()) == 0


# ------------------------------- AI budget + accounting -------------------------------
def test_run_and_analysis_are_recorded_and_stop_at_the_budget(db, monkeypatch):
    _patch_providers(monkeypatch, [FakeProvider()])
    client, org = _org(db, pro=True)
    a, b = _make_set(db, org, name="A").id, _make_set(db, org, name="B").id
    assert client.post(f"/prompt-sets/{a}/run").status_code == 200
    rows = db.query(AiUsage).filter_by(organization_id=org, feature="answer_tracking").all()
    assert len(rows) == settings.answer_tracking_runs_per_prompt
    assert {(r.input_tokens, r.output_tokens, r.cost_source) for r in rows} == {(1, 1, "per_call_rate")}
    monkeypatch.setattr(settings, "ai_monthly_spend_limit_usd", ai_usage.spent_this_month(db) + 0.001)
    r = client.post(f"/prompt-sets/{b}/run")
    assert r.status_code == 429 and r.headers["X-Run-Refused-Reason"] == "global_budget"
    assert db.query(PromptRun).filter_by(prompt_set_id=b).count() == 0


def test_reanalyse_is_pro_limited_and_never_loses_the_old_analysis(db, monkeypatch):
    client, org = _org(db)
    run = _past_run(db, _make_set(db, org))
    db.add(PromptResultAnalysis(result_id="r", run_id=run.id, organization_id=org, brand_mentioned=True,
                                extraction_failed=False, extraction_model="m"))
    db.commit()
    url = f"/prompt-runs/{run.id}/reanalyse"
    assert client.post(url).status_code == 402
    db.add(Subscription(organization_id=org, plan_code=PLAN_PRO, status="active")); db.commit()
    monkeypatch.setattr(settings, "ai_monthly_spend_limit_usd", 0.0)
    assert client.post(url).status_code == 429
    assert db.query(PromptResultAnalysis).filter_by(run_id=run.id).count() == 1
    monkeypatch.setattr(settings, "ai_monthly_spend_limit_usd", None)
    monkeypatch.setattr(settings, "answer_tracking_monthly_reanalysis_limit", 1)
    assert client.post(url).status_code == 200
    assert client.post(url).status_code == 429


def test_free_run_is_limited_to_a_few_prompts(db, monkeypatch):
    provider = FakeProvider()
    _patch_providers(monkeypatch, [provider])
    client, org = _org(db)
    ps = _make_set(db, org)
    have = db.query(TrackedPrompt).filter_by(prompt_set_id=ps.id).count()
    cap = settings.free_answer_tracking_max_prompts
    extra = [TrackedPrompt(prompt_set_id=ps.id, organization_id=org, text=f"q{i}") for i in range(cap + 1 - have)]
    db.add_all(extra); db.commit()
    r = client.post(f"/prompt-sets/{ps.id}/run")
    assert r.status_code == 402 and r.headers["X-Run-Refused-Reason"] == "prompt_limit"
    assert provider.calls == 0 and service.runs_this_month(db, org, datetime.utcnow()) == 0
    extra[0].is_active = False; db.commit()
    assert client.post(f"/prompt-sets/{ps.id}/run").status_code == 200
    _, pro = _org(db, pro=True)
    big = _make_set(db, pro)
    db.add_all([TrackedPrompt(prompt_set_id=big.id, organization_id=pro, text=f"q{i}") for i in range(cap + 1)])
    db.commit()
    service.create_run(db, big)     # not limited


# ------------------------------- interrupted analysis -------------------------------
GOOD = '{"brand_mentioned": true, "competitors_mentioned": [], "recommended_entities": []}'


def _run_to_analyse(db, monkeypatch, answers=4, **kw):
    """A finished run with stored answers, and the fake provider that will analyse them."""
    analyst = FakeProvider(responses=[GOOD])
    monkeypatch.setattr(at_providers, "extraction_provider", lambda: analyst)
    monkeypatch.setattr(settings, "answer_tracking_max_concurrency", 1)
    monkeypatch.setattr(settings, "answer_tracking_extraction_batch_size", 1000)
    db.query(PromptRun).filter(PromptRun.extraction_status != "complete").update({"extraction_status": "complete"})
    db.commit()
    _, org = _org(db, pro=True)
    ps = _make_set(db, org)
    pid = db.query(TrackedPrompt).filter_by(prompt_set_id=ps.id).first().id
    run = _past_run(db, ps, days=1)
    run.extraction_status = "pending"
    db.add_all([PromptResult(run_id=run.id, prompt_id=pid, organization_id=org, provider="anthropic",
                             model="m", run_index=i, raw_response="text") for i in range(answers)])
    db.commit()
    return org, run, analyst


def _analysis_state(db, org, run):
    db.expire_all()
    return (db.query(PromptResultAnalysis).filter_by(run_id=run.id).count(),
            db.query(AiUsage).filter_by(organization_id=org, feature="answer_tracking_analysis").count(),
            db.get(PromptRun, run.id).extraction_status)


@pytest.mark.parametrize("killed", [False, True])
def test_interrupted_analysis_keeps_its_cost_and_resumes_without_paying_twice(db, monkeypatch, killed):
    org, run, analyst = _run_to_analyse(db, monkeypatch)
    real = analyst.query

    async def hangs_on_third(*a, **k):
        if analyst.calls == 2:
            await asyncio.sleep(60)
        return await real(*a, **k)

    async def shut_down_meanwhile():
        await asyncio.wait_for(extraction.run_pending_extractions(db), timeout=1.5)
    analyst.query = hangs_on_third
    with pytest.raises(asyncio.TimeoutError):
        asyncio.run(shut_down_meanwhile())
    saved, paid, state = _analysis_state(db, org, run)
    assert (saved, state) == (2, "pending")
    assert paid == 3        # the third was sent: its projected cost stays on the books
    if killed:              # a killed process can't put the run back to pending
        db.query(PromptRun).filter_by(id=run.id).update({"extraction_status": "running"}); db.commit()
    analyst.query = real
    assert asyncio.run(extraction.run_pending_extractions(db)) == 1
    assert _analysis_state(db, org, run) == (4, 5, "complete")
    assert analyst.calls == 4       # each answer analysed once


def test_a_running_analysis_is_not_started_twice(db, monkeypatch):
    _, run, analyst = _run_to_analyse(db, monkeypatch)
    token = inflight.acquire(f"answer-analysis:{run.id}", 30)
    try:
        assert asyncio.run(extraction.run_pending_extractions(db)) == 0 and analyst.calls == 0
    finally:
        inflight.release(f"answer-analysis:{run.id}", token)


def test_analysis_pauses_at_the_org_limit_and_continues_later(db, monkeypatch):
    org, run, analyst = _run_to_analyse(db, monkeypatch)
    rate = settings.answer_tracking_rate_anthropic_usd
    monkeypatch.setattr(settings, "ai_org_monthly_spend_limit_usd", rate * 2.5)
    assert asyncio.run(extraction.run_pending_extractions(db)) == 0
    assert _analysis_state(db, org, run) == (2, 2, "pending")       # not marked as failed
    monkeypatch.setattr(settings, "ai_org_monthly_spend_limit_usd", None)
    assert asyncio.run(extraction.run_pending_extractions(db)) == 1
    assert _analysis_state(db, org, run) == (4, 4, "complete")


def test_a_run_stops_calling_at_the_limit(db, monkeypatch):
    provider = FakeProvider()
    _patch_providers(monkeypatch, [provider])
    _, org = _org(db, pro=True)
    run = service.create_run(db, _make_set(db, org))
    monkeypatch.setattr(settings, "ai_org_monthly_spend_limit_usd", 0.0)
    asyncio.run(runner.execute_run(db, run))
    assert provider.calls == 0 and run.status == "failed"
    assert service.runs_this_month(db, org, datetime.utcnow()) == 0


# ------------------------------- failures -------------------------------
def test_a_run_where_every_call_failed_costs_no_quota(db, monkeypatch):
    provider = FakeProvider(error=at_providers.ProviderError("down", status_code=401))
    _patch_providers(monkeypatch, [provider])
    client, org = _org(db)
    ps = _make_set(db, org).id
    assert client.post(f"/prompt-sets/{ps}/run").status_code == 200
    assert client.get("/billing/subscription").json()["usage"]["answer_tracking"]["remaining"] == 1
    provider._error = None
    assert client.post(f"/prompt-sets/{ps}/run").status_code == 200     # the outage is over
    assert client.get("/billing/subscription").json()["usage"]["answer_tracking"]["remaining"] == 0


def test_calls_paid_for_before_an_interruption_are_still_recorded(db, monkeypatch):
    _patch_providers(monkeypatch, [FakeProvider()])
    _, org = _org(db, pro=True)
    run = service.create_run(db, _make_set(db, org))
    real = runner._run_calls

    async def then_die(*a, **k):
        await real(*a, **k)
        raise asyncio.CancelledError
    monkeypatch.setattr(runner, "_run_calls", then_die)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(runner.execute_run(db, run))
    rows = db.query(AiUsage).filter_by(organization_id=org, feature="answer_tracking").all()
    assert rows and all(r.input_tokens == 1 for r in rows)


def test_orgs_that_are_nearly_out_of_budget_do_not_hold_back_the_others(db, monkeypatch):
    monkeypatch.setattr(settings, "ai_org_monthly_spend_limit_usd", 5.0)
    runs = []
    for i in range(4):
        org, run, analyst = _run_to_analyse(db, monkeypatch, answers=1)
        runs.append(run.id)
        if i < 3:       # room for less than one call
            db.add(AiUsage(organization_id=org, feature="x", provider="p", model="m", cost_usd=4.995))
    for i, rid in enumerate(runs):      # oldest first, the healthy org last
        db.query(PromptRun).filter_by(id=rid).update({
            "extraction_status": "pending", "created_at": datetime.utcnow() - timedelta(hours=9 - i)})
    db.commit()
    monkeypatch.setattr(settings, "answer_tracking_extraction_batch_size", 1)
    assert asyncio.run(extraction.run_pending_extractions(db)) == 1
    db.expire_all()
    assert [db.get(PromptRun, r).extraction_status for r in runs] == ["pending"] * 3 + ["complete"]


def test_analysis_cut_off_while_writing_suggestions_is_resumed(db, monkeypatch):
    from app.services.answer_tracking import gap_analysis
    org, run, analyst = _run_to_analyse(db, monkeypatch, answers=2)
    real = gap_analysis.run_gap_analysis_for_run

    async def hang(*a, **k):
        await asyncio.sleep(60)

    async def shut_down_meanwhile():
        await asyncio.wait_for(extraction.run_pending_extractions(db), timeout=1.5)
    monkeypatch.setattr(gap_analysis, "run_gap_analysis_for_run", hang)
    with pytest.raises(asyncio.TimeoutError):
        asyncio.run(shut_down_meanwhile())
    assert _analysis_state(db, org, run) == (2, 2, "pending")
    resumed = []

    async def spy(*a, **k):
        resumed.append(k)
        return await real(*a, **k)
    monkeypatch.setattr(gap_analysis, "run_gap_analysis_for_run", spy)
    asyncio.run(extraction.run_pending_extractions(db))
    assert resumed and _analysis_state(db, org, run) == (2, 2, "complete")     # nothing paid twice
