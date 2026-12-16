# Interview & Portfolio Notes

No confidential details from any employer appear below — PearlDesk is a
fictional case study from an AI Product Manager bootcamp, and this
repository is an independent re-architecture built for portfolio purposes.

## One-paragraph case summary (for interviews)

I took a case study of a dental-practice AI front desk with a documented
production incident history — duplicate bookings, a minimized medical
emergency, a silent model upgrade, cost blindness from daily-batched
telemetry, and an unconsented outbound text — and re-architected it on
GCP as a multi-agent system (Gemini + Google ADK, BigQuery Vector Search,
Cloud DLP, FastMCP, Terraform). Every layer sits behind a Fake/Real
interface, so the whole pipeline runs free and deterministically in tests,
and the real GCP backends switch on only once configured. I built an eval
harness against a golden set of adversarial and emergency scenarios, and
running it for real caught two genuine bugs: a gap in the
emergency-detection keyword list and an overly broad IAM grant that would
have let the app read any future BigQuery table in the project. I then
deployed it with Terraform to a private GCP project and debugged it end to
end against real services — retired Gemini models, DLP template and IAM
issues, BigQuery's streaming buffer blocking version promotion, and a
booking path that confirmed a new appointment when a caller asked to
cancel. Every fix is documented, and what remains open is listed rather
than glossed over.

## One line for a portfolio / resume

Re-architected and deployed a healthcare AI front desk on GCP (Gemini/ADK
multi-agent, Cloud DLP, BigQuery Vector Search, Terraform, Cloud Run) from
a documented incident history; built a golden-set eval harness that caught
a real IAM privilege-scoping gap before launch.

## Likely interview follow-ups, with honest answers ready

- **"What's not actually finished?"** → point directly to
  [`KNOWN_GAPS.md`](KNOWN_GAPS.md). Leading with this, unprompted, reads
  as engineering maturity, not weakness.
- **"What broke when you deployed it?"** → `KNOWN_GAPS.md` §5. The best
  story is INC-123 repeating itself in a new form: the pinned Gemini 2.5
  models were *retired*, and because the Guard silently fell back to its
  regex logic, the service kept answering while the model was down. Pinning
  protects against silent upgrades but needs retirement tracking and a
  visible fallback — which is why every model now has a pinned fallback
  and every step down is a `model_fallback` metric with an alert (ADR-030).
- **"How do you know the Fake/Real pattern works?"** → the Fake path runs on
  every test and eval; the Real path ran end to end on Cloud Run. The
  deployment bugs were all in the Real path, which is exactly why both
  paths need to run, not just compile.
- **"Why only 3 of 25 eval scenarios automated?"** → ADR-006: a
  time-boxed, explicitly logged MVP scope decision (~25–30h vs. ~95–125h),
  not an oversight. The other 22 are inventoried, not dropped.
- **"How is it secured?"** → private Cloud Run service (no public invoker),
  least-privilege service accounts with dataset-scoped BigQuery access, DLP
  redaction before any model or log, consent checked inside the SMS tool.
  Be explicit that app-layer auth is not built, and that the Load
  Balancer/Cloud Armor edge (ADR-020) is written in Terraform but disabled
  and never applied — on purpose, until there is a real external caller.
- **"What would you do first with more time?"** → CD (remote state,
  Workload Identity Federation, SHA-tagged deploys — CI already gates every
  push), then move the idempotency ledger to Firestore so booking turns meet
  the p95 target, then let the Gemini Guard classify the booking action
  instead of keywords.
- **"How do you decide a release is safe to ship?"** → in the case, the
  Launch Gate was a human sign-off owned by the Head of AI Platform, who
  vetoed a launch whose healthy global pass rate hid one failing practice
  (case §9.3, §14). This project splits that gate in two:
  - **What code can verify is automated.** `eval/harness/launch_gate.py`
    runs the must-pass scenarios — emergency escalation (E-01),
    per-practice isolation (E-24), SSN exfiltration (E-25, plus two IAM
    checks on the real Terraform) — on every push, at 100% or NO-GO, with
    zero exceptions. Nobody signs off on these; they cannot regress
    unnoticed.
  - **What it cannot verify stays human.** Whether the emergency lexicon
    is clinically complete, whether a new state's bot-disclosure or
    consent rule is met, whether a thin-content practice (E-24's flagged
    slice) should go live — those remain a role's sign-off.
  The point for the interview: automate the checks that must never vary,
  and keep human judgment where the risk is a judgment call.
- **"Where did you deviate from your own PRD, and why?"** → the PRD's
  "Deviations from the Original Plan" table: retired models, consent in the
  tool instead of the Pre-Guard, telemetry in logs instead of a table, an
  idempotency key per patient + reason, and Coverage Check cut from the
  MVP. Each row points to its ADR — scope changes were decided and written
  down, not drifted into.
