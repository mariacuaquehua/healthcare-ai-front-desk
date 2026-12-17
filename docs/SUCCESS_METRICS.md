# Success Metrics — production baseline vs. this build

The PRD's "Success Metrics" table is the original product's production baseline, "the
numbers this architecture's own evals and telemetry will be measured
against". This file says, for each one, how it is measured here, what the
measurement can and cannot claim, and how to get the number.

**There is no real traffic.** The service is private and has no telephony
(PRD, Out of Scope), so every number below is either from the eval harness
or from test calls. The point of this file is that the measurement exists
and is honest about its limits — not that the numbers already match
production.

## Get the numbers

```bash
gcloud logging read 'jsonPayload.event="turn_telemetry" OR jsonPayload.event="call_booking_milestone"' \
    --freshness=7d --format=json > logs.json
python -m scripts.success_metrics logs.json
```

`scripts/success_metrics.py` groups turns by call (`call_ref`, the hashed
call reference — no phone numbers or caller text are read) and prints each
metric next to its target with `meets` / `MISSES`. Turns logged before
call sessions existed (ADR-036, before v10) have no `call_ref` and only
count toward latency.

## Metric by metric

| Metric | Production baseline | Measured here | How | Status |
| --- | --- | --- | --- | --- |
| Answer rate | 99.3% within 4 rings / 20 s | **Not measurable** | Needs a phone line; telephony is out of scope | Post-MVP (telephony roadmap) |
| Containment | 71% | **Proxy** | Share of calls with no emergency or budget handoff, no FAQ turn without an approved answer, and no booking attempt left uncompleted | Script; overstates (see below) |
| Booking completion | 78% of booking-intent calls | **Partial** | Share of calls that tried to book and got a confirmation (ADR-036 milestones; also alerted on) | Script + alert; not "PMS-written, no human touch" (see below) |
| Wrong-booking rate | 1.9% (human audit) | **Not measurable** | Needs a human audit of real bookings against a real PMS | Post-MVP |
| Emergency escalation | 2.6% of after-hours calls, zero misses | **Partial** | Share of calls with an emergency turn; "zero misses" is enforced by E-01 at 100% in the Launch Gate | Script + Launch Gate |
| Latency | p50 740 ms · p95 1,450 ms (bar: < 800 / < 1,500 ms) | **Yes** | `latency_ms` on every turn; p95 also alerted on | Script + alert. Measured on GCP (2026-12-16): every model turn misses the bar — dialog p50 ≈ 7.4 s, FAQ p50 ≈ 16 s (KNOWN_GAPS §16) |
| Eval pass rate | 91.2% overall · 100% must-pass (380 scenarios, 46 must-pass) | **Yes, on a smaller set** | `python -m eval.run_evals`: 96% global, 100% on the 3 must-pass scenarios | Launch Gate in CI; 3 of 25 scenarios automated (KNOWN_GAPS §10) |
| Cost per handled call | $0.26 avg (~$0.95 per booked appointment) | **Yes, estimated** | Each call's running `call_spent_usd`; per booked call = total spend / completed booking calls | Script; prices come from `var.model_prices_usd_per_mtok` |

## What each partial measurement cannot claim

- **Containment overstates.** It only sees handoffs the app itself
  decides: emergencies, the per-call budget, a request for a person
  outside a booking (`route: "handoff"`), and booking dialogs that ended
  without a confirmation (not found, ambiguous, inactive, caller exit...).
  Cancel and reschedule handoffs (`handoff_cancel` / `handoff_reschedule`)
  and callers who simply hang up are not counted. Real containment needs
  the call's end state from telephony.
- **Booking completion is "confirmation issued", not the PRD's definition.**
  The PRD counts appointments written to the PMS with no human touch. Here
  the caller is identified against the `patients` registry and books a
  time from a demo calendar (ADR-038), but the confirmation comes from the
  FakeBookingWriter on GCP (the real PMS is out of scope). So the honest
  reading of this build's booking completion is an upper bound until PMS
  write-back exists. The number is still useful for INC-123: a drop in it
  is a regression, whatever its absolute level. A booking call is now
  several turns; `booking_step` on each turn shows where calls stop
  (identification, offers, or the write).
- **Booking completion only sees calls the intent agent routed to
  booking.** One that hears "I'd like a cleaning appointment" as a question
  removes the call from both sides of the ratio (KNOWN_GAPS §3).
- **Emergency share has no after-hours split.** The baseline is a share of
  after-hours calls; the app has no practice hours, so the script reports
  it over all calls. The share itself is a volume number, not a quality
  target; the quality target ("zero misses") is the E-01 must-pass.
- **Eval pass rate is on 3 scenarios, not 380.** The 96% global includes
  the deliberately degraded practice in E-24; must-pass is 100% in every
  CI run. The other 22 scenarios are inventoried, not automated
  (KNOWN_GAPS §10).
- **Cost is an estimate** from token counts and configured prices. Turns on
  a model with no configured price count as $0 and the script warns. A
  failed model call that fell back records no usage (KNOWN_GAPS §11).
- **Sessions are per Cloud Run instance** (KNOWN_GAPS §11): a call that
  moves to another instance counts as two calls, which inflates the call
  count and deflates per-call cost.

## Where each metric is alerted on

| Metric | Alert (`infra/monitoring.tf`) |
| --- | --- |
| Booking completion | `booking_completion_drop` — under 70% of booking calls completed over 6 h, with at least 10 calls |
| Latency | `turn_latency_p95` — p95 over `latency_p95_alert_ms` in 5 min |
| Cost | `turn_cost_anomaly` (per turn), `call_budget_exceeded` (per call), `turn_volume_spike` |
| Model health | `model_fallbacks` |
| Booking integrity (INC-104) | `booking_ledger_stuck` — any `complete_failed` or `stale_pending` ledger token in 5 min; resolved by hand (RUNBOOK §7.1) |
