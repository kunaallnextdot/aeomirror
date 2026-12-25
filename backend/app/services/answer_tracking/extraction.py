"""Part B — extraction/analysis.

For each stored answer (`prompt_results` row) we make ONE cheap LLM call that returns a
structured extraction. Mention detection is the LLM's job, NOT substring matching:
substrings produce false positives ("nextdot" in "nextdoor") and miss multi-word /
possessive forms. Brand aliases are supplied to the model as context.

Robustness:
  - Parse defensively (strip fences, tolerate trailing prose), retry ONCE with a stricter
    instruction on unparseable output.
  - On repeated parse failure persist the row with extraction_failed=true and the raw
    output. A failed extraction is NOT a negative result — never record brand_mentioned
    =false for it (that would understate the true mention rate). It is excluded from
    mention-rate denominators downstream.

Citations: prefer the provider's structured citations from Part A when present; use the
LLM-extracted URLs ONLY when the provider returned citations = None (cannot report).
None and [] mean different things and are handled distinctly.

Extraction reads stored raw responses only — it NEVER calls the answer providers, so a
run can be re-analysed cheaply (see reanalyse).
"""
from __future__ import annotations

import asyncio
import json
import logging

from sqlalchemy.orm import Session

from app.config import settings
from app.core import ai_usage, inflight
from app.db.models import (
    _RUN_TERMINAL, EXTRACTION_COMPLETE, EXTRACTION_FAILED, EXTRACTION_PENDING, EXTRACTION_RUNNING,
    Monitor, PromptResult, PromptResultAnalysis, PromptRun, PromptSet, TrackedPrompt,
)

from . import metering
from . import providers as provider_registry

log = logging.getLogger("app.answer_tracking.extraction")

# How long one process may hold a run's analysis. If it is killed, another resumes after this.
_CLAIM_SECONDS = 3600
_SENTIMENTS = ("positive", "neutral", "negative")


# --------------------------- brand context ---------------------------
def brand_context(db: Session, ps: PromptSet) -> dict:
    """Resolve the brand identity for extraction. Brand fields live on the MONITOR (they
    describe the site); the monitor's name/url seed anything unset. Legacy prompt-set brand
    fields are used only as a last-resort fallback for pre-migration sets with no monitor."""
    monitor = db.get(Monitor, ps.monitor_id) if ps and ps.monitor_id else None
    if monitor is not None:
        name = (monitor.brand_name or monitor.name or "").strip()
        domain = (monitor.brand_domain or monitor.normalized_url or "").strip().lower()
        aliases = [a for a in (monitor.brand_aliases or []) if isinstance(a, str) and a.strip()]
        competitors = [c for c in (monitor.competitor_domains or []) if isinstance(c, str) and c.strip()]
    else:   # monitorless legacy set — fall back to whatever was stored on the set
        name = (ps.brand_name or "").strip()
        domain = (ps.brand_domain or "").strip().lower()
        aliases = [a for a in (ps.brand_aliases or []) if isinstance(a, str) and a.strip()]
        competitors = [c for c in (ps.competitor_domains or []) if isinstance(c, str) and c.strip()]
    return {"name": name, "domain": domain, "aliases": aliases, "competitors": competitors}


# --------------------------- prompt + parse ---------------------------
def build_extraction_prompt(brand: dict, prompt_text: str, answer_text: str, *,
                            strict: bool = False) -> str:
    aliases = ", ".join(brand["aliases"]) or "(none)"
    competitors = ", ".join(brand["competitors"]) or "(none provided)"
    excluded = ", ".join(settings.answer_tracking_excluded_entity_names())
    strict_note = (
        "\n\nYOUR PREVIOUS REPLY WAS NOT VALID JSON. Reply with ONLY the JSON object — no "
        "markdown, no code fences, no commentary before or after."
    ) if strict else ""
    return (
        "You analyse an AI assistant's answer to detect whether a specific brand is "
        "mentioned or cited. Judge mentions by meaning, not string matching: do not count "
        "an unrelated word that merely contains the brand as a substring, and DO count "
        "multi-word or possessive forms and the listed aliases.\n\n"
        f"BRAND NAME: {brand['name'] or '(unknown)'}\n"
        f"BRAND DOMAIN: {brand['domain'] or '(unknown)'}\n"
        f"BRAND ALIASES: {aliases}\n"
        f"KNOWN COMPETITOR DOMAINS: {competitors}\n"
        f"NOT COMPETITORS — never list these as competitors (they are AI assistants / search "
        f"engines, not competing brands): {excluded}\n\n"
        f"THE QUESTION ASKED:\n{prompt_text}\n\n"
        f"THE ASSISTANT'S ANSWER:\n{answer_text}\n\n"
        "Distinguish HOW each other brand/product appears:\n"
        "- A 'recommendation' or 'comparison' = the answer puts it forward as a SOLUTION or "
        "option for THIS query (what the asker should use/consider).\n"
        "- An 'example', 'news' or 'other' = it is merely referenced (a case study, an "
        "anecdote, a news subject) and is NOT being recommended as a solution.\n"
        "`recommended_entities` must list ONLY the entities recommended/compared as solutions, "
        "IN THE ORDER they appear in the answer. Never include examples/news there.\n\n"
        "Return a single JSON object with EXACTLY these keys:\n"
        '{"brand_mentioned": true|false, '
        '"mention_context": "the sentence containing the mention" or null, '
        '"sentiment": "positive"|"neutral"|"negative"|null, '
        '"brand_urls_cited": ["https://..."], '
        '"recommended_entities": [{"name": "...", "domain_if_stated": "..."|null}], '
        '"competitors_mentioned": [{"name": "...", "domain_if_stated": "..."|null, '
        '"mention_type": "recommendation"|"comparison"|"example"|"news"|"other"}], '
        '"position": 1-based rank if the answer is a ranked list, else null}\n'
        "Respond with ONLY that JSON object and nothing else." + strict_note
    )


def parse_extraction(text: str | None) -> dict | None:
    """Return the parsed extraction dict, or None when it can't be recovered. Tolerates
    markdown fences and trailing prose by isolating the outermost JSON object."""
    if not text or not text.strip():
        return None
    candidates = []
    s = text.strip()
    first, last = s.find("{"), s.rfind("}")
    if first != -1 and last > first:
        candidates.append(s[first:last + 1])   # outermost braces — defeats fences + prose
    candidates.append(s)
    for cand in candidates:
        try:
            obj = json.loads(cand)
        except Exception:   # noqa: BLE001
            continue
        if isinstance(obj, dict) and "brand_mentioned" in obj:
            return obj
    return None


def _normalize(parsed: dict, brand: dict, result: PromptResult, model: str) -> dict:
    """Build the stored analysis fields from a parsed extraction, merging citations."""
    sentiment = parsed.get("sentiment")
    sentiment = sentiment if sentiment in _SENTIMENTS else None

    position = parsed.get("position")
    try:
        position = int(position) if position is not None else None
    except (TypeError, ValueError):
        position = None

    # competitors: coerce + dedupe within THIS sample (counted once per sample later).
    # mention_type is preserved so aggregation counts ONLY solution-type entities.
    _MENTION_TYPES = ("recommendation", "comparison", "example", "news", "other")
    competitors, seen = [], set()
    for c in (parsed.get("competitors_mentioned") or []):
        if isinstance(c, dict):
            nm = (c.get("name") or "").strip()
            dom = c.get("domain_if_stated")
            mt = c.get("mention_type")
        elif isinstance(c, str):
            nm, dom, mt = c.strip(), None, None
        else:
            continue
        mt = mt if mt in _MENTION_TYPES else None
        key = (nm.lower(), (dom or "").lower())
        if nm and key not in seen:
            seen.add(key)
            competitors.append({"name": nm, "domain_if_stated": (dom or None), "mention_type": mt})

    # recommended_entities: ORDERED solutions (dedupe by name, preserve first-seen order).
    recommended, rseen = [], set()
    for e in (parsed.get("recommended_entities") or []):
        if isinstance(e, dict):
            nm = (e.get("name") or "").strip()
            dom = e.get("domain_if_stated")
        elif isinstance(e, str):
            nm, dom = e.strip(), None
        else:
            continue
        if nm and nm.lower() not in rseen:
            rseen.add(nm.lower())
            recommended.append({"name": nm, "domain_if_stated": (dom or None)})

    # citations: prefer provider structured citations (present => list or []), fall back
    # to LLM-extracted URLs ONLY when the provider cannot report citations (None).
    if result.citations is None:
        urls = [u for u in (parsed.get("brand_urls_cited") or []) if isinstance(u, str) and u]
    else:
        dom = brand["domain"]
        urls = [c.get("url") for c in result.citations
                if isinstance(c, dict) and c.get("url") and dom and dom in c["url"].lower()]

    return {
        "brand_mentioned": bool(parsed.get("brand_mentioned")),
        "mention_context": (parsed.get("mention_context") or None),
        "sentiment": sentiment,
        "brand_urls_cited": urls,
        "competitors_mentioned": competitors,
        "recommended_entities": recommended,
        "position": position,
        "extraction_failed": False,
        "extraction_model": model,
        "raw_output": None,
        "calls": 0,   # filled by caller
    }


def _failed(model: str, raw_output: str | None) -> dict:
    """A failed extraction: NOT a negative result — brand_mentioned stays null."""
    return {
        "brand_mentioned": None, "mention_context": None, "sentiment": None,
        "brand_urls_cited": None, "competitors_mentioned": None, "recommended_entities": None,
        "position": None, "extraction_failed": True, "extraction_model": model,
        "raw_output": raw_output, "calls": 0,
    }


# --------------------------- one extraction ---------------------------
async def extract_one(provider, brand: dict, result: PromptResult, prompt_text: str) -> dict:
    """One LLM extraction with a single retry on unparseable/failed output. Raises only
    ai_usage.LimitReached: not analysed because of a spending limit is not a failed analysis."""
    timeout = settings.answer_tracking_query_timeout_seconds
    model = getattr(provider, "model", settings.answer_tracking_extraction_model_resolved)
    raw_last: str | None = None
    calls = 0
    for attempt in range(2):
        prompt = build_extraction_prompt(brand, prompt_text, result.raw_response or "",
                                         strict=attempt > 0)
        try:
            res = await metering.query(provider, prompt, timeout=timeout)
            calls += 1
        except ai_usage.LimitReached:
            raise
        except Exception:   # noqa: BLE001 — a provider error is an extraction failure, not a negative
            calls += 1
            raw_last = None
            continue
        raw_last = res.text
        parsed = parse_extraction(res.text)
        if parsed is not None:
            rec = _normalize(parsed, brand, result, model)
            rec["calls"] = calls
            return rec
    rec = _failed(model, raw_last)
    rec["calls"] = calls
    return rec


# --------------------------- run orchestration ---------------------------
async def extract_for_run(db: Session, run: PromptRun, *, resume: bool = False,
                          more_to_do: bool = False) -> dict:
    """Analyse every usable answer of a run. Writes prompt_result_analysis rows, adds
    extraction cost to the run, and sets extraction status. Never raises for an individual
    row. Each analysis is saved as soon as it is paid for: with `resume` an interrupted pass
    continues from there, otherwise prior rows are replaced. If a spending limit is reached
    the run goes back to pending, keeping what is done. With `more_to_do` a finished run is
    left running, for the caller to complete."""
    run.extraction_status = EXTRACTION_RUNNING
    db.commit()

    ps = db.get(PromptSet, run.prompt_set_id)
    brand = brand_context(db, ps) if ps else {"name": "", "domain": "", "aliases": [], "competitors": []}
    provider = provider_registry.extraction_provider()

    # Re-analysis safety: drop any prior analyses for this run first.
    prior = db.query(PromptResultAnalysis).filter(PromptResultAnalysis.run_id == run.id)
    if not resume:
        prior.delete(synchronize_session=False)
        db.commit()
    done = {a.result_id for a in prior.all()}

    if provider is None:
        run.extraction_status = EXTRACTION_FAILED
        db.commit()
        log.warning("answer-tracking: extraction skipped (no provider) run=%s", run.id)
        return {"run_id": run.id, "status": EXTRACTION_FAILED, "analyzed": 0, "calls": 0}

    results = db.query(PromptResult).filter(PromptResult.run_id == run.id).all()
    # Only rows with a usable answer body — answer-phase failures have nothing to analyse.
    analyzable = [r for r in results if r.raw_response and not r.error and r.id not in done]
    prompt_texts = {p.id: p.text for p in db.query(TrackedPrompt)
                    .filter(TrackedPrompt.prompt_set_id == run.prompt_set_id).all()}

    sem = asyncio.Semaphore(max(1, settings.answer_tracking_max_concurrency))

    rate = provider_registry.rate_for(settings.answer_tracking_extraction_provider.strip().lower())

    async def _one(r) -> int:
        async with sem:
            rec = await extract_one(provider, brand, r, prompt_texts.get(r.prompt_id, ""))
        # No await below: the tasks share this session, one at a time.
        db.add(PromptResultAnalysis(
            result_id=r.id, run_id=run.id, organization_id=run.organization_id,
            monitor_id=run.monitor_id,
            brand_mentioned=rec["brand_mentioned"], mention_context=rec["mention_context"],
            sentiment=rec["sentiment"], brand_urls_cited=rec["brand_urls_cited"],
            competitors_mentioned=rec["competitors_mentioned"],
            recommended_entities=rec["recommended_entities"], position=rec["position"],
            extraction_failed=rec["extraction_failed"], extraction_model=rec["extraction_model"],
            raw_output=rec["raw_output"],
        ))
        run.estimated_cost_usd = round((run.estimated_cost_usd or 0.0) + rec["calls"] * rate, 6)
        db.commit()
        return rec["calls"]

    with ai_usage.context(run.organization_id, "answer_tracking_analysis"):
        # Let every started call finish before acting on an error: they are paid for.
        out = await asyncio.gather(*[_one(r) for r in analyzable], return_exceptions=True)
    errors = [e for e in out if isinstance(e, BaseException)]
    calls = sum(n for n in out if isinstance(n, int))
    unexpected = next((e for e in errors if not isinstance(e, ai_usage.LimitReached)), None)
    if unexpected is not None:
        raise unexpected
    status = EXTRACTION_PENDING if errors else EXTRACTION_COMPLETE
    if errors or not more_to_do:
        run.extraction_status = status
        db.commit()
    return {"run_id": run.id, "status": status,
            "analyzed": len(done) + len(analyzable) - len(errors), "calls": calls}


async def analyse_run(db: Session, run: PromptRun, *, resume: bool = False) -> dict | None:
    """Both analysis steps of a run: extraction, then gap-to-action for zero-mention prompts.
    None when another process is already on it. If this breaks off, the run goes back to
    pending and a later pass resumes it; if the process is killed, the same happens once the
    claim expires (see run_pending_extractions)."""
    from .gap_analysis import run_gap_analysis_for_run   # lazy: gap_analysis imports from here
    run_id = run.id
    with inflight.single_flight(f"answer-analysis:{run_id}", _CLAIM_SECONDS) as mine:
        if not mine:
            return None
        try:
            result = await extract_for_run(db, run, resume=resume, more_to_do=True)
            gap = {}
            if result["status"] == EXTRACTION_COMPLETE:
                gap = await run_gap_analysis_for_run(db, run, resume=resume)
                # Only now: a run cut off before this is resumed, suggestions included.
                run.extraction_status = EXTRACTION_COMPLETE
                db.commit()
            return {**result, "gap_analyses": gap.get("generated", 0)}
        except asyncio.CancelledError:
            db.rollback()
            db.query(PromptRun).filter(
                PromptRun.id == run_id, PromptRun.extraction_status == EXTRACTION_RUNNING).update(
                {PromptRun.extraction_status: EXTRACTION_PENDING}, synchronize_session=False)
            db.commit()
            raise


async def run_pending_extractions(db: Session, keep_going=None) -> int:
    """Worker stage: analyse every run whose answer phase is terminal but whose extraction
    is still pending, or was cut off by a killed process. Per-run isolation: one failure
    never aborts the rest. Returns the number of runs analysed."""
    # RUNNING rows are either being worked on (their claim is held, so they are skipped) or
    # abandoned.
    due = (db.query(PromptRun.id, PromptRun.organization_id)
           .filter(PromptRun.status.in_(_RUN_TERMINAL), PromptRun.run_mode == "provider_tracking",
                   PromptRun.extraction_status.in_((EXTRACTION_PENDING, EXTRACTION_RUNNING)))
           .order_by(PromptRun.created_at).all())
    done = tried = 0
    over_budget: set[str] = set()
    for run_id, org_id in due:
        if tried >= settings.answer_tracking_extraction_batch_size:
            break
        if keep_going and not keep_going():   # lost the phase lease / shutting down
            break
        # Out of budget: left pending, and analysed once the budget allows.
        if org_id in over_budget:
            continue
        blocked = ai_usage.budget_block(db, org_id)
        if blocked == "global_budget":
            break
        if blocked:
            over_budget.add(org_id)
            continue
        run = db.get(PromptRun, run_id)
        try:
            result = await analyse_run(db, run, resume=True)
            if result is None:
                continue
            if result["status"] == EXTRACTION_PENDING:
                over_budget.add(org_id)
                # An org with too little left for even one call must not use up the batch:
                # it would hold back everyone behind it until the month ends.
                tried += result["calls"] > 0
            else:
                tried += 1
                done += 1
        except Exception:   # noqa: BLE001 — isolate this run
            tried += 1
            log.exception("answer-tracking: extraction failed run=%s", run_id)
            db.rollback()
            db.query(PromptRun).filter(PromptRun.id == run_id).update(
                {PromptRun.extraction_status: EXTRACTION_FAILED}, synchronize_session=False)
            db.commit()
    return done
