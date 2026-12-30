# Known Gaps

Updated 2026-12-30 · Image v36 is deployed on Google Cloud, with its infrastructure

What is missing, simulated or not verified, stated openly. The design and its
decisions (ADR) are in the
[blueprint](<Healthcare AI Front Desk Orchestrator — Architecture Blueprint.md>),
and the commands are in the [runbook](RUNBOOK.md).

**The most important ones**

1. The calendar and the text messages are simulated: there is no real practice
   system (PMS) or SMS delivery.
2. Speed: writing the booking took 5 s against a target of 1.5 s per turn. It moved
   to Firestore (ADR-061): 0.6 s in one real call.
3. By phone, only two bookings and one emergency were completed in real calls.
4. "I'm connecting you" is only a message: no call is transferred to a person.
5. 22 of the 25 reference scenarios are not automated.
6. AWS (Phase 2) has not been started.

## 1. What has been verified

| Part | Tests (CI) | On GCP |
| --- | --- | --- |
| Questions, emergencies and booking by chat | Yes | Yes, reported by the owner (v22, 2026-12-29) |
| No second booking on a repeated or parallel "yes" | Yes | Yes (v18, reported by the owner) |
| Approved content and Vertex AI Search | Yes, with stand-ins | Yes: v1 was published and answers come from it |
| Current call flow: keypad code, name as backup, closing (ADR-062, 064) | Yes, simulated | A booking with the code, to the goodbye, once (2026-12-30). **Not yet**: a booking with the name, and the transfer offer |
| Phone call, trial account (`gather`) | Yes | Yes: a full call (2026-12-30) |
| Full booking by phone | Yes, simulated | Yes, once: 1 min 58 s (2026-12-30) |
| Emergency by phone | Yes, simulated | Yes, once: recognized in 1.9 s (2026-12-30) |
| Patients' data apart, and requests for other people's data refused (ADR-067) | Yes, simulated | Deployed and tested, reported by the owner (v36, 2026-12-30). How many phrases are refused is not recorded |
| Libraries with exact versions and hashes (ADR-068) | Yes | Yes: v36 is deployed, reported by the owner. Its scan found nothing high or critical with a fix |
| ConversationRelay | Yes, simulated | **No**: needs a paid Twilio account |
| Incoming SMS (`/twilio/sms`) | Yes, simulated | **No** |
| Model Armor blocking an attack | Yes, with a stand-in | **Not recorded** |
| Sessions deleted by Firestore after 24 h | The date is set | Requested; the result is not recorded here |
| Backup when a model fails | Yes | Yes, on the previous version (2026-12-15) |
| Backup when the booking tools fail | Yes | **No** |
| Open Dental client | Yes, against a simulated server | **No** |

"Reported by the owner" means that no output is kept in this repository.

## 2. Practice system (PMS)

- Appointments go to an in-memory calendar and disappear when the instance
  restarts. The ledger in Firestore keeps the token and the confirmation.
- Open times are a fixed weekday grid, not a real schedule. With Open Dental
  configured, no times are offered and the call goes to staff.
- Only Open Dental has a client. It covers 44% of the reference locations;
  Dentrix and Eaglesoft have no public API to test with (ADR-015).
- Cancel and reschedule go to staff. Nothing is changed in any system.
- The BigQuery tables `pms_appointments` and `turn_telemetry` exist, but no code
  writes to them.
- A booking left `pending` by a crash is resolved by a person ([runbook](RUNBOOK.md#9-a-stuck-booking)). Its alert has never fired on GCP.

## 3. Conversation and identification

- **English only.** A caller who speaks another language is not understood.
- **The proof is weak.** Whoever has the code, or knows a patient's full name and
  birth date, can book as them. It is enough to book, because the agent reveals no
  medical data. A phone that hides its number has no daily limit of searches, only
  three codes and two names per call.
- **The name must match the record exactly**, except for capitals and accents. It
  depends on what Twilio understands, so an unusual name may end with staff.
- **A name is kept only in memory** between two turns. If the next one reaches
  another instance, the agent asks for it again.
- **Repeated patients.** The same person registered under another spelling is not
  detected, and could then book the same visit twice.
- **Patients and bookings are in two databases** (BigQuery and Firestore), joined by
  `patient_id`. Seeing both takes two queries, and nothing enforces the link.
- **The reservation number may repeat.** It comes from the simulated calendar, which
  starts again with each instance.
- **Twilio sees the code.** Its own call records may keep the keys pressed.
- **Closed list of reasons.** Anything else books a general visit.
- **New patients** go to staff. Records are added by hand and are not synced with
  any system.
- **The transfer is real only with `staff_phone_number`.** Without it, the agent
  says that no one can answer in this demo, and hangs up. It has not been tried on a
  real call, and Twilio's page lists dialing a number as blocked on trial accounts. A chat has no transfer at all, only the message.
- **Trial calls are tight:** 10 requests each. A booking uses about 6 with the code
  and 8 with the name, so few questions fit.

- **Whoever has a patient's code is taken for that patient.** With the name and birth
  date only, a caller can book but does not hear about an existing appointment
  (ADR-067). Even so, "I found your record" tells that the person is a patient.
- **Asking about your own appointment** ("When is my appointment?") is not supported:
  without the model, it starts a new booking.

## 4. Safety

- **Requests for other people's data: some wordings are not recognized** (ADR-067). The
  fixed rules caught 8 of 12 phrases that they were not written for. The model is the
  second layer and has not been measured on GCP yet (`scripts/privacy_check.py`). A
  request that nobody recognizes gets no data, only a less clear answer.
- Fixed rules check every turn before any model, and either one can escalate
  (ADR-055). **An emergency described in words the rules do not know depends on
  Gemini**, and is missed if both models fail.
- The rules prefer to escalate too much: "do you treat trauma?" goes to a
  person.
- One emergency was recognized in a real call (2026-12-30). How often the rules and
  the model catch one on GCP is not measured.
- Whether the emergency list is clinically complete needs a clinician. No test
  can prove it.
- Without the model, the agent also understands fewer answers and asks one thing
  at a time. Outside a booking, "I want to talk to a person" is answered as a
  question.

## 5. Speed

The target is p50 under 800 ms and p95 under 1,500 ms. It is not met.

| Measured on GCP | Result |
| --- | --- |
| First version, booking turns (14) | p50 ≈ 7.4 s, slowest 18.6 s |
| First version, questions (17) | p50 ≈ 16 s, p95 ≈ 25 s |
| v20, the emergency check alone (10 turns) | 1.7–2.9 s on most, with peaks of 6.6, 10.4 and 19 s |
| v20, writing the booking | 4.5 s |
| Two calls before the faster one (2026-12-30, 8 turns) | 1.3–17.1 s; the emergency check took 2.9 s on average |
| One full booking by phone (2026-12-30, 6 turns) | 0.9–1.3 s on five; 6.1 s on the last, 5.0 s of it writing the booking |
| One booking with the patient code (2026-12-30, 5 turns) | 1.4–2.3 s until the reply was sent; 0.6 s to write the booking |

These times do not include Twilio's speech recognition or the voice.

- Newer versions call fewer models (ADR-050, ADR-051). The owner reports a faster
  chat, but the percentiles have not been calculated again.
- The cause of the peaks is not known.
- Model calls have no time limit: a slow one is not replaced by the backup.
- The lighter model answers first since ADR-059. One call since then
  was much faster, too few turns for percentiles. How well it catches emergencies
  that the rules do not know is not measured yet on GCP.
- Starting an instance took about 30 s on GCP, against 6 s locally. The cause is
  not known.

Next steps, by expected gain: a time limit per model call, one instance always on
(costs money while idle), and a voice stack that
speaks while it thinks.

## 6. Phone calls (Twilio)

- **A trial account sends no signature** (seen in a real call), so the test uses
  a secret key in the address (ADR-053). Whoever has the address can imitate
  Twilio, and it appears in the private request logs. Turn the voice service off
  after each test.
- **Trial limits:** 10 requests or 10 minutes per call. The greeting and each
  answer use one, plus one for every 3.5 s of waiting, so a slow booking can be
  cut off.
- **The pause before each reply is about 2.4 to 3.3 s** (one real call, 2026-12-30, 5
  turns): 1 s of silence, the least that Twilio takes, and 1.4 to 2.3 s until the
  reply is sent. The emergency check is the longest part, about 0.7 s. A talk without
  pauses needs ConversationRelay, which a trial account blocks.
- **A caller who pauses for over 1 s may be cut off** (2 s for the name and birth
  date). The agent then asks for what is missing.
- **A real call was ended by a trial limit** (2026-12-30). The owner understood 2
  minutes; Twilio's page says 10 minutes and 10 requests. Which one it was is not
  confirmed.
- **The generative voice is a paid extra.** Twilio charges it per character, about
  0.15 USD per call by estimate, and the budget per call does not count it.
- **Gemini Live** (ADR-060) is off: it records each reply first, up to 5 s. The
  model retires on 2027-03-31.
- **Twilio waits 5 s.** The service must be awake before the call.
- A caller's number can be faked. The phone list keeps strangers out, but does
  not prove who calls.
- `gather` keeps slow turns in memory, so it works with one instance only.
- The alerts watch the main service, not the voice service.
- Silence is not logged: Twilio sends nothing when the caller does not speak. A
  question with no answer after it is the only sign.
- With ConversationRelay, it is not known if Twilio finishes the last sentence
  before hanging up. It matters most in an emergency.
- The local option with ngrok has not been tried on a real call.

## 7. Text messages and consent

- The consent check is real. **Delivery is simulated** (`sms_delivery:
  "simulated"`): `sms_sent: true` means that consent passed, not that a text
  arrived.
- Real delivery needs a provider, carrier registration in the US, opt-out
  handling and delivery reports.
- Consent records keep the phone number and have no expiry date.

## 8. Practice content

- **Approving is publishing.** The only automatic check is that the document is
  not empty.
- Approval is a manual copy, with no record of who reviewed it.
- A failed weekly job alerts no one.
- Going back takes two steps. If the bad version stays in `approved/`, the next
  Monday run publishes it again.
- There is one practice and one document. Search quality was checked by hand,
  not measured.

## 9. Security

- **No user login in the API.** The main service is private, but anyone allowed
  to call it can also change which content is live and use the MCP tools as any
  patient.
- **The agent and the data are apart by permissions, not by network** (ADR-067), and in
  the same project. The agent's account could still try many codes, one at a time. The
  ingest job's account can still read the consent table, which holds phone numbers.
- **The image's system packages have known problems without a fix** (Trivy, 2026-12-30,
  image v33): 22 vulnerabilities rated high in Debian, none critical. The scan before
  each release stops only for the ones that have a fix.
- **The base image and the system packages are not pinned**, only the Python libraries
  (ADR-068). `pip` has an exact version without a hash; it is used to build and then
  removed.
- **The monthly update of the libraries is done by hand**, and its command has not been
  tried yet. `pytest` 8.3.4 has a medium problem (CVE-2025-71176): it is used only for
  tests and is not in the image.
- **Nothing warns between releases** about a new problem in a library, and the CD
  workflow does not scan the image.
- **Patient codes are stored as they are.** Someone who can read the table can use
  them, but it does not say whose they are.
- **Not ready for real patients.** Gemini uses the `global` address, not a US region;
  its caching was not configured, and no BAA is signed. See the table in the
  [README](../README.md#security-privacy-and-us-rules).
- **The patient hash has no secret key.** Whoever reads the table could test guessed
  names and birth dates against it (ADR-064).
- Limits per phone and per IP are kept in memory, per instance, and an IP can be
  faked. The limit per instance does not depend on it.
- The public edge (ADR-020) is written but was never applied. VPC Service
  Controls (ADR-021) need a Google Cloud organization.

## 10. Cost and monitoring

- Cost is an estimate from tokens and the prices you configure. A model without a
  price counts as $0, and a failed attempt is not counted.
- Turns that run at the same time can go slightly over the cost limit of a call.
  The limit of turns is exact.
- A client that never sends back the `call_id` starts a new call each turn, so
  only the general limits apply.
- The booking alert uses a fixed 70%, needs 10 calls, and does not see a request
  to book that was taken for a question.
- Only the per-call budget alert has fired on GCP. The others are applied but not
  tested on a real problem.
- Only two model versions are verified, each the backup of the other. Retirement
  dates are tracked by hand.
- The success metrics have known biases: containment counts a cancellation sent to
  staff as solved ([details](SUCCESS_METRICS.md#what-each-number-does-not-say)).

## 11. Tests and delivery

- Only the three highest-risk scenarios of the reference case are automated: E-01,
  E-24 and E-25 (ADR-006), plus our own E-26 (ADR-067).
- CI uses stand-ins. A problem that appears only with real services passes CI.
  The evaluation with a real model has never been run.
- **CI does not validate Terraform now.** `.github/workflows/ci.yml` runs in
  `infra/`, which has no root module. Its `working-directory` must be
  `infra/environments/gcp/us-central1`.
- `main` needs a GitHub rule that requires CI before merging.
- Automatic deploys update the main service and the content job, not the voice
  service. There is no approval step or test after the deploy.
- Automatic deploys were verified on the previous version (2026-12-16), not yet
  with LangGraph.

## 12. AWS

Not started. GCP is validated by chat and phone, so it can begin. Still to be decided: the
region, the models, and what replaces Cloud DLP and BigQuery.

## Closed since the first version

| Gap | How it was closed |
| --- | --- |
| Models retired without anyone noticing | Pinned backup and an alert (ADR-022, 030) |
| A request to cancel booked a new visit | It goes to staff (ADR-025) |
| Patients identified by phone number only | A patient code, with name and birth date as the backup (ADR-062, 064) |
| Publishing a version twice duplicated its content | Fixed document ids (ADR-044) |
| Call sessions lost when the instance changed | Firestore with a 24 h expiry (ADR-043) |
| The app could write practice content on GCP | It only reads the index; the job writes it (ADR-044) |
| Office hours blocked as medical advice | Clearer instructions for the last check (v20) |
| Gemini alone decided most emergencies | The rules run first on every turn (ADR-055) |
| Everything was asked again, even if already said | The booking uses what the caller said (ADR-051) |
| No way to receive real calls | A limited voice service (ADR-052) |
| The agent could read the whole patient table | It calls functions that find one patient (ADR-067) |
| Trivy checked 1 of 133 libraries, and each image could bring others | Exact versions with hashes, and a scan of each image (ADR-068) |
| `pip` left an old `setuptools` in the image (CVE-2025-47273) | `pip` is removed after the build (ADR-068, image v36) |
| The name or the reason was lost when said together | Longer listening and a better reader (ADR-057, image v28) |
