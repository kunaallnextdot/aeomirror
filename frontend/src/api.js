// API client for the AEOMirror free scanner.
//
// Talks to the real backend. By DEFAULT there is no mock fallback: a failed scan
// surfaces a clear, user-facing error instead of a fake score. A local mock is
// available only for offline UI work / demos, and only when explicitly enabled
// with VITE_ENABLE_MOCK_SCANNER=true (defaults to false).
//
// Point VITE_API_URL at your deployed API in production.

// API base URL — comes ONLY from the environment (Vite injects it at build time).
// No hardcoded URL lives in the code:
//   - local dev:  frontend/.env.development (committed) sets it
//   - production: Vercel Environment Variable VITE_API_URL (set in the dashboard)
// See frontend/.env.example and the README for details.
import { authFetch } from "./auth/client.js";

const API = import.meta.env.VITE_API_URL;
const MOCK_ENABLED = import.meta.env.VITE_ENABLE_MOCK_SCANNER === "true";

if (!API && import.meta.env.DEV) {
  // Help catch a misconfigured environment early (dev only; never in production).
  console.warn("[AEOMirror] VITE_API_URL is not set — create frontend/.env.development or set it in your environment.");
}

// Typed error the UI can inspect. `code` is the HTTP status (number) or a short
// string ("network"). `message` is always safe to show to a user — it never
// contains a stack trace, internal path, or raw exception object.
export class ScanError extends Error {
  constructor(message, code) {
    super(message);
    this.name = "ScanError";
    this.code = code;
  }
}

// Map a backend status + optional detail string to a safe, user-facing message.
// The backend's HTTPException `detail` values are curated, non-sensitive strings,
// so we surface them when present; otherwise we fall back to a generic message.
// `opts.context` opts a call into preferring that curated `detail` even on a >=500
// (the scanner's own >=500 copy below assumes a scan-specific cause, which can be
// wrong for other subsystems); `opts.genericMessage` overrides the >=500 fallback
// text used when no detail was sent.
function messageForStatus(status, detail, requestId, opts = {}) {
  const safe = typeof detail === "string" && detail.trim() ? detail.trim() : null;
  if (status === 429) return safe || "Free scan limit reached. Add an email to keep scanning.";
  if (status === 422) return safe || "That URL can't be scanned. It may be a private, local, or invalid address.";
  if (status === 400) return safe || "Could not fetch that site. Check the address and try again.";
  if (status === 404) return safe || "That scan could not be found. It may have expired.";
  if (status === 413) return safe || "That page is too large to scan.";
  if (status === 504) return safe || "That request took too long and timed out. Please try again.";
  if (status >= 500) {
    if (safe && opts.context) return safe;
    // Include the server request_id (when present) so a user can quote it in support.
    const base = opts.genericMessage || "The scanner hit an unexpected error. Please try again in a moment.";
    return requestId ? `${base} (ref: ${requestId})` : base;
  }
  return safe || `Scan failed (status ${status}).`;
}

// Read a FastAPI error body and return its `detail` if it is a plain string.
// Pydantic validation errors return a list for `detail`; we ignore those here
// so we never leak raw validation internals into the UI.
async function readDetail(res) {
  try {
    const body = await res.json();
    return body && typeof body.detail === "string" ? body.detail : null;
  } catch {
    return null;
  }
}

// Like readDetail but also returns the server `request_id` (when present) so a 5xx
// can be quoted in a support email. Reads the body once.
async function readError(res) {
  try {
    const body = await res.json();
    return {
      detail: body && typeof body.detail === "string" ? body.detail : null,
      requestId: body && typeof body.request_id === "string" ? body.request_id : null,
    };
  } catch {
    return { detail: null, requestId: null };
  }
}

// Run a live single-page scan. Resolves with the raw backend ScanResponse, or throws
// a ScanError. Only falls back to the local mock when VITE_ENABLE_MOCK_SCANNER=true.
export async function scanUrl(url) {
  let res;
  try {
    // authFetch attaches the Bearer token when signed in, so the scan is
    // attributed to the user's organization; anonymous otherwise.
    res = await authFetch("/v1/scan", { method: "POST", body: JSON.stringify({ url }) });
  } catch {
    // Network-level failure: backend unreachable, offline, CORS, DNS.
    if (MOCK_ENABLED) return mockScan(url);
    throw new ScanError(
      "Can't reach the scanner service. Make sure the backend is running, then try again.",
      "network",
    );
  }
  if (!res.ok) {
    throw new ScanError(messageForStatus(res.status, await readDetail(res)), res.status);
  }
  return await res.json();
}

/* Build a ScanError from a bulk-scan error response. The bulk endpoint may return a
   structured 422 detail ({message, summary}); carry the summary on the error so the
   UI can show which URLs were skipped. */
async function bulkError(res) {
  let message = null, summary = null;
  try {
    const body = await res.json();
    if (typeof body.detail === "string") message = body.detail;
    else if (body.detail && typeof body.detail === "object") {
      message = body.detail.message; summary = body.detail.summary;
    }
  } catch { /* ignore */ }
  const err = new ScanError(message || messageForStatus(res.status, message), res.status);
  if (summary) err.summary = summary;
  return err;
}

// Start a bulk scan from a JSON list of URLs. Resolves with {scan_id, status, summary}.
export async function bulkScanUrls(urls) {
  let res;
  try { res = await authFetch("/v1/scan/bulk", { method: "POST", body: JSON.stringify({ urls }) }); }
  catch { throw new ScanError("Can't reach the scanner service.", "network"); }
  if (!res.ok) throw await bulkError(res);
  return await res.json();
}

// Start a bulk scan from a .csv/.xlsx upload. Resolves with {scan_id, status, summary}.
export async function bulkScanFile(file) {
  const form = new FormData();
  form.append("file", file);
  let res;
  try { res = await authFetch("/v1/scan/bulk", { method: "POST", body: form }); }
  catch { throw new ScanError("Can't reach the scanner service.", "network"); }
  if (!res.ok) throw await bulkError(res);
  return await res.json();
}

// Fetch a previously stored scan by id (used to restore the dashboard on load).
export async function getScanById(id) {
  let res;
  try {
    res = await authFetch(`/v1/scan/${encodeURIComponent(id)}`);
  } catch {
    throw new ScanError("Can't reach the scanner service.", "network");
  }
  if (!res.ok) {
    throw new ScanError(messageForStatus(res.status, await readDetail(res)), res.status);
  }
  return await res.json();
}

// Submit the Contact & Support form. Resolves with { ok, message } or throws a
// ScanError carrying a user-safe message (422 validation, 429 rate limit, etc.).
export async function submitContact(payload) {
  let res;
  try {
    res = await authFetch("/api/contact", { method: "POST", body: JSON.stringify(payload) });
  } catch {
    throw new ScanError("Can't reach the server right now. Please try again in a moment.", "network");
  }
  if (!res.ok) {
    let msg = null;
    try {
      const body = await res.json();
      if (typeof body.detail === "string") msg = body.detail;
      else if (Array.isArray(body.detail) && body.detail[0]?.msg) {
        msg = String(body.detail[0].msg).replace(/^Value error,\s*/, "");
      }
    } catch { /* fall through to a generic message */ }
    if (res.status === 429) msg = msg || "You've sent several messages recently. Please try again a little later.";
    throw new ScanError(msg || "Could not send your message. Please check the form and try again.", res.status);
  }
  return await res.json();
}

// Best-effort lead capture. Returns true on success, false otherwise; never
// throws, because a failed capture must not block the scanner UX.
export async function captureLead(email, url) {
  try {
    const res = await authFetch("/v1/lead", { method: "POST", body: JSON.stringify({ email, url }) });
    return res.ok;
  } catch {
    return false;
  }
}

/* =====================================================================
   Dashboard API (Phase 4). Single request helper; all throw ScanError on
   failure so the dashboard can render consistent error states.
   ===================================================================== */
// Client-side ceiling for an ordinary API call — comfortably above any normal
// (non-AI) request's real duration, so a hung connection is aborted as a timeout
// rather than left to an upstream connection kill that would look like an
// unreachable backend.
const REQUEST_TIMEOUT_MS = 60000;
// Content Insights ("Analyze content") is the one call whose OWN backend budget
// (content_insight_budget_seconds, see config.py) legitimately exceeds the generic
// ceiling above — this used to share REQUEST_TIMEOUT_MS, sized specifically around
// the backend's old 55s budget, which silently broke when that budget was raised to
// accommodate a longer AI generation time (see config.py's content_insight_ai_timeout_seconds
// comment for the measured root cause). Feature-specific override, not a blanket
// increase of REQUEST_TIMEOUT_MS for every other call in this file.
const CONTENT_INSIGHT_TIMEOUT_MS = 90000;   // backend budget (75s) + margin for network/response transfer

async function request(path, opts = {}) {
  const { errorContext, genericMessage, timeoutMs, ...fetchOpts } = opts;
  let res;
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), timeoutMs || REQUEST_TIMEOUT_MS);
  try {
    res = await authFetch(path, { ...fetchOpts, signal: ctrl.signal });  // Bearer token + refresh-on-401
  } catch (e) {
    if (e?.name === "AbortError") {
      // Our timeout fired (or the request was aborted) — report it honestly as a
      // timeout, distinct from a genuine connection failure.
      throw new ScanError("That request took too long and timed out. Please try again.", "timeout");
    }
    // A rejected fetch here is a genuine transport failure (offline, DNS, CORS, server
    // down). Real HTTP errors — including 500 — arrive as a response and are handled
    // below, so this branch no longer masks a server error as "backend unreachable".
    throw new ScanError("Can't reach the scanner service. Make sure the backend is running.", "network");
  } finally {
    clearTimeout(timer);
  }
  if (!res.ok) {
    const { detail, requestId } = await readError(res);
    throw new ScanError(
      messageForStatus(res.status, detail, requestId, { context: errorContext, genericMessage }), res.status);
  }
  return res.status === 204 ? null : await res.json();
}

export function getDashboard() {
  return request(`/api/dashboard`);
}

export function getScans(params = {}) {
  const clean = Object.entries(params).filter(([, v]) => v !== undefined && v !== null && v !== "");
  const qs = new URLSearchParams(clean).toString();
  return request(`/api/scans${qs ? `?${qs}` : ""}`);
}

export function getScanDetail(id) {
  return request(`/api/scans/${encodeURIComponent(id)}`);
}

// Lightweight progress poll for a background (full-site) scan.
// Returns { status: "pending"|"running"|"completed"|"failed", progress }.
export function getScanStatus(id) {
  return request(`/api/scans/${encodeURIComponent(id)}/status`);
}

// Compare two scans. Server-metered on the Free plan (throws ScanError code 402
// when the monthly comparison quota is exhausted). Returns { a, b } full reports.
export function compareScans(aId, bId) {
  return request(`/api/compare`, { method: "POST", body: JSON.stringify({ a_id: aId, b_id: bId }) });
}

/* Fix Verification V2 — persisted verification history (server-authoritative: the
   comparison itself is computed backend-side, see app/services/verification.py).
   Same metered quota as Compare (throws ScanError code 402 when exhausted); throws
   code 422 when the two scans/signal genuinely aren't comparable. */
export function createVerification({ baselineScanId, verificationScanId, signalId }) {
  return request(`/api/verifications`, {
    method: "POST",
    body: JSON.stringify({
      baseline_scan_id: baselineScanId, verification_scan_id: verificationScanId, signal_id: signalId,
    }),
  });
}

// Persisted verification history for one scan (as the baseline) — newest first.
// Optionally narrowed to one signal. Returns { verifications: [...] }.
export function getVerifications(scanId, signalId) {
  let qs = `scan_id=${encodeURIComponent(scanId)}`;
  if (signalId) qs += `&signal_id=${encodeURIComponent(signalId)}`;
  return request(`/api/verifications?${qs}`);
}

export function deleteScan(id) {
  return request(`/api/scans/${encodeURIComponent(id)}`, { method: "DELETE" });
}

export function rerunScan(id) {
  return request(`/api/scans/${encodeURIComponent(id)}/rerun`, { method: "POST" });
}

/* =====================================================================
   Reports (Phase 6). The full rule-based AI-visibility report + exports.
   Downloads go through authFetch (Bearer token) and are turned into a blob so
   the browser saves them — a plain <a href> link could not send the token.
   ===================================================================== */
export function getReport(scanId) {
  return request(`/reports/${encodeURIComponent(scanId)}`);
}

// Lightweight unlock check for a report's exports: resolves { unlocked: bool }.
export function getReportAccess(scanId) {
  return request(`/reports/${encodeURIComponent(scanId)}/access`);
}

// Read-only AEO Answer Simulator summary for this scan's monitor: the most recently
// PERSISTED run's answerability breakdown. Never triggers a new simulation. Used by
// Action Center to surface a real "N questions have insufficient evidence" count
// without ever touching individual question text (see actionSources.js).
export function getReportAnswerSimulation(scanId) {
  return request(`/reports/${encodeURIComponent(scanId)}/answer-simulation`);
}

/* Public report share links (owner-side, authenticated). Create throws ScanError 402
   when the org's active-share cap is reached. List/create return { token, path, ... }
   so the owner can re-copy the URL (no show-once). */
export function createShare(scanId) {
  return request(`/reports/${encodeURIComponent(scanId)}/share`, { method: "POST" });
}
export function listShares(scanId) {
  return request(`/reports/${encodeURIComponent(scanId)}/shares`);
}
export function revokeShare(shareId) {
  return request(`/reports/shares/${encodeURIComponent(shareId)}`, { method: "DELETE" });
}

/* PUBLIC read path for a shared report — DELIBERATELY a plain fetch, NOT authFetch /
   request(): no Authorization header (a signed-in viewer must not leak their token onto
   a public request) and no refresh-on-401 (a signed-out viewer must trigger no auth
   cycle). credentials:"omit" so no cookie is sent either. Any miss is a flat 404. */
export async function getPublicReport(token) {
  let res;
  try {
    res = await fetch(`${API}/public/reports/${encodeURIComponent(token)}`, {
      method: "GET", credentials: "omit", headers: { Accept: "application/json" },
    });
  } catch {
    throw new ScanError("Can't reach the report service. Please try again.", "network");
  }
  if (res.status === 404) {
    throw new ScanError("This shared report link is invalid, expired, or has been revoked.", 404);
  }
  if (!res.ok) throw new ScanError(messageForStatus(res.status, null), res.status);
  return res.json();
}

/* AI Content Insights (Pro-only, per page). Reading cached insights is open to any
   member; generating is Pro-gated (POST throws ScanError 402 for Free, 503 when the
   model is unavailable). */
export function getContentInsights(scanId) {
  return request(`/api/scans/${encodeURIComponent(scanId)}/content-insights`);
}
export function analyzeContent(scanId, pageUrl) {
  return request(`/api/scans/${encodeURIComponent(scanId)}/content-insights`, {
    method: "POST", body: JSON.stringify(pageUrl ? { page_url: pageUrl } : {}),
    // The backend returns a curated 503 detail ("AI analysis is temporarily
    // unavailable.") and 504 detail for this endpoint's own real failure modes —
    // errorContext makes messageForStatus prefer that real detail over its generic
    // ">=500" fallback, so the user sees why it actually failed instead of an opaque
    // "unexpected error" message.
    errorContext: true,
    // Feature-specific timeout — see CONTENT_INSIGHT_TIMEOUT_MS above. Without this,
    // the frontend's generic 60s ceiling aborts the request (client-side) before the
    // backend's own 75s content_insight_budget_seconds gets a chance to finish, which
    // would silently mask a legitimately-completing analysis as a client timeout.
    timeoutMs: CONTENT_INSIGHT_TIMEOUT_MS,
  });
}

/* =====================================================================
   Monitoring (Phase 7). Monitors, alerts, and history — all org-scoped.
   ===================================================================== */
export function createMonitor({ url, frequency, name }) {
  return request(`/monitors`, { method: "POST", body: JSON.stringify({ url, frequency, name }) });
}
export function listMonitors() { return request(`/monitors`); }
export function getMonitor(id) { return request(`/monitors/${encodeURIComponent(id)}`); }
export function updateMonitor(id, patch) {
  return request(`/monitors/${encodeURIComponent(id)}`, { method: "PATCH", body: JSON.stringify(patch) });
}
export function deleteMonitor(id) {
  return request(`/monitors/${encodeURIComponent(id)}`, { method: "DELETE" });
}
export function runMonitor(id) {
  return request(`/monitors/${encodeURIComponent(id)}/run`, { method: "POST" });
}
export function listAlerts(params = {}) {
  const clean = Object.entries(params).filter(([, v]) => v !== undefined && v !== null && v !== "");
  const qs = new URLSearchParams(clean).toString();
  return request(`/alerts${qs ? `?${qs}` : ""}`);
}
export function acknowledgeAlert(id) {
  return request(`/alerts/${encodeURIComponent(id)}/acknowledge`, { method: "POST" });
}
export function getMonitorHistory(id, { days } = {}) {
  const qs = days ? `?days=${encodeURIComponent(days)}` : "";
  return request(`/history/${encodeURIComponent(id)}${qs}`);
}

/* =====================================================================
   AI Answer Tracking (Part A). Prompt-set + prompt management, cost
   estimate, run trigger, and run status. NO results surface (Part B).
   ===================================================================== */
export function listPromptSets() { return request(`/prompt-sets`); }
export function createPromptSet({ name, monitor_id } = {}) {
  return request(`/prompt-sets`, { method: "POST", body: JSON.stringify({ name, monitor_id }) });
}
export function getPromptSet(id) { return request(`/prompt-sets/${encodeURIComponent(id)}`); }
export function updatePromptSet(id, patch) {
  return request(`/prompt-sets/${encodeURIComponent(id)}`, { method: "PATCH", body: JSON.stringify(patch) });
}
export function deletePromptSet(id) {
  return request(`/prompt-sets/${encodeURIComponent(id)}`, { method: "DELETE" });
}
export function addPrompt(setId, text) {
  return request(`/prompt-sets/${encodeURIComponent(setId)}/prompts`, { method: "POST", body: JSON.stringify({ text }) });
}
export function updatePrompt(id, patch) {
  return request(`/prompts/${encodeURIComponent(id)}`, { method: "PATCH", body: JSON.stringify(patch) });
}
export function deletePrompt(id) {
  return request(`/prompts/${encodeURIComponent(id)}`, { method: "DELETE" });
}

/* Monitor-scoped Answer Tracking — prompts belong to a SITE (monitor). One prompt list per
   site; the prompt-set concept is internal only. */
export function getMonitorAnswerTracking(monitorId) {
  return request(`/monitors/${encodeURIComponent(monitorId)}/answer-tracking`);
}
export function updateMonitorBrand(monitorId, patch) {
  return request(`/monitors/${encodeURIComponent(monitorId)}/answer-tracking`,
    { method: "PATCH", body: JSON.stringify(patch) });
}
export function addMonitorPrompt(monitorId, text) {
  return request(`/monitors/${encodeURIComponent(monitorId)}/answer-tracking/prompts`,
    { method: "POST", body: JSON.stringify({ text }) });
}
export function runMonitorAnswerTracking(monitorId, { override } = {}) {
  const qs = override ? `?override=true` : "";
  return request(`/monitors/${encodeURIComponent(monitorId)}/answer-tracking/run${qs}`, { method: "POST" });
}
export function getMonitorAnswerTrackingTrend(monitorId, { n } = {}) {
  const qs = n ? `?n=${encodeURIComponent(n)}` : "";
  return request(`/monitors/${encodeURIComponent(monitorId)}/answer-tracking/trend${qs}`);
}
export function estimatePromptSet(id) {
  return request(`/prompt-sets/${encodeURIComponent(id)}/estimate`);
}
export function runPromptSet(id, { override } = {}) {
  const qs = override ? `?override=true` : "";
  return request(`/prompt-sets/${encodeURIComponent(id)}/run${qs}`, { method: "POST" });
}

/* =====================================================================
   Google Analytics 4 integration (P0: AI referral traffic). Org-scoped, Pro-only
   (throws ScanError code 402 like other premium endpoints). /connect returns an
   authorize_url for the CALLER to navigate the real browser to (window.location) —
   it cannot issue a redirect itself since it's an authenticated fetch(), not a
   browser navigation. The backend's /callback route (hit by Google's redirect
   directly) is never called from this file.

   Every call below sets BOTH a GA4-specific `genericMessage` (so an unhandled 5xx
   with no detail body shows GA4 wording, not request()'s hardcoded default "The
   scanner hit an unexpected error" — confusing copy on a page that has nothing to
   do with scanning a site) AND `errorContext: true` (so a real, deliberate curated
   5xx detail — e.g. /connect's 503 "Google Analytics integration is not configured
   on this server" when GOOGLE_OAUTH_* env vars are unset — is shown VERBATIM instead
   of being discarded in favor of the generic fallback; messageForStatus() only
   prefers the real detail over genericMessage when `context` is set). Found via a
   real repro: a stale local dev DB missing the GA4 migration threw a 500 from
   /status (fixed by applying the migration + this genericMessage), and separately
   /connect's own clear "not configured" message was being silently replaced by the
   generic fallback because errorContext wasn't set on that call — also fixed here. */
const GA4_GENERIC_MESSAGE = "Could not load Google Analytics data right now. Please try again in a moment.";
const GA4_OPTS = { errorContext: true, genericMessage: GA4_GENERIC_MESSAGE };

export function getGa4Status() {
  return request(`/integrations/google/status`, GA4_OPTS);
}
export function connectGoogleAnalytics() {
  return request(`/integrations/google/connect`, GA4_OPTS);
}
export function listGa4Properties() {
  return request(`/integrations/google/properties`, GA4_OPTS);
}
export function selectGa4Property(propertyId) {
  return request(`/integrations/google/select-property`, {
    method: "POST", body: JSON.stringify({ property_id: propertyId }), ...GA4_OPTS,
  });
}
export function triggerGa4Sync() {
  return request(`/integrations/google/sync`, { method: "POST", ...GA4_OPTS });
}
export function getGa4Traffic({ startDate, endDate } = {}) {
  const clean = Object.entries({ start_date: startDate, end_date: endDate })
    .filter(([, v]) => v);
  const qs = new URLSearchParams(clean).toString();
  return request(`/integrations/google/traffic${qs ? `?${qs}` : ""}`, GA4_OPTS);
}
export function disconnectGoogleAnalytics() {
  return request(`/integrations/google`, { method: "DELETE", ...GA4_OPTS });
}

function _ga4Query({ startDate, endDate, ...rest } = {}) {
  const clean = Object.entries({ start_date: startDate, end_date: endDate, ...rest })
    .filter(([, v]) => v !== undefined && v !== null && v !== "");
  const qs = new URLSearchParams(clean).toString();
  return qs ? `?${qs}` : "";
}
export function getGa4Overview(params) {
  return request(`/integrations/google/overview${_ga4Query(params)}`, GA4_OPTS);
}
export function getGa4Trends(params) {
  return request(`/integrations/google/trends${_ga4Query(params)}`, GA4_OPTS);
}
export function getGa4Channels(params) {
  return request(`/integrations/google/channels${_ga4Query(params)}`, GA4_OPTS);
}
export function getGa4LandingPages(params) {
  return request(`/integrations/google/landing-pages${_ga4Query(params)}`, GA4_OPTS);
}
// AI Traffic & Conversion Intelligence: overview, conversions, landing pages and
// source comparison computed from synced GA4 data (no live Google call).
export function getGa4Intelligence(params) {
  return request(`/integrations/google/intelligence${_ga4Query(params)}`, GA4_OPTS);
}
// Events the property actually records, key-event flags and conversion mappings.
export function getGa4Events(params) {
  return request(`/integrations/google/events${_ga4Query(params)}`, GA4_OPTS);
}
export function saveGa4EventMappings(mappings) {
  return request(`/integrations/google/event-mappings`, {
    method: "PUT", body: JSON.stringify({ mappings }), ...GA4_OPTS,
  });
}

/* =====================================================================
   First-party website analytics / AI Business Impact — GA4-independent. One
   Monitor = one tracked site = one public "site id" embedded in the installed
   tracker.js snippet (never a secret; see routes_tracking.py's module docstring). */
export function getTrackingStatus(monitorId) {
  return request(`/monitors/${encodeURIComponent(monitorId)}/tracking`);
}
export function generateTrackingApiKey(monitorId) {
  return request(`/monitors/${encodeURIComponent(monitorId)}/tracking/api-key`, { method: "POST" });
}

function _biQuery({ startDate, endDate, monitorId, ...rest } = {}) {
  const clean = Object.entries({ start_date: startDate, end_date: endDate, monitor_id: monitorId, ...rest })
    .filter(([, v]) => v !== undefined && v !== null && v !== "");
  const qs = new URLSearchParams(clean).toString();
  return qs ? `?${qs}` : "";
}
export function getCommandCenter(params) {
  return request(`/business-impact/command-center${_biQuery(params)}`);
}
export function linkGa4Website(monitorId) {
  return request(`/integrations/google/link-website`, {
    method: "POST", body: JSON.stringify({ monitor_id: monitorId }), ...GA4_OPTS,
  });
}
export function getBusinessImpactSummary(params) {
  return request(`/business-impact/summary${_biQuery(params)}`);
}
export function getBusinessImpactTrafficOverTime(params) {
  return request(`/business-impact/traffic-over-time${_biQuery(params)}`);
}
export function getBusinessImpactChannels(params) {
  return request(`/business-impact/channels${_biQuery(params)}`);
}
export function getBusinessImpactLandingPages(params) {
  return request(`/business-impact/landing-pages${_biQuery(params)}`);
}

/* =====================================================================
   URL Intelligence Engine / AI Expert Analysis / Expert Action Center
   (app/api/routes_url_intelligence.py). A crawl job belongs to a Monitor (its seed
   URL is that monitor's own URL) — there is no separate "site" concept here. */
export function createCrawlJob(monitorId, maxUrls) {
  return request(`/monitors/${encodeURIComponent(monitorId)}/crawl-jobs`, {
    method: "POST", body: JSON.stringify(maxUrls ? { max_urls: maxUrls } : {}),
  });
}
export function listCrawlJobs(monitorId) {
  return request(`/monitors/${encodeURIComponent(monitorId)}/crawl-jobs`);
}
export function getCrawlJob(monitorId, jobId) {
  return request(`/monitors/${encodeURIComponent(monitorId)}/crawl-jobs/${encodeURIComponent(jobId)}`);
}
export function cancelCrawlJob(monitorId, jobId) {
  return request(`/monitors/${encodeURIComponent(monitorId)}/crawl-jobs/${encodeURIComponent(jobId)}/cancel`,
    { method: "POST" });
}
function _qs(params = {}) {
  const clean = Object.entries(params).filter(([, v]) => v !== undefined && v !== null && v !== "");
  const qs = new URLSearchParams(clean).toString();
  return qs ? `?${qs}` : "";
}
export function listCrawlUrls(monitorId, jobId, params) {
  return request(`/monitors/${encodeURIComponent(monitorId)}/crawl-jobs/${encodeURIComponent(jobId)}/urls${_qs(params)}`);
}
// One page's full evidence, checked issues, applicable findings and stored traffic.
export function getCrawlUrl(monitorId, jobId, urlId) {
  return request(`/monitors/${encodeURIComponent(monitorId)}/crawl-jobs/${encodeURIComponent(jobId)}/urls/${encodeURIComponent(urlId)}`);
}
// Site Intelligence landing view: latest analysis state + latest completed results.
export function getSiteIntelligence(monitorId) {
  return request(`/monitors/${encodeURIComponent(monitorId)}/site-intelligence`);
}
export function compareSiteIntelligence(monitorId, params) {
  return request(`/monitors/${encodeURIComponent(monitorId)}/site-intelligence/compare${_qs(params)}`);
}
export function listCrawlTemplates(monitorId, jobId) {
  return request(`/monitors/${encodeURIComponent(monitorId)}/crawl-jobs/${encodeURIComponent(jobId)}/templates`);
}
export function getSiteProfile(monitorId, jobId) {
  return request(`/monitors/${encodeURIComponent(monitorId)}/crawl-jobs/${encodeURIComponent(jobId)}/site-profile`);
}
export function listUrlFindings(monitorId, jobId, params) {
  return request(`/monitors/${encodeURIComponent(monitorId)}/crawl-jobs/${encodeURIComponent(jobId)}/findings${_qs(params)}`);
}
export function updateFindingStatus(monitorId, jobId, findingId, status) {
  return request(
    `/monitors/${encodeURIComponent(monitorId)}/crawl-jobs/${encodeURIComponent(jobId)}/findings/${encodeURIComponent(findingId)}`,
    { method: "PATCH", body: JSON.stringify({ status }) });
}
export function bulkUpdateFindingStatus(monitorId, jobId, findingIds, status) {
  return request(
    `/monitors/${encodeURIComponent(monitorId)}/crawl-jobs/${encodeURIComponent(jobId)}/findings/bulk-status`,
    { method: "POST", body: JSON.stringify({ finding_ids: findingIds, status }) });
}
export function recrawlFinding(monitorId, jobId, findingId) {
  return request(
    `/monitors/${encodeURIComponent(monitorId)}/crawl-jobs/${encodeURIComponent(jobId)}/findings/${encodeURIComponent(findingId)}/recrawl`,
    { method: "POST" });
}
/* Page Opportunities (app/api/routes_page_opportunities.py): business-value scoring of
   a website's crawled pages, read from the latest completed scoring run. */
const _pv = (monitorId) => `/monitors/${encodeURIComponent(monitorId)}/page-opportunities`;
export function getPageOpportunities(monitorId) {
  return request(_pv(monitorId));
}
export function listPageOpportunities(monitorId, params) {
  return request(`${_pv(monitorId)}/pages${_qs(params)}`);
}
export function getPageOpportunity(monitorId, crawlUrlId) {
  return request(`${_pv(monitorId)}/pages/${encodeURIComponent(crawlUrlId)}`);
}
export function refreshPageOpportunities(monitorId) {
  return request(`${_pv(monitorId)}/refresh`, { method: "POST" });
}
export function cancelPageOpportunitiesRun(monitorId, runId) {
  return request(`${_pv(monitorId)}/runs/${encodeURIComponent(runId)}/cancel`, { method: "POST" });
}

/* Page Intelligence (app/api/routes_page_intelligence.py): one page's stored analysis,
   analyse-now, and on-demand AI suggestions (never applied to the website). */
const _pi = (monitorId, crawlUrlId) =>
  `/monitors/${encodeURIComponent(monitorId)}/page-intelligence/${encodeURIComponent(crawlUrlId)}`;
export function getPageIntelligence(monitorId, crawlUrlId) {
  return request(_pi(monitorId, crawlUrlId));
}
export function analyzePageNow(monitorId, crawlUrlId) {
  return request(`${_pi(monitorId, crawlUrlId)}/analyze`, { method: "POST" });
}
export function generatePageSuggestions(monitorId, crawlUrlId) {
  return request(`${_pi(monitorId, crawlUrlId)}/suggestions`, { method: "POST" });
}

/* URL-wise optimization (app/api/routes_optimization.py): the overview, important URLs,
   one URL's unified record and its fix lifecycle. Marking a fix ready only queues a check. */
const _opt = (monitorId) => `/monitors/${encodeURIComponent(monitorId)}/optimization`;
export function getOptimization(monitorId) {
  return request(_opt(monitorId));
}
export function listOptimizationUrls(monitorId, params) {
  return request(`${_opt(monitorId)}/urls${_qs(params)}`);
}
export function getUrlOptimization(monitorId, crawlUrlId) {
  return request(`${_opt(monitorId)}/urls/${encodeURIComponent(crawlUrlId)}`);
}
export function changeUrlAction(monitorId, crawlUrlId, code, op, extra = {}) {
  return request(`${_opt(monitorId)}/urls/${encodeURIComponent(crawlUrlId)}/actions/${encodeURIComponent(code)}`, {
    method: "POST", body: JSON.stringify({ op, ...extra }),
  });
}
export function cancelOptimizationRechecks(monitorId) {
  return request(`${_opt(monitorId)}/rechecks/cancel`, { method: "POST" });
}

/* Google Search Console (read-only, webmasters.readonly) — a separate connection from
   GA4 (app/api/routes_search_console.py). */
export function getSearchConsoleStatus() {
  return request(`/integrations/search-console/status`, GA4_OPTS);
}
export function connectSearchConsole() {
  return request(`/integrations/search-console/connect`, GA4_OPTS);
}
export function listSearchConsoleSites() {
  return request(`/integrations/search-console/sites`, GA4_OPTS);
}
export function selectSearchConsoleSite(siteUrl) {
  return request(`/integrations/search-console/select-site`, {
    method: "POST", body: JSON.stringify({ site_url: siteUrl }), ...GA4_OPTS,
  });
}
export function triggerSearchConsoleSync() {
  return request(`/integrations/search-console/sync`, { method: "POST", ...GA4_OPTS });
}
export function disconnectSearchConsole() {
  return request(`/integrations/search-console`, { method: "DELETE", ...GA4_OPTS });
}
export function getPromptRun(id) { return request(`/prompt-runs/${encodeURIComponent(id)}`); }
export function getPromptRunSummary(id) {
  return request(`/prompt-runs/${encodeURIComponent(id)}/summary`);
}
// Phase 3 — the gated AI Visibility layer for a run (negative-first coverage,
// answerability, content gaps, competitor intelligence, opportunity finder, trend).
export function getPromptRunVisibility(id) {
  return request(`/prompt-runs/${encodeURIComponent(id)}/visibility`);
}
// Phase 3 report integration — the AI Visibility for a scan's site (its monitor's latest
// Answer Tracking run). Resolves { available: false, reason } when there's no run yet.
export function getReportAIVisibility(scanId) {
  return request(`/reports/${encodeURIComponent(scanId)}/ai-visibility`);
}
// Question Bank: real questions from scan Question Mining + Answer Tracking, merged and
// cross-linked to opportunities. { available: false, reason: "scan_incomplete" } while
// the scan is still processing.
export function getQuestionBank(scanId) {
  return request(`/reports/${encodeURIComponent(scanId)}/question-bank`);
}
// Technical SEO & Indexability: for every crawled URL, technically-grounded
// crawlability/indexability signals (HTTP status, robots/meta-robots/X-Robots-Tag,
// canonical, redirects, sitemap presence) — never a claim about actual Google
// indexing. { available: false, reason: "scan_incomplete" } while the scan is still
// processing. Also embedded (already gated) at report.technical_seo from getReport().
export function getTechnicalSeo(scanId) {
  return request(`/reports/${encodeURIComponent(scanId)}/technical-seo`);
}
// Real Crawl Graph + True Orphan Detection: for a multi-page (bulk) scan, the real
// internal-link graph — inbound/outbound counts, reachability/depth from the crawl
// seed, and true orphan pages (zero inbound internal links). A single-page scan
// resolves { available: false, reason: "multi_page_crawl_required" }.
// { available: false, reason: "scan_incomplete" } while the scan is still processing.
// Also embedded (already gated) at report.crawl_graph from getReport().
export function getCrawlGraph(scanId) {
  return request(`/reports/${encodeURIComponent(scanId)}/crawl-graph`);
}
// Content Cannibalization & Duplicate Content Intelligence: for a multi-page (bulk)
// scan, near-duplicate/overlap/potential-cannibalization clusters, duplicate page
// elements (title/H1/meta description), and relative thin-content candidates. Never a
// claim of confirmed search-result cannibalization. A single-page scan resolves
// { available: false, reason: "multi_page_crawl_required" }.
// { available: false, reason: "scan_incomplete" } while the scan is still processing.
// Also embedded (already gated) at report.content_intelligence from getReport().
export function getContentIntelligence(scanId) {
  return request(`/reports/${encodeURIComponent(scanId)}/content-intelligence`);
}
export function getPromptSetTrend(id, { n } = {}) {
  const qs = n ? `?n=${encodeURIComponent(n)}` : "";
  return request(`/prompt-sets/${encodeURIComponent(id)}/trend${qs}`);
}
export function getPromptRunResults(id) {
  return request(`/prompt-runs/${encodeURIComponent(id)}/results`);
}
export function reanalysePromptRun(id) {
  return request(`/prompt-runs/${encodeURIComponent(id)}/reanalyse`, { method: "POST" });
}

/* =====================================================================
   AEO Answer Simulator — deterministic, zero-external-call-by-default answer
   simulation from a site's own scanned content. Distinct from Provider Tracking
   above (which calls live OpenAI/Anthropic/Perplexity/Gemini APIs); the simulator
   never does unless the caller explicitly opts into the optional AI step.
   ===================================================================== */
export function getSimulatorQuestions(monitorId) {
  return request(`/monitors/${encodeURIComponent(monitorId)}/answer-simulator/questions`);
}
export function runAnswerSimulation(monitorId, { questionIds, customQuestions, questionBankKeys, requestLlmStep } = {}) {
  return request(`/monitors/${encodeURIComponent(monitorId)}/answer-simulator/run`, {
    method: "POST",
    body: JSON.stringify({
      question_ids: questionIds || undefined,
      custom_questions: customQuestions || undefined,
      question_bank_keys: questionBankKeys || undefined,
      request_llm_step: !!requestLlmStep,
    }),
  });
}
export function getSimulatorResults(monitorId, runId) {
  return request(`/monitors/${encodeURIComponent(monitorId)}/answer-simulator/runs/${encodeURIComponent(runId)}/results`);
}
export function explainSimulatorQuestion(monitorId, runId, promptId) {
  return request(
    `/monitors/${encodeURIComponent(monitorId)}/answer-simulator/runs/${encodeURIComponent(runId)}/questions/${encodeURIComponent(promptId)}/explain`,
    { method: "POST" },
  );
}
export function getSimulatorEstimate(monitorId, { questionCount = 0, requestLlmStep = false } = {}) {
  const qs = `?question_count=${encodeURIComponent(questionCount)}&request_llm_step=${requestLlmStep ? "true" : "false"}`;
  return request(`/monitors/${encodeURIComponent(monitorId)}/answer-simulator/estimate${qs}`);
}

/* =====================================================================
   Admin platform (Phase 8). All under /admin; require a platform admin.
   ===================================================================== */
function qs(params = {}) {
  const clean = Object.entries(params).filter(([, v]) => v !== undefined && v !== null && v !== "");
  const s = new URLSearchParams(clean).toString();
  return s ? `?${s}` : "";
}
export const admin = {
  dashboard: () => request(`/admin/dashboard`),
  analytics: () => request(`/admin/analytics`),
  system: () => request(`/admin/system`),
  logs: (params) => request(`/admin/logs${qs(params)}`),
  getSettings: () => request(`/admin/settings`),
  updateSettings: (body) => request(`/admin/settings`, { method: "PATCH", body: JSON.stringify(body) }),

  users: (params) => request(`/admin/users${qs(params)}`),
  userActivity: (id) => request(`/admin/users/${encodeURIComponent(id)}/activity`),
  suspendUser: (id) => request(`/admin/users/${encodeURIComponent(id)}/suspend`, { method: "POST" }),
  activateUser: (id) => request(`/admin/users/${encodeURIComponent(id)}/activate`, { method: "POST" }),
  verifyEmail: (id) => request(`/admin/users/${encodeURIComponent(id)}/verify-email`, { method: "POST" }),
  resetPassword: (id) => request(`/admin/users/${encodeURIComponent(id)}/reset-password`, { method: "POST" }),
  deleteUser: (id) => request(`/admin/users/${encodeURIComponent(id)}`, { method: "DELETE" }),

  orgs: (params) => request(`/admin/organizations${qs(params)}`),
  orgDetail: (id) => request(`/admin/organizations/${encodeURIComponent(id)}`),
  deleteOrg: (id) => request(`/admin/organizations/${encodeURIComponent(id)}`, { method: "DELETE" }),

  scans: (params) => request(`/admin/scans${qs(params)}`),
  scanReport: (id) => request(`/admin/scans/${encodeURIComponent(id)}`),
  scanLogs: (id) => request(`/admin/scans/${encodeURIComponent(id)}/logs`),
  deleteScan: (id) => request(`/admin/scans/${encodeURIComponent(id)}`, { method: "DELETE" }),
  rerunScan: (id) => request(`/admin/scans/${encodeURIComponent(id)}/rerun`, { method: "POST" }),

  monitors: (params) => request(`/admin/monitors${qs(params)}`),
  pauseMonitor: (id) => request(`/admin/monitors/${encodeURIComponent(id)}/pause`, { method: "POST" }),
  resumeMonitor: (id) => request(`/admin/monitors/${encodeURIComponent(id)}/resume`, { method: "POST" }),
  runMonitor: (id) => request(`/admin/monitors/${encodeURIComponent(id)}/run`, { method: "POST" }),
  deleteMonitor: (id) => request(`/admin/monitors/${encodeURIComponent(id)}`, { method: "DELETE" }),

  // Support Inbox (contacts)
  contacts: (params) => request(`/admin/contacts${qs(params)}`),
  contactDetail: (id) => request(`/admin/contacts/${encodeURIComponent(id)}`),
  setContactStatus: (id, status) => request(`/admin/contacts/${encodeURIComponent(id)}/status`, { method: "POST", body: JSON.stringify({ status }) }),
  deleteContact: (id) => request(`/admin/contacts/${encodeURIComponent(id)}`, { method: "DELETE" }),
};

/* =====================================================================
   Billing (Phase 9). Plans, checkout, subscription, invoices, payments.
   ===================================================================== */
export const billing = {
  plans: () => request(`/billing/plans`),
  subscription: () => request(`/billing/subscription`),
  checkout: (body) => request(`/billing/checkout`, { method: "POST", body: JSON.stringify(body) }),
  completeDev: (reference) => request(`/billing/checkout/complete`, { method: "POST", body: JSON.stringify({ reference }) }),
  // errorContext: a provider failure (502) carries a message the customer must see, since
  // they may still be billed.
  cancel: () => request(`/billing/subscription/cancel`, { method: "PATCH", errorContext: true }),
  cancelNow: () => request(`/billing/subscription/cancel`,
    { method: "PATCH", body: JSON.stringify({ at_period_end: false }), errorContext: true }),
  resume: () => request(`/billing/subscription/resume`, { method: "PATCH", errorContext: true }),
  payments: () => request(`/billing/payments`),
  invoices: () => request(`/billing/invoices`),
};

// Start a checkout for `planCode` (optionally for a scan). In dev mode the backend
// returns a completion reference we finalize immediately; in production we redirect
// to the provider's hosted checkout.
export async function startCheckout(planCode, scanId) {
  const res = await billing.checkout({ plan_code: planCode, scan_id: scanId });
  if (res.dev_mode) {
    await billing.completeDev(res.reference);
    return { completed: true };
  }
  window.location.href = res.checkout_url;
  return { redirected: true };
}

export async function downloadReport(scanId, format) {
  let res;
  try {
    res = await authFetch(`/reports/${encodeURIComponent(scanId)}/${format}`);
  } catch {
    throw new ScanError("Can't reach the report service.", "network");
  }
  if (!res.ok) throw new ScanError(messageForStatus(res.status, await readDetail(res)), res.status);
  const blob = await res.blob();
  const cd = res.headers.get("Content-Disposition") || "";
  const m = /filename="?([^"]+)"?/.exec(cd);
  const filename = m ? m[1] : `aeomirror-report.${format}`;
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url; a.download = filename;
  document.body.appendChild(a); a.click(); a.remove();
  URL.revokeObjectURL(url);
}

/* =====================================================================
   Local mock (mirrors the backend rubric) — DISABLED unless
   VITE_ENABLE_MOCK_SCANNER=true. Kept for offline UI work and demos.
   It is never reached on the normal real-scanner path.
   ===================================================================== */
const FAMILIES = [
  { id: "crawler_access", label: "Crawler access", weight: 25 },
  { id: "render_parity", label: "Render parity", weight: 20 },
  { id: "schema", label: "Schema validity", weight: 20 },
  { id: "structure", label: "Structure", weight: 15 },
  { id: "extractability", label: "Extractability", weight: 12 },
  { id: "freshness", label: "Freshness", weight: 8 },
];
const CHECKS = {
  crawler_access: [
    { id: "gptbot_allowed", label: "GPTBot access", weight: 7, fix_hint: "Allow GPTBot in robots.txt" },
    { id: "claudebot_allowed", label: "ClaudeBot access", weight: 7, fix_hint: "Allow ClaudeBot in robots.txt" },
    { id: "perplexitybot_allowed", label: "PerplexityBot access", weight: 5, fix_hint: "Allow PerplexityBot in robots.txt" },
    { id: "google_extended_ok", label: "Google-Extended access", weight: 3, fix_hint: "Do not block Google-Extended" },
    { id: "no_blanket_disallow", label: "No blanket block", weight: 3, fix_hint: "Remove site-wide Disallow: /" },
  ],
  render_parity: [
    { id: "has_real_text", label: "Readable text present", weight: 10, fix_hint: "Server-render main content" },
    { id: "content_in_raw_html", label: "Content in source", weight: 7, fix_hint: "Raise text-to-HTML ratio via SSR" },
    { id: "not_js_shell", label: "Not an empty shell", weight: 3, fix_hint: "Enable SSR or pre-render" },
  ],
  schema: [
    { id: "has_jsonld", label: "Structured data present", weight: 6, fix_hint: "Add JSON-LD structured data" },
    { id: "has_org_schema", label: "Organization schema", weight: 6, fix_hint: "Add Organization JSON-LD" },
    { id: "has_type_schema", label: "Content-type schema", weight: 5, fix_hint: "Add Product / Article / FAQ schema" },
    { id: "schema_parses", label: "Schema is valid JSON", weight: 3, fix_hint: "Fix malformed JSON-LD" },
  ],
  structure: [
    { id: "has_title", label: "Page title", weight: 3, fix_hint: "Add a 10 to 65 char title" },
    { id: "single_h1", label: "Single H1", weight: 3, fix_hint: "Use one clear H1" },
    { id: "has_meta_description", label: "Meta description", weight: 3, fix_hint: "Add a meta description" },
    { id: "has_canonical", label: "Canonical URL", weight: 2, fix_hint: "Add a canonical link" },
    { id: "has_sitemap_ref", label: "Sitemap", weight: 2, fix_hint: "Publish sitemap.xml" },
    { id: "has_llms_txt", label: "llms.txt", weight: 2, fix_hint: "Add llms.txt (emerging convention)" },
  ],
  extractability: [
    { id: "semantic_html", label: "Semantic HTML", weight: 4, fix_hint: "Wrap content in main / article" },
    { id: "has_faq_or_qa", label: "Question-answer content", weight: 4, fix_hint: "Add an FAQ section" },
    { id: "scannable_structure", label: "Scannable structure", weight: 4, fix_hint: "Break into paragraphs and lists" },
  ],
  freshness: [
    { id: "has_date_modified", label: "Date in schema", weight: 4, fix_hint: "Add dateModified to schema" },
    { id: "has_visible_date", label: "Visible date", weight: 4, fix_hint: "Show a visible updated date" },
  ],
};
const MULT = { pass: 1, warn: 0.5, fail: 0 };
const DEMO = {
  "example-shop.com": { bias: 0.28, force: { gptbot_allowed: "fail", claudebot_allowed: "fail", has_real_text: "fail", not_js_shell: "fail" } },
  "brewlab.io": { bias: 0.86, force: {} },
};
function hash(s) { let h = 2166136261; for (let i = 0; i < s.length; i++) { h ^= s.charCodeAt(i); h = Math.imul(h, 16777619); } return h >>> 0; }
function rng(seed) { let s = seed; return () => (s = Math.imul(s, 48271) % 2147483647) / 2147483647; }
function norm(u) { return u.trim().toLowerCase().replace(/^https?:\/\//, "").replace(/^www\./, "").replace(/\/.*$/, ""); }

function mockScan(rawUrl) {
  const domain = norm(rawUrl) || "your-site.com";
  const demo = DEMO[domain];
  const rand = rng(hash(domain));
  const bias = demo ? demo.bias : 0.4 + rand() * 0.4;
  const force = demo ? demo.force : {};
  const families = FAMILIES.map((fam) => {
    const checks = CHECKS[fam.id].map((c) => {
      let status = force[c.id];
      if (!status) { const r = rand(); status = r < bias ? "pass" : r < bias + (1 - bias) * 0.45 ? "warn" : "fail"; }
      return { ...c, status, detail: "", earned: c.weight * MULT[status] };
    });
    return { ...fam, checks, earned: Math.round(checks.reduce((a, c) => a + c.earned, 0) * 10) / 10 };
  });
  const ars = Math.max(0, Math.min(100, Math.round(families.reduce((a, f) => a + f.earned, 0))));
  const top_issues = families.flatMap((f) => f.checks.filter((c) => c.status !== "pass").map((c) => ({ ...c, family: f.label })))
    .sort((a, b) => MULT[a.status] - MULT[b.status] || b.weight - a.weight).slice(0, 5);
  const crawlers = families.find((f) => f.id === "crawler_access").checks
    .filter((c) => ["gptbot_allowed", "claudebot_allowed", "perplexitybot_allowed", "google_extended_ok"].includes(c.id))
    .map((c) => ({ id: c.id, label: c.label, status: c.status }));
  return { scan_id: "mock-" + hash(domain), url: rawUrl, domain, ars, rubric_version: "2026.07.1", families, top_issues, crawlers, remaining_free_scans: 2, _mock: true };
}
