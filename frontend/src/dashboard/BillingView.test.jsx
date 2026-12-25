/* Billing screen: cancelling depends on the subscription's state, and a provider failure
   must be shown as "may still be active", never as a success. */
import React from "react";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { render, screen, fireEvent, cleanup } from "@testing-library/react";

const api = vi.hoisted(() => ({
  subscription: vi.fn(), plans: vi.fn(), invoices: vi.fn(), payments: vi.fn(),
  cancel: vi.fn(), cancelNow: vi.fn(), resume: vi.fn(),
}));
vi.mock("../api.js", () => ({
  billing: api, startCheckout: vi.fn(), ScanError: class ScanError extends Error {},
}));
vi.mock("../auth/AuthContext.jsx", () => ({ useAuth: () => ({}) }));
vi.mock("./UpgradeModal.jsx", () => ({ useUpgrade: () => ({}) }));

import { ScanError } from "../api.js";
import BillingView from "./BillingView.jsx";

const show = (plan, subscription) => {
  api.subscription.mockResolvedValue({
    plan, subscription, usage: { answer_tracking: { limit: 1, used: 1, remaining: 0, unlimited: false } } });
  render(<BillingView />);
};

beforeEach(() => {
  api.plans.mockResolvedValue({ plans: [] });
  api.invoices.mockResolvedValue({ invoices: [] });
  api.payments.mockResolvedValue({ payments: [] });
});
afterEach(() => { cleanup(); vi.resetAllMocks(); });

describe("BillingView", () => {
  it("cancels an active subscription at period end", async () => {
    api.cancel.mockResolvedValue({});
    show("pro", { status: "active", cancel_at_period_end: false });
    fireEvent.click(await screen.findByText("Cancel subscription"));
    expect(await screen.findByText("Subscription will cancel at period end.")).toBeTruthy();
    expect(api.cancelNow).not.toHaveBeenCalled();
  });

  it("lets a past-due customer cancel immediately", async () => {
    api.cancelNow.mockResolvedValue({});
    show("free", { status: "past_due", cancel_at_period_end: false });
    fireEvent.click(await screen.findByText("Cancel now"));
    expect(await screen.findByText("Subscription cancelled.")).toBeTruthy();
    expect(api.cancel).not.toHaveBeenCalled();
  });

  it("during the grace period keeps Pro, says until when, and links to the invoice", async () => {
    show("pro", { status: "past_due", cancel_at_period_end: false,
                  grace_ends_at: "2027-01-08T00:00:00", payment_url: "https://invoice.stripe.com/i/1" });
    expect(await screen.findByText(/You keep Pro until/)).toBeTruthy();
    expect(screen.getByText("Pay now").closest("a").href).toBe("https://invoice.stripe.com/i/1");
    expect(screen.getByText("Cancel now")).toBeTruthy();
  });

  it("after the grace period says Pro is paused", async () => {
    show("free", { status: "past_due", cancel_at_period_end: false,
                   grace_ends_at: "2026-01-08T00:00:00", payment_url: null });
    expect(await screen.findByText(/Pro is paused/)).toBeTruthy();
    expect(screen.queryByText("Pay now")).toBeNull();
  });

  it("shows the provider failure instead of a confirmation", async () => {
    api.cancel.mockRejectedValue(new ScanError("We couldn't confirm the cancellation"));
    show("pro", { status: "active", cancel_at_period_end: false });
    fireEvent.click(await screen.findByText("Cancel subscription"));
    expect(await screen.findByText("We couldn't confirm the cancellation")).toBeTruthy();
    expect(screen.queryByText("Subscription will cancel at period end.")).toBeNull();
  });

  it("offers no cancel button without a subscription, and shows tracking usage", async () => {
    show("free", null);
    expect(await screen.findByText("Answer Tracking runs")).toBeTruthy();
    expect(screen.queryByText(/^Cancel/)).toBeNull();
  });
});
