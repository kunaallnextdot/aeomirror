"""Request schemas for the billing API (Phase 9)."""
from __future__ import annotations

from pydantic import BaseModel, Field


class CheckoutRequest(BaseModel):
    plan_code: str = Field(description="'pro' (subscription) or 'report' (one-time)")
    scan_id: str | None = None          # required for 'report'
    provider: str | None = None         # defaults to configured provider


class DevCompleteRequest(BaseModel):
    reference: str


class CancelRequest(BaseModel):
    at_period_end: bool = Field(
        default=True, description="True: keep access until the paid period ends. False: end it now.")
