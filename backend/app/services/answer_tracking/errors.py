"""Domain errors for answer tracking (mapped to HTTP status in the routes)."""
from __future__ import annotations

from datetime import datetime


class RunRefused(Exception):
    """A run was refused by a cost guard (dedup interval or monthly limit). Carries a
    user-facing `detail` and, for the interval case, the `next_eligible` timestamp."""

    def __init__(self, detail: str, *, reason: str, next_eligible: datetime | None = None,
                 status_code: int = 429):
        super().__init__(detail)
        self.detail = detail
        # "interval" | "monthly_limit" | "plan" | "in_progress" | "no_prompts" |
        # "no_providers" | "global_budget" | "org_budget"
        self.reason = reason
        self.status_code = status_code          # 402: an upgrade would allow it
        self.next_eligible = next_eligible
