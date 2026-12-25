"""Central configuration. All values are environment-overridable.

The defaults are safe for LOCAL DEVELOPMENT only (SQLite, in-memory cache and
rate limiter, private hosts blocked). Production-required values (a real
DATABASE_URL and REDIS_URL) are validated at startup when ENVIRONMENT=production;
missing ones fail fast with a clear error. Secrets are never logged.

See INTEGRATIONS.md (A1 Postgres, A3 Redis, B1 Email) and PHASE_1_*.md.
"""
from __future__ import annotations

import json
from urllib.parse import urlparse

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


# Published first-party API prices in USD per million tokens (web search: per 1,000 searches),
# read from https://platform.claude.com/docs/en/about-claude/pricing on 2026-12-25. Check them
# when changing models. Models whose price depends on prompt length are left out on purpose.
DEFAULT_AI_TOKEN_PRICES: dict[str, dict] = {
    "claude-haiku-4-5": {"input": 1.0, "output": 5.0, "web_search_per_1000": 10.0},
    "claude-sonnet-4-6": {"input": 3.0, "output": 15.0, "web_search_per_1000": 10.0},
    "claude-sonnet-5": {"input": 2.0, "output": 10.0, "web_search_per_1000": 10.0},
    "claude-sonnet-5-6": {"input": 2.0, "output": 10.0, "web_search_per_1000": 10.0},
    "claude-opus-5-6": {"input": 4.0, "output": 20.0, "web_search_per_1000": 10.0},
}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # --- core ---
    app_name: str = "AEOMirror API"
    environment: str = "development"  # development | production | test
    # Source of truth for the database. Safe SQLite default for local dev; set a
    # real postgresql+psycopg:// URL in production (validated below).
    database_url: str = "sqlite:///./aeomirror.db"

    # --- SQLAlchemy pool (used for non-sqlite engines) ---
    db_pool_size: int = 5           # small v1 footprint
    db_max_overflow: int = 5        # burst headroom
    db_pool_timeout: int = 30
    db_pool_recycle: int = 1800     # recycle connections every 30 min
    # Separate pool for the background coordinator (app/db/session.py): tick session,
    # job heartbeats and lease renewals — never shared with API requests.
    db_background_pool_size: int = 2
    db_background_max_overflow: int = 3
    # Separate pool for the AI usage ledger. A caller usually holds a connection already;
    # if the ledger needed a second one from the same pool, busy requests would wait on
    # each other.
    db_ledger_pool_size: int = 1
    db_ledger_max_overflow: int = 2

    # --- fetch limits ---
    fetch_timeout_seconds: int = 12          # total request budget
    fetch_connect_timeout_seconds: int = 5   # connection establishment budget
    fetch_max_bytes: int = 3_000_000         # 3 MB response cap (decoded page body)
    # Hard wall-clock limit for ONE request including its body (httpx's timeouts are
    # per read, so a slow-drip server could otherwise hold a request open forever).
    fetch_total_timeout_seconds: float = 20.0
    fetch_aux_timeout_seconds: float = 8.0   # robots.txt / llms.txt / sitemap.xml probes
    fetch_robots_max_bytes: int = 512_000    # Google itself reads at most 500 KiB of robots.txt
    fetch_sitemap_max_bytes: int = 200_000   # what the sitemap signal inspects
    fetch_max_redirects: int = 5
    user_agent: str = "AEOMirrorBot/1.0 (+https://aeomirror.com/bot)"

    # --- fetch retry (transient failures only; keeps scans fast) ---
    fetch_retry_count: int = 2               # attempts AFTER the first try
    fetch_retry_backoff_base: float = 0.2    # seconds; exponential base
    fetch_retry_backoff_max: float = 2.0     # cap per-attempt sleep

    # --- bulk scan ---
    # A bulk scan takes up to N user-provided URLs (pasted or via CSV/XLSX upload) and
    # scores them all in one background job, producing an aggregate report. Page
    # selection comes from the user (no sitemap discovery). Every URL is still
    # SSRF-validated before fetch; per-URL failures are recorded and excluded.
    bulk_max_urls: int = 50                    # max URLs accepted per bulk scan
    bulk_concurrency: int = 5                  # simultaneous page fetches
    # User-triggered single-page scans running at once per process (POST /v1/scan and
    # reruns). Each uses at most one request-pool connection at a time, so keeping this
    # below the pool size (DB_POOL_SIZE + DB_MAX_OVERFLOW) means scans can never take
    # every connection. Extra requests wait (holding no connection) up to
    # SCAN_QUEUE_TIMEOUT_SECONDS, then get 503 + Retry-After.
    scan_max_concurrency: int = 6
    scan_queue_timeout_seconds: float = 30.0
    bulk_page_timeout_seconds: int = 12        # per-URL wall-clock cap (reuses the fetch budget)
    bulk_total_budget_seconds: int = 600       # whole-job wall-clock budget; finalize partial with truncated=true
    # --- Change attribution (scan snapshots) ---
    snapshot_retention_days: int = 90           # delete snapshots older than this (keeps each active
                                                # monitor's most recent snapshot regardless of age)

    # --- AI crawler access check (runs on single-page + monitor scans, not bulk) ---
    crawler_access_enabled: bool = True         # issue live per-UA GETs to detect robots/WAF blocks
    crawler_access_timeout_seconds: int = 10    # per-request timeout
    crawler_access_concurrency: int = 6         # bounded concurrency for the per-bot requests

    bulk_upload_max_bytes: int = 2_000_000     # hard cap on an uploaded URL-list file (read in bounded
                                               # chunks; zip-container formats like .xlsx can decompress
                                               # far larger, so we never buffer past this)

    # --- security ---
    # Blocks scans of localhost / private IP ranges (SSRF protection).
    # Set True ONLY in tests so a local fixture server can be scanned.
    allow_private_hosts: bool = False
    # Only honor X-Forwarded-For when explicitly behind a trusted proxy.
    trust_proxy: bool = False

    # --- cache ---
    cache_ttl_seconds: int = 86_400          # 24h dedupe for identical URLs
    # redis_url: set in prod to switch from in-memory to shared cache + limiter
    redis_url: str | None = None

    # --- rate limiting (abuse protection on POST /v1/scan) ---
    # NOT a billing limit — scanning requires an account and is metered by scan-job
    # quota (see entitlements). This is a modest per-IP ceiling purely to blunt abuse
    # (bursts / scripted hammering). Also reused by login/contact limiters.
    free_scans_per_window: int = 20
    rate_limit_window_seconds: int = 3600    # per rolling hour, per IP

    # --- CORS ---
    cors_origins: str = "http://localhost:5173,http://localhost:3000"

    # --- observability / ops ---
    log_level: str = "INFO"                   # DEBUG | INFO | WARNING | ERROR
    # Protects the /debug/* admin endpoints. If unset, they are reachable only in
    # non-production; in production a token is required.
    admin_token: str | None = None
    # Emit HSTS header (only when the app is served over HTTPS behind a proxy).
    enable_hsts: bool = False
    # Optional error tracking (Sentry). Left unset -> disabled.
    sentry_dsn: str | None = None
    sentry_traces_sample_rate: float = 0.0
    # Interactive API docs (/docs, /redoc). Disabled in production by default so the
    # schema isn't publicly browsable; override with expose_docs=True if desired.
    expose_docs: bool = False

    # --- email (lead welcome + auth) ---
    # Transport resolution: the Resend HTTPS API is PRIMARY when RESEND_API_KEY is set (it
    # works on hosts that block outbound SMTP, e.g. Render); otherwise Gmail SMTP (block
    # below). EMAIL_FROM, when set, is the From header verbatim — REQUIRED for Resend, and it
    # must be an address on a Resend-verified domain; otherwise From is composed from
    # EMAIL_FROM_NAME + the Gmail user.
    resend_api_key: str | None = None        # Resend API key — enables the HTTPS transport
    email_from: str | None = None            # e.g. "AEOMirror <hi@aeomirror.com>"
    email_from_name: str = "AEOMirror"       # display name used when EMAIL_FROM is unset
    app_base_url: str = "http://localhost:5173"
    # API's own public base URL — used for links the API itself serves (the digest
    # unsubscribe confirmation page), distinct from the frontend app_base_url.
    api_base_url: str = "http://localhost:8000"
    # Weekly digest email backend: "smtp" | "console". When unset, defaults to console
    # outside production so local dev logs the rendered email instead of sending, and to
    # smtp in production. Scopes ONLY the digest + preflight.
    email_backend: str | None = None
    # Weekly digest send window (fixed UTC — per-org timezone is out of scope). 0 = Monday.
    digest_send_weekday: int = 0
    digest_send_hour_utc: int = 13

    # --- email transport: Gmail SMTP (Contact & Support) ---
    # Credentials come ONLY from the environment (never hardcoded). Use a Gmail
    # App Password (not the account password). Same architecture as The Doc Mirror.
    gmail_user: str | None = None            # the authenticated Gmail address
    gmail_app_password: str | None = None    # 16-char Gmail App Password
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 587                     # STARTTLS
    smtp_timeout_seconds: int = 15
    # Mailbox that receives contact-form notifications (defaults to gmail_user).
    contact_email: str | None = None

    # --- contact form abuse protection ---
    contact_max_per_window: int = 5          # submissions per window, per IP
    contact_rate_window_seconds: int = 3600  # rolling hour
    contact_message_min_len: int = 20
    contact_message_max_len: int = 5000

    # --- AI features (Anthropic) — server-side ONLY ---
    # Powers (A) the AI-written narrative on PAID reports and (B) the Pro-only AI
    # content-quality insights. The key comes ONLY from the environment; it is never
    # logged and never sent to the frontend. When unset, `ai_enabled` is False and both
    # features fall back to the deterministic rule-based path (no behaviour change).
    anthropic_api_key: str | None = None
    ai_model: str = "claude-haiku-4-5-20251001"   # fast, low-cost; overridable via env
    ai_max_tokens: int = 1500
    ai_timeout_seconds: int = 30
    # Cost + abuse guardrails for the AI narrative (now available on ALL plans):
    ai_free_monthly_narratives: int = 2     # per-org AI narratives / calendar month (Free tier)
    ai_global_daily_calls: int = 500        # hard ceiling on AI narrative calls / day, all orgs
    # Spending limits (app/core/ai_usage.py), per calendar month in UTC. "off" = no limit;
    # blank = the default. While one is on, a call whose price is unknown is refused rather
    # than counted as free.
    ai_monthly_spend_limit_usd: float | None = 100.0      # whole platform
    ai_org_monthly_spend_limit_usd: float | None = 5.0    # each organization
    # USD per MILLION tokens, by exact model name, e.g.
    # {"model-name": {"input": 1.0, "output": 5.0, "web_search_per_1000": 10}}
    # Added to (and overriding) DEFAULT_AI_TOKEN_PRICES above. Any other model is unpriced.
    ai_token_prices_json: str = ""
    # Direct Claude calls per org per day, all features except Answer Tracking (which has a
    # monthly run quota). An abuse ceiling that works without prices.
    ai_org_daily_call_limit: int = 500
    # After a failed report narrative, wait this long before paying for another attempt.
    ai_failure_cooldown_seconds: int = 600
    ai_require_verified_email_for_free: bool = True  # Free tier needs a verified email
    # Hard overall wall-clock budget for the interactive "Analyze content" endpoint
    # (page re-fetch + AI analysis). Past this the request returns 504 instead of
    # running long enough for an upstream proxy to sever the connection. Sized to fit
    # a normal fetch (well under fetch_timeout_seconds) plus ONE successful AI attempt
    # at content_insight_ai_timeout_seconds, with headroom under Render's proxy limit
    # (not configured in render.yaml — assumed ~100s, the commonly documented Render
    # default for a web service; this stays comfortably under that). A genuine retry
    # (transient network/5xx, not "the model is just generating a lot of tokens") may
    # still exceed this budget and return an honest 504 rather than holding the
    # connection open indefinitely — see content_insight_ai_timeout_seconds below for
    # why raising this alone, without also raising the per-attempt timeout, would not
    # have fixed the actual failure.
    content_insight_budget_seconds: int = 75
    # Per-attempt AI timeout for the INTERACTIVE content-insight path only. Shorter than
    # ai_timeout_seconds (which the report-narrative path keeps) so any threadpool call
    # orphaned by a budget timeout self-terminates quickly instead of burning tokens
    # after we've returned 504.
    #
    # MEASURED root cause of the post-max_tokens-fix production timeout: raising
    # content_insight_ai_max_tokens (1500 -> 3000, see below) fixed truncation but also
    # means the model legitimately generates more output — and generating more output
    # takes proportionally longer wall-clock time. A real, instrumented reproduction
    # against a genuinely content-rich production page measured ai.complete() at
    # 19.19s against the OLD 20s timeout — a ~0.8s margin, so any normal production
    # network/latency variance (Render vs. localhost) tips this over,
    # triggering a retry that then ALSO runs into the same inherent generation time and
    # times out again, burning ~41s before the endpoint's own budget above gives up.
    # This was never a fetch/network/retry problem — it's that content_insight_ai_max_tokens
    # went up without content_insight_ai_timeout_seconds going up to match. Sized to
    # ~2.3x the measured 19.19s for real headroom on a single (non-retried) attempt.
    content_insight_ai_timeout_seconds: int = 45
    # Content Insights' own JSON shape (tone + clarity + structure, each with its own
    # fixes/implementation, plus suggestions and a rewrite example) is genuinely larger
    # than the report-narrative prompt ai_max_tokens (1500) was sized for. Observed in
    # production: a real, content-rich page's response regularly needs ~1600-2000+
    # output tokens; at 1500 the model's response gets cut off mid-JSON, which then
    # (correctly) fails to parse and surfaces as a 503 "AI analysis is temporarily
    # unavailable." — a real bug, not a transient failure. Sized with headroom rather
    # than raising the shared ai_max_tokens (which would also raise cost/latency on the
    # unrelated report-narrative path).
    content_insight_ai_max_tokens: int = 3000

    # --- AI Answer Tracking (Part A) ---
    # Measures whether AI assistants mention/cite a brand. All values are env-overridable;
    # NOTHING here is hardcoded in the execution path. These are OPERATIONAL limits only —
    # NOT plan/tier gating (that business decision is deferred; see the summary).
    answer_tracking_max_prompts: int = 10          # hard cap on prompts per set (service layer)
    answer_tracking_runs_per_prompt: int = 2       # base samples per prompt x provider
    # Run-level competitive leaderboard: an entity must be recommended in at least this many
    # prompt x provider samples to appear (below this is noise, not a competitor). The tracked
    # brand is always shown regardless, so the user sees their own rank.
    answer_tracking_leaderboard_min_appearances: int = 2
    answer_tracking_adaptive_third_run: bool = True  # one extra run when base runs disagree on mention
    # Scheduling cadence: weekly (7d) | biweekly (14d) | monthly (30d). "biweekly" means
    # EVERY 14 DAYS from the prompt set's first run — NOT twice per week.
    answer_tracking_frequency: str = "biweekly"
    answer_tracking_max_concurrency: int = 5       # simultaneous provider calls per run
    answer_tracking_query_timeout_seconds: int = 60  # per-call wall-clock cap
    answer_tracking_min_run_interval_hours: int = 72  # dedupe: min gap between runs of one set
    answer_tracking_monthly_run_limit: int = 8     # per-org runs / calendar month (config only, NOT a plan tier)
    # Plan gating on top of the limit above: scheduled runs and re-analysis are Pro only.
    free_monthly_answer_tracking_runs: int = 1     # manual runs / calendar month (Free)
    free_answer_tracking_max_prompts: int = 5      # active prompts in one Free run
    answer_tracking_monthly_reanalysis_limit: int = 8   # per-org re-analyses / calendar month
    # A run still pending/running after this long is treated as crashed. Until then it blocks
    # a second run of the same prompt set.
    answer_tracking_inflight_timeout_minutes: int = 60
    # Per scheduler pass, so tracking can't hold up scans and crawls for long.
    answer_tracking_scheduled_batch_size: int = 3
    answer_tracking_extraction_batch_size: int = 5
    # After a scheduled run (even a failed one), wait this long before scheduling another.
    answer_tracking_schedule_retry_hours: int = 24
    # Billed searches Claude may make for one answer. 0 = no cap.
    answer_tracking_anthropic_max_searches: int = 5
    answer_tracking_enable_search: bool = True      # record search_enabled per result from this
    # Providers enabled for a run (comma-separated). A provider listed here but missing its
    # API key or model is logged at WARNING and skipped — never crashes, never silently runs
    # with fewer providers than expected.
    answer_tracking_providers: str = "anthropic,openai"
    # Exact model strings come from env ONLY (never a floating alias like "latest"). Empty =>
    # that provider is skipped (with a warning), so historical results stay interpretable.
    answer_tracking_model_anthropic: str = ""
    answer_tracking_model_openai: str = ""
    answer_tracking_model_perplexity: str = ""
    answer_tracking_model_gemini: str = ""
    # Per-provider flat estimated USD per call, used for the pre-run estimate and the
    # stored estimated_cost_usd. Placeholder defaults — tune against real provider billing.
    answer_tracking_rate_anthropic_usd: float = 0.010
    answer_tracking_rate_openai_usd: float = 0.010
    answer_tracking_rate_perplexity_usd: float = 0.010
    answer_tracking_rate_gemini_usd: float = 0.010
    # Higher per-call rate when the answer call runs with SERVER-SIDE WEB SEARCH enabled
    # (Anthropic bills ~$10/1k searches, OpenAI similarly, plus more result tokens). Used for
    # answer calls only when search is on; extraction always uses the base rate above.
    answer_tracking_search_rate_anthropic_usd: float = 0.020
    answer_tracking_search_rate_openai_usd: float = 0.020
    answer_tracking_search_rate_perplexity_usd: float = 0.015
    answer_tracking_search_rate_gemini_usd: float = 0.020
    # Anthropic web-search tool version. Default is the basic/direct tool (widest model
    # support incl. Haiku); set web_search_20260209/_20260318 for 4.6+ models with dynamic
    # filtering. Verified against docs.claude.com (web-search-tool).
    answer_tracking_anthropic_search_tool: str = "web_search_20250305"
    # Provider API keys — BACKEND-ONLY secrets. Never prefix VITE_ (that would ship them to
    # the browser). anthropic_api_key is defined above (shared with the AI narrative path).
    openai_api_key: str | None = None
    perplexity_api_key: str | None = None
    gemini_api_key: str | None = None
    # Part B — extraction/analysis. One cheap LLM call per stored answer to produce the
    # structured extraction. Provider is a NAME (not a model string); the model comes from
    # env, and when unset falls back to the existing cheap AI model (ai_model) so nothing is
    # hardcoded here and extraction works out of the box wherever ai_model is configured.
    answer_tracking_extraction_provider: str = "anthropic"
    answer_tracking_extraction_model: str = ""      # empty => resolves to ai_model (see property)
    # Gap-to-action analysis (Part B): ONE cheap LLM call per zero-mention prompt per run
    # (never per sample), grounded in the site's own scan findings. Uses the extraction
    # provider; model resolves to ANSWER_TRACKING_GAP_ANALYSIS_MODEL, else the extraction model.
    answer_tracking_gap_analysis_enabled: bool = True
    answer_tracking_gap_analysis_model: str = ""    # empty => resolves to the extraction model
    # Entities excluded from COMPETITOR aggregation (the AI assistants / search engines the
    # tracked prompts name explicitly, which the extractor otherwise mis-classifies as
    # competing brands). Applied at aggregation time only — raw extractions stay intact and
    # this list can change without re-running extraction. Never affects brand detection.
    answer_tracking_excluded_entities: str = (
        "ChatGPT,OpenAI,Claude,Anthropic,Gemini,Google,Bard,Perplexity,Copilot,Bing,"
        "Grok,DeepSeek,Meta AI"
    )

    # --- AEO Answer Simulator ---
    # A deterministic evidence-retrieval + answerability engine built entirely from a
    # site's own already-scanned content (see services/answer_simulator/). Makes ZERO
    # external provider calls by default. The optional LLM step below is a SEPARATE,
    # explicit opt-in — disabled by default so the core product costs $0 to run.
    answer_simulator_enabled: bool = False           # master switch for the optional LLM step
    answer_simulator_provider: str = "local"         # "local" (Ollama-compatible) | "anthropic" | "none"
    answer_simulator_base_url: str = "http://localhost:11434"   # local provider only
    answer_simulator_model: str = "llama3.2"                    # local provider only
    answer_simulator_timeout_seconds: int = 30
    answer_simulator_max_evidence_units: int = 8     # top-K evidence units surfaced per question
    # How long the assembled knowledge index (evidence units + BM25 corpus stats) is
    # cached across requests for one monitor (Redis-or-in-memory, see
    # services/answer_simulator/batch.py::_get_or_build_index) — avoids rebuilding it
    # per question. Keyed by the monitor's latest_scan_id, which naturally busts the
    # cache on a rescan.
    answer_simulator_index_cache_ttl_seconds: int = 600

    # --- Phase 9: billing + subscriptions ---
    # Master switch for plan enforcement. When False (e.g. tests), every org has
    # full access regardless of plan — subscriptions/payments still work, only the
    # gating is bypassed. Production/dev default is True.
    billing_enforced: bool = True
    payment_provider: str = "stripe"            # stripe | razorpay | paddle (future)
    stripe_secret_key: str | None = None
    stripe_webhook_secret: str | None = None    # signs incoming webhooks
    stripe_price_pro: str | None = None         # Stripe price id for the Pro plan
    billing_currency: str = "usd"
    # After a renewal payment fails, keep Pro this long while the provider retries the card.
    billing_grace_period_days: int = Field(default=7, ge=0)
    pro_price_cents: int = 2900                 # $29 / month
    report_price_cents: int = 900               # $9 one-time full report
    # Plan limits. A "scan job" is one user-initiated scan (single-page today; a
    # bulk-50 scan counts as one job too). Scans executed automatically by monitors do
    # NOT consume scan-job quota (only the API path meters them). Scans + comparisons
    # are per calendar month; monitors is a concurrent cap. Pro is metered too (15
    # scan jobs / month), NOT unlimited. The per-IP abuse limiter above is separate.
    free_monthly_scan_jobs: int = 1     # Free: one scan job per calendar month
    pro_monthly_scan_jobs: int = 15     # Pro: 15 scan jobs per calendar month
    free_history_limit: int = 10        # how many recent scans stay visible (Free)
    free_monitor_limit: int = 1         # concurrent monitors a Free org may have
    pro_monitor_limit: int = 10         # concurrent monitors a Pro org may have
    free_monthly_compares: int = 1      # scan comparisons per calendar month (Free)
    free_share_limit: int = 3           # concurrent active public share links a Free org may have (Pro: unlimited)

    # --- Public report share links ---
    # Shareable read-only report links (/r/<token>). Token is opaque; only its sha256
    # hash is stored. Links expire after this TTL and can be revoked. The public read
    # path is rate-limited per IP and never regenerates the report or its AI narrative.
    report_share_ttl_seconds: int = 7_776_000   # 90 days (agency → client sharing horizon)
    public_report_include_ai: bool = True       # include the (stripped) persisted AI narrative in public payloads
    public_report_max_per_window: int = 30      # per-IP reads allowed per window (anti-scraping)
    public_report_rate_window_seconds: int = 60

    @property
    def ai_token_prices(self) -> dict[str, dict]:
        """Default prices plus AI_TOKEN_PRICES_JSON. Validated at startup (_validate_ai_prices)."""
        own = json.loads(self.ai_token_prices_json) if self.ai_token_prices_json.strip() else {}
        return {**DEFAULT_AI_TOKEN_PRICES, **own}

    @field_validator("ai_monthly_spend_limit_usd", "ai_org_monthly_spend_limit_usd", mode="before")
    @classmethod
    def _parse_spend_limit(cls, value, info):
        """Blank keeps the default, so an empty variable can't silently remove a limit."""
        if isinstance(value, str):
            value = value.strip().lower()
            if value == "off":
                return None
            if not value:
                return cls.model_fields[info.field_name].default
        if value is not None and not 0 <= float(value) < float("inf"):
            raise ValueError('must be a number of USD, 0 or more, or "off"')
        return value

    @model_validator(mode="after")
    def _validate_ai_prices(self) -> "Settings":
        """A typo here would quietly disable cost limits, so refuse to start instead."""
        try:
            prices = self.ai_token_prices
            ok = isinstance(prices, dict) and all(
                isinstance(p, dict) and {"input", "output"} <= set(p) <= {"input", "output", "web_search_per_1000"}
                and all(isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0 for v in p.values())
                and p["input"] > 0 and p["output"] > 0      # zero would mean "free"
                for p in prices.values())
        except (ValueError, TypeError):
            ok = False
        if not ok:
            raise ValueError('AI_TOKEN_PRICES_JSON must look like {"model": {"input": 1.0, "output": 5.0, '
                             '"web_search_per_1000": 10}} with USD per million tokens, above zero.')
        return self

    @property
    def stripe_configured(self) -> bool:
        return bool(self.stripe_secret_key)

    # --- Google Analytics 4 integration (P0: AI referral traffic) ---
    # Server-side OAuth 2.0 (authorization-code flow) client registered in Google Cloud
    # Console. Unset (the default) => the integration is fully disabled: /connect
    # returns 503 rather than attempting a broken OAuth redirect. See
    # app/services/integrations/google_analytics.py and GOOGLE_ANALYTICS_SETUP.md.
    google_oauth_client_id: str = ""
    google_oauth_client_secret: str = ""
    # Must exactly match a redirect URI registered on the OAuth client in Google Cloud
    # Console (Google rejects any mismatch). Points at THIS backend's callback route,
    # not the frontend.
    google_oauth_redirect_uri: str = ""

    @field_validator("google_oauth_client_id", "google_oauth_client_secret",
                     "google_oauth_redirect_uri", mode="before")
    @classmethod
    def _strip_ga4_oauth_values(cls, v):
        """Pasting a Client ID/Secret/redirect URI from the Cloud Console or a
        dashboard's env-var field very commonly carries a trailing newline or space
        (a one-character paste artifact, invisible in most UIs). Google's redirect_uri
        check is an exact byte-for-byte string match, so an untrimmed value would
        silently fail with a confusing downstream error rather than an obvious
        "redirect_uri_mismatch" — this strips it at the one place every one of these
        three values is read from, rather than at each call site."""
        return v.strip() if isinstance(v, str) else v
    # Fernet key (urlsafe-base64, 32 raw bytes) encrypting the ONE secret this
    # integration persists: the connected account's refresh token. Generate via
    # `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`.
    # Validated at startup (see _validate_production below) whenever the GA4 client
    # id/secret are configured, so a misconfigured key fails at deploy time, not on
    # the first real sync. A per-process random key is NEVER generated for this value
    # (unlike jwt_secret) — tokens encrypted under a throwaway key become permanently
    # undecryptable the moment the process restarts.
    token_encryption_key: str = ""
    # How many trailing days of daily aggregates a sync fetches per run. Re-fetching a
    # short trailing window (not just "yesterday") absorbs GA4's own data-freshness lag
    # (same-day data can still be revised) via the idempotent upsert in Ga4TrafficSnapshot.
    ga4_sync_lookback_days: int = 7
    # First sync after connecting pulls this much history once.
    ga4_initial_sync_lookback_days: int = 30
    ga4_sync_interval_hours: int = 24
    ga4_api_timeout_seconds: int = 20
    # How long an OAuth `state` value is valid before /callback rejects it as expired
    # (also rejects it outright if already consumed — single-use either way).
    oauth_state_ttl_seconds: int = 600

    @property
    def ga4_integration_enabled(self) -> bool:
        """False (not just 'misconfigured') hides the feature entirely rather than
        exposing a connect button that would fail immediately."""
        return bool(self.google_oauth_client_id and self.google_oauth_client_secret
                    and self.google_oauth_redirect_uri)

    # --- First-party website analytics (AI Business Impact) ---
    # Public ingestion endpoint (tracker.js -> POST /t/collect). GA4-independent: works
    # for every org regardless of whether they've connected Google Analytics. See
    # app/api/routes_tracking.py and app/services/analytics/.
    tracking_max_events_per_batch: int = 25
    tracking_max_events_per_window: int = 120   # per (site_id, ip_hash) rate-limit budget
    tracking_rate_window_seconds: int = 60
    # A session with no new pageview/event for this long is considered ended; the next
    # event from the same visitor starts a NEW session (and may re-attribute source).
    analytics_session_timeout_minutes: int = 30
    # How long raw pageview/session rows are kept before periodic purge (mirrors the
    # existing snapshot_retention_days pattern) — conversions are never auto-purged.
    analytics_raw_retention_days: int = 180

    # --- URL Intelligence Engine + AI Expert Analysis (large-site crawling) ---
    # Per-crawl-job URL cap by plan. Free is a small sample; Pro reaches the system's
    # own absolute safety ceiling — NOT literally unlimited (never assume a paid plan
    # means unlimited spend/load; see url_crawl_ai_daily_cap below).
    url_crawl_free_max_urls: int = 100
    url_crawl_max_urls_ceiling: int = 100_000
    # Bounded concurrency for the crawl-phase page fetches (separate from bulk_concurrency
    # — a crawl job can run far longer / far larger than a bulk scan).
    url_crawl_concurrency: int = 8
    # Each worker tick processes at most ONE bounded chunk of a crawl job, then
    # re-enqueues a continuation job if more work remains — this is what makes a
    # 100k-URL crawl resumable/checkpointed instead of needing one giant unbounded task.
    url_crawl_discovery_batch_size: int = 300   # sitemap/internal-link URLs discovered per chunk
    url_crawl_fetch_batch_size: int = 20        # pages fetched + evidence-extracted per chunk
    url_crawl_analyze_batch_size: int = 6       # AI template analyses per chunk
    url_crawl_max_depth: int = 4                # internal-link discovery depth cap from the seed
    # AI Expert Analysis Engine (Phase 5/6): reuses app.core.ai.complete_with_usage.
    # Representative-template analysis only (Phase 6) — never one AI call per URL.
    url_intel_ai_max_tokens: int = 1400
    url_intel_ai_timeout_seconds: int = 30
    # Global per-day ceiling on URL-intelligence AI calls, ALL orgs combined — mirrors
    # ai_global_daily_calls. Once hit, remaining template analyses are skipped (not
    # queued/retried) for the rest of the day; the crawl itself still completes with
    # deterministic-only evidence for the skipped templates.
    url_crawl_ai_daily_cap: int = 300
    # One org's share of that ceiling, so a single large crawl can't use up everyone's.
    url_crawl_ai_org_daily_cap: int = 150
    # A template's AI analysis is reused (not re-run) while its content fingerprint is
    # unchanged and the existing finding is within this freshness window.
    url_crawl_ai_cache_days: int = 14

    # --- Phase 8: admin platform ---
    # Comma-separated emails auto-granted platform-admin access (in addition to any
    # user with is_platform_admin=True). Lets you bootstrap the first admin.
    admin_emails: str = ""

    # --- Phase 7: monitoring + scheduler ---
    # In-process background worker that runs due scheduled scans. Disabled in
    # tests (which drive the scheduler directly for determinism) and can be turned
    # off to run scans from a separate worker process instead (future scaling).
    scheduler_enabled: bool = True
    scheduler_interval_seconds: int = 30      # how often the worker ticks
    # Pause between passes while the job queue still has work (a full batch was just run).
    # Short, but not zero: jobs share the web process with the API.
    scheduler_backlog_interval_seconds: int = 5
    scheduler_batch_size: int = 5             # max jobs drained per tick
    monitor_job_max_attempts: int = 3         # retries for a failed scan job
    monitor_job_retry_backoff_seconds: int = 120
    # Job liveness: the worker refreshes a running job's heartbeat this often, and a
    # running job whose heartbeat is older than the lease is treated as abandoned.
    job_heartbeat_seconds: int = 30
    job_lease_seconds: int = 300
    # Wall-clock cap on one job (bulk scans already stop at bulk_total_budget_seconds).
    # A job past it is cancelled at its next await and retried through fail_job.
    job_timeout_seconds: int = 900
    # Single-coordinator leader election (app/monitoring/leader.py). Every API process
    # is a candidate; only the lease holder runs scheduler ticks. A crashed leader is
    # replaced once its lease expires; a clean shutdown releases it immediately.
    scheduler_leader_lease_seconds: int = 60
    scheduler_leader_renew_seconds: int = 15
    # How long app shutdown waits for the current job before giving up on it (it is
    # then recovered from its stale heartbeat). Keep below uvicorn's graceful timeout.
    scheduler_shutdown_grace_seconds: int = 15
    # Alert thresholds (overall + per-category score drops).
    alert_score_drop_warning: int = 8
    alert_score_drop_critical: int = 15
    alert_category_regression: int = 15       # per-category drop that alerts
    alert_critical_score: int = 25            # a signal at/below this is "critical"
    # Critical-alert email de-duplication (root-cause fix for repeated alert emails).
    # Within this window we do NOT re-email the same monitor+alert-type+recipient — this
    # absorbs alert flapping and worker-restart re-scans. A genuinely new alert type, or
    # the same type after the window elapses, still emails.
    critical_alert_cooldown_seconds: int = 86_400          # 24h
    # Safety net (NOT the primary mechanism): cap critical-alert email sends per org / 24h.
    critical_alert_max_per_org_per_day: int = 5

    # --- Phase 5: authentication ---
    # HS256 signing secret for JWT access tokens. A safe random dev default is
    # generated per-process; production MUST set a stable, secret value (validated
    # below) so tokens survive restarts and can't be forged.
    jwt_secret: str = ""
    jwt_algorithm: str = "HS256"
    access_token_ttl_seconds: int = 900            # 15 min access token
    refresh_token_ttl_seconds: int = 604_800       # 7 days (normal login)
    refresh_token_remember_seconds: int = 2_592_000  # 30 days ("remember me")
    verify_token_ttl_seconds: int = 86_400         # 24h email-verification link
    reset_token_ttl_seconds: int = 3_600           # 1h password-reset link
    invite_token_ttl_seconds: int = 604_800        # 7 days invitation link
    # Refresh-token cookie. Secure=True in production (HTTPS only). SameSite=strict
    # blocks cross-site sends, which (with Bearer-auth mutations) covers CSRF.
    auth_cookie_name: str = "aeomirror_refresh"
    auth_cookie_secure: bool = False               # forced True in production below
    auth_cookie_samesite: str = "strict"           # strict | lax | none
    auth_cookie_domain: str | None = None
    # Login abuse protection (per email+IP, separate from the scan limiter).
    login_max_attempts: int = 8
    login_window_seconds: int = 900                # 15 min lockout window

    def cors_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    def admin_email_list(self) -> list[str]:
        return [e.strip().lower() for e in self.admin_emails.split(",") if e.strip()]

    def answer_tracking_provider_list(self) -> list[str]:
        """Enabled answer-tracking providers, normalized (lowercased, de-blanked)."""
        return [p.strip().lower() for p in self.answer_tracking_providers.split(",") if p.strip()]

    def answer_tracking_excluded_entity_names(self) -> list[str]:
        """The excluded-entity display names, de-blanked (order preserved for prompts)."""
        return [e.strip() for e in self.answer_tracking_excluded_entities.split(",") if e.strip()]

    def answer_tracking_excluded_entity_set(self) -> set[str]:
        """Excluded entities normalized to lowercase for matching at aggregation time."""
        return {e.lower() for e in self.answer_tracking_excluded_entity_names()}

    @property
    def answer_tracking_frequency_days(self) -> int:
        """Cadence in days. biweekly == every 14 days (NOT twice a week)."""
        return {"weekly": 7, "biweekly": 14, "monthly": 30}.get(
            self.answer_tracking_frequency.strip().lower(), 14)

    @property
    def answer_tracking_extraction_model_resolved(self) -> str:
        """Exact extraction model: ANSWER_TRACKING_EXTRACTION_MODEL if set, else the
        existing cheap ai_model. Never a hardcoded-here literal."""
        return (self.answer_tracking_extraction_model or "").strip() or self.ai_model

    @property
    def answer_tracking_gap_analysis_model_resolved(self) -> str:
        """Gap-analysis model: ANSWER_TRACKING_GAP_ANALYSIS_MODEL if set, else the
        extraction model (which itself falls back to ai_model)."""
        return (self.answer_tracking_gap_analysis_model or "").strip() \
            or self.answer_tracking_extraction_model_resolved

    @property
    def is_production(self) -> bool:
        return self.environment.strip().lower() == "production"

    @property
    def uses_sqlite(self) -> bool:
        return self.database_url.startswith("sqlite")

    @property
    def email_enabled(self) -> bool:
        """True when outbound email can send — via the Resend HTTPS API (RESEND_API_KEY set)
        OR Gmail SMTP (Gmail user + app password set)."""
        return self.resend_configured or self.smtp_configured

    @property
    def digest_email_backend(self) -> str:
        """Resolved digest email backend: an explicit EMAIL_BACKEND wins, else 'console'
        outside production (logs to stdout), 'smtp' in production."""
        if self.email_backend in ("smtp", "console"):
            return self.email_backend
        return "smtp" if self.is_production else "console"

    @property
    def ai_enabled(self) -> bool:
        """True when an Anthropic key is configured. Both AI features check this and
        degrade to the rule-based path when it is False."""
        return bool(self.anthropic_api_key)

    @property
    def resend_configured(self) -> bool:
        """True when the Resend HTTPS transport can send (API key present)."""
        return bool(self.resend_api_key)

    @property
    def smtp_configured(self) -> bool:
        """True when Gmail SMTP can send (Contact & Support emails)."""
        return bool(self.gmail_user and self.gmail_app_password)

    @property
    def smtp_from(self) -> str | None:
        """From address for SMTP mail: EMAIL_FROM if set (honoured verbatim), else a
        display-named address 'EMAIL_FROM_NAME <gmail_user>'. None when neither is available."""
        if self.email_from:
            return self.email_from
        if self.gmail_user:
            return f"{self.email_from_name} <{self.gmail_user}>"
        return None

    @property
    def contact_recipient(self) -> str | None:
        """Where contact-form notifications land: CONTACT_EMAIL, else the Gmail user."""
        return self.contact_email or self.gmail_user

    @model_validator(mode="after")
    def _validate_production(self) -> "Settings":
        """Fail fast in production if the shared infra is not configured.
        Never include secret values in the message."""
        if self.is_production:
            missing: list[str] = []
            if self.uses_sqlite:
                missing.append("DATABASE_URL (must be a non-SQLite URL in production)")
            if not self.redis_url:
                missing.append("REDIS_URL (required for shared cache + rate limiting)")
            if not self.jwt_secret:
                missing.append("JWT_SECRET (required to sign auth tokens)")
            # Baked into every AI Business Impact tracker.js/collect URL and the
            # digest-unsubscribe link (see routes_tracking.py) — a forgotten override
            # here previously shipped "http://localhost:8000" straight into every
            # customer's production install snippet.
            if "localhost" in self.api_base_url or "127.0.0.1" in self.api_base_url:
                missing.append("API_BASE_URL (still the localhost dev default — set the real public API URL)")
            elif not self.api_base_url.startswith("https://"):
                missing.append("API_BASE_URL (must be HTTPS in production)")
            # The refresh-token cookie (_set_refresh_cookie in routes_auth.py) is set
            # by the API and read back by a fetch() from the FRONTEND's own origin —
            # whenever that frontend is hosted on a different registrable domain than
            # the API (e.g. a Vercel app calling a Render API, this app's actual
            # topology), that is a cross-SITE request. A SameSite=strict/lax cookie is
            # never attached to a cross-site request, by browsers' own rules — no CORS
            # setting can override that. The silent result: every user's session
            # "refresh" on page load fails every single time, logging them out on any
            # hard refresh, even though their session is perfectly valid server-side.
            app_host = (urlparse(self.app_base_url).hostname or "").lower()
            api_host = (urlparse(self.api_base_url).hostname or "").lower()
            def _registrable(host: str) -> str:
                parts = host.split(".")
                return ".".join(parts[-2:]) if len(parts) >= 2 else host
            if (app_host and api_host and _registrable(app_host) != _registrable(api_host)
                    and self.auth_cookie_samesite.lower() != "none"):
                missing.append(
                    f"AUTH_COOKIE_SAMESITE (must be 'none' — the frontend ({app_host}) "
                    f"and API ({api_host}) are on different domains, so a stricter "
                    "SameSite value silently breaks session refresh on every page load)"
                )
            if missing:
                raise ValueError(
                    "Invalid production configuration. Set: " + "; ".join(missing)
                )
            # Never ship insecure auth cookies over HTTP in production.
            self.auth_cookie_secure = True
        # GA4 is opt-in (ga4_integration_enabled requires client id/secret/redirect to
        # all be set) — but the moment it IS enabled, the encryption key is mandatory
        # and must actually be a valid Fernet key, in every environment (not just
        # production): a connection created under an invalid key would be unrecoverable
        # garbage the instant anything touches it. Fail at startup, not on first use.
        if self.ga4_integration_enabled:
            if not self.token_encryption_key:
                raise ValueError(
                    "GA4 integration is configured (GOOGLE_OAUTH_CLIENT_ID/SECRET/"
                    "REDIRECT_URI set) but TOKEN_ENCRYPTION_KEY is missing. Generate one: "
                    'python -c "from cryptography.fernet import Fernet; '
                    'print(Fernet.generate_key().decode())"'
                )
            from cryptography.fernet import Fernet
            try:
                Fernet(self.token_encryption_key.encode())
            except Exception as exc:
                raise ValueError(
                    "TOKEN_ENCRYPTION_KEY is not a valid Fernet key."
                ) from exc
        # The leader must renew well inside its lease, or a healthy leader would lose
        # leadership between renewals and two coordinators could overlap.
        if not (0 < 2 * self.scheduler_leader_renew_seconds < self.scheduler_leader_lease_seconds):
            raise ValueError(
                "SCHEDULER_LEADER_RENEW_SECONDS must be positive and less than half of "
                "SCHEDULER_LEADER_LEASE_SECONDS."
            )
        if not (0 < self.scan_max_concurrency < self.db_pool_size + self.db_max_overflow):
            raise ValueError(
                "SCAN_MAX_CONCURRENCY must be positive and below DB_POOL_SIZE + DB_MAX_OVERFLOW."
            )
        if self.job_timeout_seconds <= 0:
            raise ValueError("JOB_TIMEOUT_SECONDS must be positive.")
        # Non-production convenience: a per-process random secret so local dev works
        # with zero config. It changes on restart (existing tokens invalidate) — that
        # is fine for dev and never used in production (validated above).
        if not self.jwt_secret:
            import secrets
            self.jwt_secret = secrets.token_urlsafe(48)
        return self


settings = Settings()
