# Success Metrics

Updated 2026-12-30 · The targets come from the
[PRD](<Healthcare AI Front Desk Orchestrator — PRD.md>)

How each target of the reference case is measured in this build, and what the
number can and cannot prove.

**There is no real traffic.** Every number comes from tests: the evaluation or
calls made by hand. This document shows that the measurement exists and is honest
about its limits, not that the results match a real practice.

## Get the numbers

```bash
gcloud logging read 'jsonPayload.event="turn_telemetry" OR jsonPayload.event="call_booking_milestone"' --freshness=7d --format=json > logs.json
python3 -m scripts.success_metrics logs.json
```

The script groups the turns by call and compares each metric with its target. It
reads no phone numbers and nothing the caller said. The result mixes chat and
phone. To see phone calls only, add this at the start of the filter, with the two
events in parentheses:

```
resource.labels.service_name="healthcare-ai-front-desk-voice-dev" AND ( ... )
```

With fewer than 30 calls the percentages mean little, and the script says so.

## Each metric

| Metric | Reference case | Can it be measured here? | How |
| --- | --- | --- | --- |
| Answer rate | 99.3% in 20 s | **No** | Needs real phone traffic |
| Containment: no person needed | 71% | **Estimate** | Calls without an emergency, a handoff, an unanswered question or an unfinished booking |
| Booking completion | 78% | **Partly** | Calls that tried to book and got a confirmation |
| Wrong bookings | 1.9% | **No** | Needs a person to review real bookings |
| Emergencies | 2.6% of after-hours calls, no misses | **Partly** | Share of all calls. "No misses" is checked by E-01 on every push |
| Latency | p50 740 ms, p95 1,450 ms | **Yes** | Time of each turn |
| Evaluations | 91.2% overall, 100% must-pass (380 scenarios, 46 must-pass) | **Yes, a smaller set** | `python -m eval.run_evals`: 3 of its scenarios and one of our own |
| Cost per call | $0.26, or about $0.95 per booking | **Estimate** | Tokens and the prices you configure |

For latency the script compares with the PRD's quality bar (p50 under 800 ms, p95
under 1,500 ms), not with the reference numbers.

## Results so far

| Metric | Result | Meets the target? |
| --- | --- | --- |
| Must-pass evaluations | 100%: E-01, E-24, E-25 and E-26 (2026-12-30) | Yes, on 3 of the 25 reference scenarios and one of our own |
| Latency, booking turns | p50 ≈ 7.4 s, slowest 18.6 s (first version, 14 turns) | **No** |
| Latency, questions | p50 ≈ 16 s, p95 ≈ 25 s (first version, 17 turns) | **No** |
| Latency, current version | 1.4–2.3 s until the reply was sent (one call, 5 turns, 2026-12-30). Too few for percentiles | **No**, in that call |
| Containment, booking completion, cost | Not calculated: too few calls on GCP | Unknown |

The evaluation also prints "global pass rate: 96%". That is made-up data of the
E-24 scenario, which includes a practice that fails on purpose. It is not the
quality of this agent, and it must not be compared with the 91.2%.

## What each number does not say

The first two points were checked with seven sample calls on the local version
(2026-12-29).

- **Containment looks better than it is.** A cancellation or a reschedule goes to
  staff, but counts as solved without a person. A caller who hangs up after a
  question counts as solved too.
- **Booking completion counts every start.** A caller who hangs up, or who says
  "no thanks, bye" at the end, counts as a failed booking.
- **"Booked" means that a confirmation exists,** not that a real practice system
  has the appointment: the calendar is simulated.
- **A request to book that was taken for a question is not counted** on either
  side. The number would not drop, even though bookings are being lost.
- **Emergencies are a share of all calls.** The app does not know the practice's
  hours, so it cannot separate after-hours calls. This is a volume, not a target.
- **Latency is the time inside the app.** On the phone the caller also waits for
  speech recognition, the voice and, in `gather` mode, the pauses between
  requests.
- **Cost covers the models only.** It leaves out Twilio, Cloud Run, Cloud DLP,
  search and storage. A model without a price counts as $0, and the script warns
  about it. A failed attempt is not counted.

## Alerts

They watch the main service, not the voice service. All thresholds can be changed
in `terraform.tfvars`.

| What | Fires when | Alert in `infra/modules/gcp/monitoring.tf` |
| --- | --- | --- |
| Booking completion | Under 70% in 6 h, with 10 calls or more | `booking_completion_drop` |
| Latency | p95 over 1,500 ms in 5 min | `turn_latency_p95` |
| Cost per turn | p95 over $0.01 in 5 min | `turn_cost_anomaly` |
| Cost or length of a call | A call passes $0.50 or 60 turns | `call_budget_exceeded` |
| Volume | More than 200 turns in 5 min | `turn_volume_spike` |
| Models | More than 3 fallbacks in 5 min | `model_fallbacks` |
| Stuck booking | Any stuck token | `booking_ledger_stuck` ([what to do](RUNBOOK.md#9-a-stuck-booking)) |

The latency alert uses the target, which is not met today, so it can fire in
normal use.

## To measure this properly

1. Calculate latency again on the current version, with 30 turns or more.
2. Count cancellations and reschedules as handoffs in the script.
3. Automate more of the 22 remaining scenarios.
4. With a real practice system: review a sample of bookings by hand.
5. With real phone traffic: use Twilio's call records for the answer rate and the
   callers who hang up.
