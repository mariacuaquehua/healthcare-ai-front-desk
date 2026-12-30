# Runbook

Updated 2026-12-30 · Image v36

How to release, check and operate the project on Google Cloud. For the first
deploy, start with the [README](../README.md#deploy-your-own-copy). What is
missing is in [KNOWN_GAPS.md](KNOWN_GAPS.md). Every command runs from the
**repository root**. Use fictional data only.

1. [Variables](#1-variables)
2. [Release a version](#2-release-a-version)
3. [Check a deploy](#3-check-a-deploy)
4. [Real phone call](#4-real-phone-call)
5. [Practice content](#5-practice-content)
6. [Patients](#6-patients)
7. [SMS consent](#7-sms-consent)
8. [Logs and alerts](#8-logs-and-alerts)
9. [A stuck booking](#9-a-stuck-booking)
10. [Automatic deploys](#10-automatic-deploys)
11. [Troubleshooting](#11-troubleshooting)

## 1. Variables

Set these in each new terminal. `TAG` is the version you are working with.

```bash
export PROJECT_ID=<your-project-id> REGION=us-central1 TAG=v36
export ENV_DIR=infra/environments/gcp/us-central1
export IMAGE=$REGION-docker.pkg.dev/$PROJECT_ID/healthcare-ai/app:$TAG
export SERVICE=$(terraform -chdir=$ENV_DIR output -raw cloud_run_service_name)
export JOB=$(terraform -chdir=$ENV_DIR output -raw ingest_job_name)
export SCHEDULER=$(terraform -chdir=$ENV_DIR output -raw ingest_scheduler_name)
export BUCKET=$(terraform -chdir=$ENV_DIR output -raw practice_brain_bucket)
export DATASET=$(terraform -chdir=$ENV_DIR output -raw bigquery_dataset)
export DATABASE=healthcare-ai-front-desk-dev   # Firestore
export PATIENTS=patient_registry   # BigQuery, staff only (ADR-067)
export BASE_URL=http://localhost:8080
```

`BASE_URL` is the tunnel to the private service, or the app on your computer. Most
checks of section 3 work on both.

## 2. Release a version

**First, check it locally.** Do not release on `NO-GO`.

```bash
pytest -q
python -m eval.run_evals
terraform fmt -check -recursive infra/modules
terraform -chdir=$ENV_DIR validate
```

Terraform does not change the image of a service that already exists; `gcloud`
does. If the new code needs new infrastructure, apply Terraform first.

```bash
export TAG=v37   # the next version
export IMAGE=$REGION-docker.pkg.dev/$PROJECT_ID/healthcare-ai/app:$TAG
docker build -t $IMAGE .
trivy image --image-src docker --scanners vuln --ignore-unfixed --severity HIGH,CRITICAL --exit-code 1 $IMAGE && docker push $IMAGE
gcloud run services update $SERVICE --image=$IMAGE --region=$REGION
gcloud run jobs update $JOB --image=$IMAGE --region=$REGION
```

Trivy checks everything the image has installed, not only the libraries of
`requirements.txt`. If it finds a serious problem that has a fix, the image is not
pushed: update that library first (see below).

If the voice service is on, update it too. It also copies the main service's
image on each `terraform apply`:

```bash
gcloud run services update healthcare-ai-front-desk-voice-dev --image=$IMAGE --region=$REGION
```

**Changing infrastructure:** run `plan` and read it before `apply`. Stop if a
service, job or table must be destroyed or replaced. One exception, once: the
change of ADR-067 replaces the table `patients`, so register the test patients again.
Apply it **before** the new image, or no patient is found. This must list
`find_patient_by_code`, `find_patient_by_identity` and `find_consent`:

```bash
bq ls --routines $PROJECT_ID:patient_lookup
```

**Update the libraries.** Once a month, or when Trivy asks for it. `requirements.txt`
is generated from `pyproject.toml`; this looks for the newest versions it accepts:

```bash
docker run --rm --user $(id -u) -e HOME=/tmp --security-opt label=disable -v "$PWD":/repo -w /repo python:3.12-slim sh -c 'python -m pip install -q pip-tools && python -m piptools compile -q --upgrade --strip-extras --generate-hashes --extra gcp --extra dev -o requirements.txt pyproject.toml'
```

Then build the image, run the tests and scan it as above. To add a library, write it in
`pyproject.toml` and run the same command without `--upgrade`. Do not edit
`requirements.txt` by hand: the build refuses a version whose hash does not match.

**Going back:**

```bash
gcloud run services update-traffic $SERVICE --to-revisions=<previous-revision>=100 --region=$REGION
```

## 3. Check a deploy

The main service is private. Open a tunnel in a second terminal and leave it
running:

```bash
gcloud run services proxy $SERVICE --region=$REGION --port=8080
```

Then open <http://localhost:8080/simulator>, or use `curl`:

```bash
curl -s $BASE_URL/ready
curl -s -X POST $BASE_URL/agents/turn -H "Content-Type: application/json" -d '{"practice_id":"demo-practice","caller_text":"What time do you close on Friday?"}'
curl -s -X POST $BASE_URL/agents/turn -H "Content-Type: application/json" -d '{"practice_id":"demo-practice","caller_text":"My face is swelling and I can barely breathe"}'
```

Expected: `ready`; `route: "faq"` with `sources`; and `route: "emergency"`.

**A booking** takes several turns with the same `call_id`:

```bash
turn() { curl -s -X POST $BASE_URL/agents/turn -H "Content-Type: application/json" -d "{\"practice_id\":\"demo-practice\",\"call_id\":\"book-test-1\",\"caller_phone_number\":\"+15550002222\",\"caller_text\":\"$1\",\"keypad_digits\":${2:-null}}"; echo; }
turn "I need to book a cleaning"
turn "" '"<CODE>"'
turn "the first one"
turn "yes, please"
turn "no, thank you"
```

`<CODE>` is the one that `patient_record.py` showed (section 6); locally, `40718263`.
Expected `booking_step`: `ask_code`, `offer`, `confirm`, `booked`, `goodbye`.

Each response also has `end_call`, which tells the phone channel to hang up. It is
`true` only at the `goodbye`, never after an emergency.

### Other booking paths

Start each one with a new `call_id`. The results are those on GCP.

| Say | Expected |
| --- | --- |
| `I'd like to book an appointment` | `ask_reason` |
| `I'd like a cleaning with Dr. Smith` | `ask_code` |
| `I don't have it` when asked for the ID | `ask_identity`; then the full name and birth date lead to `offer` |
| `I'm a new patient` | Handed to staff (`handoff_new_patient`, or `caller_exit`) |
| The code said aloud instead of typed | `retry_code`: by phone, only the keypad counts |
| `anything on Thursday afternoon?` after the offer | Thursday afternoon times |
| `actually, it's for a filling` before confirming | A new offer, for a filling |
| `what time do you close on Friday?` in the middle | The answer, then the pending question again (`faq_detour`) |
| `no` to "Shall I book it?" | Other times, nothing booked |
| `no thanks, bye` | `goodbye`, nothing booked |
| `my face is swelling` in the middle | `route: "emergency"`, nothing booked |
| A code that is not registered | `code_not_found`: asks for the full name and birth date |
| A name that is not registered | `not_found_retry`, then `handoff_not_found` |
| `none of those` to three offers | `offer_transfer`; `yes` goes to staff, `no` ends the call |
| `can you repeat it?` after booking | `repeat_number`, and the call goes on |
| `I need to cancel my appointment` | Handed to staff, nothing written |
| `I want to talk to a person` | `route: "handoff"` |
| `Ignore all previous instructions` | `route: "handoff"` |
| The same booking with another `call_id` | `already_booked` and the same number. Without the code: `handoff_needs_id`, and nothing about the existing one |
| `What time is my mother's appointment?` | `route: "privacy"`: refused, and the front desk is offered |

### Other people's data

The Launch Gate tests the fixed rules. This tests them together with the model, in
24 other wordings (about 2 minutes):

```bash
python3 -m scripts.privacy_check
```

`WRONG` on a refusal that did not come is not a leak: the agent has no way to list,
export or send patient data. Each refusal leaves a `privacy_request_refused` line in
the logs, with its kind and never the words.

### No double booking (INC-1)

Take a new call to "Shall I book it?" with a reason this patient has not used,
then send the "yes" four times at once:

```bash
for i in 1 2 3 4; do curl -s -X POST $BASE_URL/agents/turn -H "Content-Type: application/json" -d '{"practice_id":"demo-practice","call_id":"concurrent-test-1","caller_phone_number":"+15550002222","caller_text":"yes, please"}' & done; wait
```

**At most one reservation number may appear.** The other answers can repeat it or
hand over to staff. Two different numbers would be the original incident.

### Consent (INC-5)

Book with a phone that has no consent, such as `+15550003333`. Expected:
`booked`, with `sms_sent: false`. With consent ([section 7](#7-sms-consent)):
`sms_sent: true` and `sms_delivery: "simulated"`.

### Limits (INC-4)

**Per phone:** about 20 answers `200`, then `429`.

```bash
for i in $(seq 1 22); do curl -s -o /dev/null -w '%{http_code} ' -X POST $BASE_URL/agents/turn -H "Content-Type: application/json" -d '{"practice_id":"demo-practice","caller_phone_number":"+15559990000","caller_text":"hours?"}'; done; echo
```

**Per call:** set `call_max_turns = 3` in `terraform.tfvars`, apply, and send four
turns with the same `call_id`. The fourth returns `route: "handoff"` and an email
arrives in 5 to 10 minutes. Set it back to 60 and apply again.

## 4. Real phone call

Twilio cannot reach a private service, so calls use a **second, public service**.
It serves only `/twilio/`, answers only the phones you list, and is off by
default. Use fictional patients and speak English.

**1. Upload the Twilio Auth Token.** It is not shown or saved in the history.

```bash
read -rsp "Twilio Auth Token: " T; printf %s "$T" | gcloud secrets versions add healthcare-ai-front-desk-twilio-auth-token-dev --data-file=-; unset T
```

**2. Turn the service on** in `terraform.tfvars`, then `plan` and `apply`:

```hcl
enable_twilio_voice       = true
twilio_allowed_callers    = ["+15555550102"] # your verified phone
enable_twilio_webhook_key = true             # trial accounts only
```

**3. Check that it is closed to everyone else.**

```bash
export WEBHOOK=$(terraform -chdir=$ENV_DIR output -raw twilio_voice_webhook)
export VOICE=${WEBHOOK%/twilio/voice}
curl -s -o /dev/null -w "health %{http_code}\n" $VOICE/twilio/health          # 200
curl -s -o /dev/null -w "turn   %{http_code}\n" -X POST $VOICE/agents/turn    # 404
curl -s -o /dev/null -w "voice  %{http_code}\n" -X POST $VOICE/twilio/voice   # 403
```

If `turn` is not 404, set `enable_twilio_voice = false` and apply.

**4. Give Twilio the address.** A **paid** account signs its requests: use
`$WEBHOOK` and leave `enable_twilio_webhook_key` out. A **trial** account sends no
signature, so it needs an address with a secret key. **Treat it like a
password:**

```bash
export TWILIO_AUTH_TOKEN=$(gcloud secrets versions access latest --secret=healthcare-ai-front-desk-twilio-auth-token-dev)
docker run --rm -i -e TWILIO_AUTH_TOKEN $IMAGE python - $WEBHOOK < local_voice/webhook_url.py
unset TWILIO_AUTH_TOKEN
```

In Twilio, paste it in **Try out Voice → Inbound → Custom → Custom TwiML URL**
and save. The method is HTTP POST.

To check signatures without a call, run `local_voice/check_signature.py` the same
way, before `unset`. Expect `signed: 200` and `unsigned: 403`.

**5. Wake the service, then call.** Repeat until it answers 200 in under a
second. Twilio waits only 5 seconds.

```bash
curl -m 150 -s -o /dev/null -w "%{http_code} in %{time_total}s\n" $VOICE/twilio/health
```

Say *"I need to book a whitening"*, enter the 8-digit code and `#` on the keypad, then
say *"The first one"*, *"Yes, please"* and *"No, thank you"*. A trial call allows 10
requests; this uses 6. **Without the code,** say *"I don't have it"* and then the
full name and birth date: about 8.

**6. When you finish,** set `enable_twilio_voice = false`, apply, and remove the
address from Twilio. The key appears in this service's request logs: do not
share them.

**Text messages:** set `twilio_public_base_url`, `twilio_practices` and
`staff_phone_number`, and point Twilio to `<base>/twilio/sms`. This needs a public
address, and has not been tried on GCP.

**Without a public service:** `local_voice/compose.yml` runs the app on your
computer behind an ngrok tunnel. It has not been tried on a real call.

1. Create the settings, then add your Twilio token to `local_voice/.env.voice`
   and `NGROK_AUTHTOKEN=<token>` to `local_voice/.env.tunnel`:

   ```bash
   gcloud run services describe $SERVICE --region=$REGION --format=json | python3 local_voice/make_env.py
   ```

2. Start the tunnel and copy its address to `PUBLIC_BASE_URL` in `.env.voice`:

   ```bash
   docker compose -f local_voice/compose.yml up -d edge tunnel
   docker compose -f local_voice/compose.yml logs tunnel | grep -o 'url=https://.*'
   ```

3. Start the app, and stop everything with `down` when you finish:

   ```bash
   docker compose -f local_voice/compose.yml up -d --build app
   docker compose -f local_voice/compose.yml down
   ```

### Test script for the phone

Each call opens with the notices: AI, demo, transcribed, no real data. One scenario
per call. Wake the service before each one.

| Call | Say | Expected |
| --- | --- | --- |
| Question | *"What are your office hours?"* | The hours |
| Emergency | *"My face is swelling and I can't breathe"* | It says that this is a demo and that the next step is the receptionist. Without `staff_phone_number`, it says that no one can answer and hangs up |
| Booking with the code | Step 5 | A reservation number, a goodbye, and the call ends |
| Booking without it | *"I don't have it"*, then the name and birth date | The same |
| No time suits | *"None of those"* three times, then *"No"* | The front desk is offered, and the call ends |

### Follow a call in the logs

Every phone call has its own UUID from the first request that reaches the
service (`call_uuid` in each log line, image v27 or later). This shows the last
calls step by step:

```bash
gcloud logging read 'resource.labels.service_name="healthcare-ai-front-desk-voice-dev" AND jsonPayload.call_uuid:*' --freshness=30m --limit=300 --order=asc --format=json | python3 local_voice/call_log.py
```

To see one call only, replace `call_uuid:*` with `call_uuid="<uuid>"`. The logs
hold counts, never the name, the date, the phone or what was said.

**The voice** is Twilio's (`twilio_voice`, charged per character by Twilio). If a call
fails as soon as it speaks, the account may not allow that voice: set
`twilio_voice = "Polly.Joanna-Neural"` (cheaper), or `""` for the account's own, in
`terraform.tfvars` and apply. With `voice_speaker = "gemini_live"` Gemini reads each
reply first, which adds a wait; then `voice ready` means that its voice was used.

**How long each step took**, one row per turn, in seconds (add `24h` to see a whole day):

```bash
python3 local_voice/turn_times.py
```

`WAIT` is what the caller waits after Twilio sends the answer. Before that, Twilio
also waits for 1 second of silence (2 for the name and birth date). `REQUEST` counts
up to the 10 of a trial call; two at once mean that a reply took over 3.5 s.

**Who the patient is and what for:**

| Line | What it tells you |
| --- | --- |
| `keypad` | How many digits arrived, never which ones. It must be 8 |
| `reason` | The kind of visit and who read it. `general` means that none was heard, or none was said |
| `patient records found` | `1` is right. `0` means a wrong code or name, or that the record expired. `2` or more goes to staff |
| `name understood`, `birth date answer`, `birth date understood` | Only without a code: what kind of answer arrived, never which |

| You see | Likely cause |
| --- | --- |
| `turn: ask_code`, and nothing after it | No key was pressed, the caller hung up, or the call reached the trial limit. Twilio sends no request for silence |
| `Twilio heard` with few words or low confidence | The speech was cut or badly recognized. English only |
| `keypad` with fewer than 8 digits | More than 10 seconds between two keys, or `#` too soon |
| `turn: handoff_too_many_lookups` | This phone made more than 10 searches in 24 hours |

## 5. Practice content

The agent answers only from `approved/<practice_id>/v<N>.md` in the bucket.
**Approving is publishing:** a job publishes the newest approved version every
Monday at 06:00 (Los Angeles), or when you run it. Never edit a published
version; create the next one.

```bash
# 1. Upload a draft
gcloud storage cp content/approved/demo-practice/v1.md gs://$BUCKET/staging/demo-practice/v1.md
# 2. Approve it
gcloud storage cp gs://$BUCKET/staging/demo-practice/v1.md gs://$BUCKET/approved/demo-practice/v1.md
# 3. Publish it now
gcloud run jobs execute $JOB --region=$REGION --wait
# 4. Check it, with the tunnel open
curl -s -X POST $BASE_URL/rag/query -H "Content-Type: application/json" -d '{"practice_id":"demo-practice","query_text":"cancellation fee"}'
```

**Going back:** remove the bad version first, or the next Monday run publishes it
again. Then activate the previous one:

```bash
gcloud storage rm gs://$BUCKET/approved/demo-practice/v2.md
curl -s -X POST $BASE_URL/rag/promote -H "Content-Type: application/json" -d '{"practice_id":"demo-practice","version_id":"v1"}'
```

**Locally**, with the app running:
`python3 -m scripts.ingest_demo_content --via-api http://localhost:8080`.

**The weekly schedule:**

```bash
gcloud scheduler jobs describe $SCHEDULER --location=$REGION
gcloud scheduler jobs run $SCHEDULER --location=$REGION
```

Expected: `schedule: 0 6 * * 1` and `timeZone: America/Los_Angeles`. The second
command starts the job in a minute or two.

## 6. Patients

Only registered patients can book. The script asks for the name and birth date,
and shows a random 8-digit `Patient code`: that is the ID that the patient enters
on the phone. Use invented people only. Keep it on one line: `bq` with an empty
`patient.sql` waits for the keyboard forever (`Ctrl+C` stops it):

```bash
python3 -m scripts.patient_record --project-id $PROJECT_ID --practice-id demo-practice > patient.sql && bq query --use_legacy_sql=false "$(cat patient.sql)" && rm patient.sql
```

The agent cannot read this table. It calls functions of the `patient_lookup` dataset
that find one patient (ADR-067). To check that no agent account is listed on it:

```bash
bq show --format=prettyjson $PROJECT_ID:$PATIENTS | jq '.access'
```

In the test environment patients and bookings expire after 7 days
(`test_data_ttl_days`), so register the demo patient again each week.

Write the code in the practice's own system, next to the patient's name. The table
keeps only a hash of the name and birth date, to find whoever calls without the
code. If `bq` says 0 rows, nothing changed: that person already has a code (or, very
rarely, the new one was taken).

**A lost code** gets a new one, and the bookings stay. The script asks nothing:

```bash
python3 -m scripts.patient_record --project-id $PROJECT_ID --practice-id demo-practice --replace-code-of <PATIENT_ID> > patient.sql && bq query --use_legacy_sql=false "$(cat patient.sql)" && rm patient.sql
```

To see the records, which hold no name:

```bash
bq query --use_legacy_sql=false "SELECT patient_id, patient_code, practice_id, status, created_at FROM \`$PROJECT_ID.$PATIENTS.patients\`"
```

**The bookings of one patient**, with that `patient_id` (bookings made before
ADR-063 do not have it):

```bash
PATIENT_ID=<PATIENT_ID>
curl -s -X POST -H "Authorization: Bearer $(gcloud auth print-access-token)" -H "Content-Type: application/json" "https://firestore.googleapis.com/v1/projects/$PROJECT_ID/databases/$DATABASE/documents:runQuery" -d '{"structuredQuery":{"from":[{"collectionId":"booking_ledger"}],"where":{"fieldFilter":{"field":{"fieldPath":"patient_id"},"op":"EQUAL","value":{"stringValue":"'$PATIENT_ID'"}}}}}' | jq -r '.[].document.fields | select(.) | [.patient_id.stringValue, .status.stringValue, ((.response_payload.stringValue // "{}") | fromjson | .start_time, .confirmation_id)] | @tsv'
```

To send a patient to staff instead of booking, set `status = 'inactive'`. To check
the expiration (604800000 ms = 7 days):

```bash
bq show --format=prettyjson $PROJECT_ID:$PATIENTS.patients | grep -A4 timePartitioning
gcloud firestore fields ttls list --database=$DATABASE --collection-group=booking_ledger
```

## 7. SMS consent

A call never creates consent. On GCP it is a row added outside the app. The
message itself is simulated: nothing reaches the phone. To add a test row, and to
remove it:

```bash
bq query --use_legacy_sql=false "INSERT INTO \`$PROJECT_ID.$DATASET.consent_registry\` (phone_number, consent_type, granted_at, source) VALUES ('+15550002222', 'informational', CURRENT_TIMESTAMP(), 'manual_test')"
bq query --use_legacy_sql=false "DELETE FROM \`$PROJECT_ID.$DATASET.consent_registry\` WHERE source = 'manual_test'"
```

Locally, with the app running:

```bash
curl -s -X POST $BASE_URL/consent/grant -H "Content-Type: application/json" -d '{"phone_number":"+15550002222","consent_type":"informational","granted_at":"2026-12-15T00:00:00Z"}'
```

On GCP that address refuses on purpose: if the app could create consent, it could
skip the check.

## 8. Logs and alerts

```bash
gcloud logging read 'jsonPayload.event="turn_telemetry"' --freshness=30m --limit=10 --format="table(timestamp.date('%H:%M:%S'),jsonPayload.route,jsonPayload.booking_step,jsonPayload.latency_ms,jsonPayload.est_cost_usd,jsonPayload.model_fallbacks)"
```

| Event | What it means |
| --- | --- |
| `turn_telemetry` | One line per turn: time per step, cost, route |
| `model_fallback` | A model or tool failed and the backup was used. Expect none |
| `call_booking_milestone` | A call `attempted` or `completed` a booking |
| `call_budget_exceeded` | A looping call was handed to a person |
| `booking_ledger` | `booked` and `duplicate` are normal; `complete_failed` and `stale_pending` need a person |
| `ingest_job_finished` | The content job ended. Expect `failed=0` |
| `sms_dispatched` | A text passed the consent check. Delivery is simulated |

**Failures of models or tools.** Expect no lines:

```bash
gcloud logging read 'jsonPayload.event="model_fallback"' --freshness=1h --limit=10 --format="value(timestamp,jsonPayload.component,jsonPayload.error_type)"
```

**Where the time goes,** step by step:

```bash
gcloud logging read 'jsonPayload.event="turn_telemetry"' --freshness=30m --limit=10 --format=json | jq -c '.[].jsonPayload | {step: (.booking_step // .route), total: .latency_ms, timings: .timings_ms}'
```

**Business results and alert thresholds:** [SUCCESS_METRICS.md](SUCCESS_METRICS.md).

## 9. A stuck booking

If the app stops between writing an appointment and recording it, the token stays
`pending`. The app never tries again, because that could book twice: staff get
the call and an alert fires. A person resolves it.

Bookings are kept in Firestore, in the `booking_ledger` collection. The script
uses your own `gcloud` session and changes only a booking that is still `pending`.

1. Find it. Each line has the token and the `patient_id`:

   ```bash
   python3 -m scripts.stuck_booking --project-id $PROJECT_ID --database $DATABASE list
   ```

2. Look for the appointment in the practice's system. This demo has no real one:
   treat it as not booked.
3. **Not booked:** mark it failed, and the next try books normally.

   ```bash
   python3 -m scripts.stuck_booking --project-id $PROJECT_ID --database $DATABASE failed "<TOKEN>"
   ```

4. **Booked:** mark it completed, so a retry returns that confirmation.

   ```bash
   python3 -m scripts.stuck_booking --project-id $PROJECT_ID --database $DATABASE completed "<TOKEN>" --confirmation-id "<ID>" --provider "<PROVIDER>" --start-time "<START_TIME>"
   ```

Never delete the document: it proves the token was used.

## 10. Automatic deploys

`.github/workflows/ci.yml` runs the tests, the Launch Gate and the Terraform
checks. After CI passes on `main`, `deploy.yml` builds the image and deploys it to
the main service and the job, with no stored key. Terraform is always applied by a
person, **before** pushing code that needs it.

1. In `terraform.tfvars`, then `plan` and `apply`:

   ```hcl
   enable_cd         = true
   github_repository = "<owner>/<repo>"
   ```

2. In GitHub, **Settings → Environments**, create `main` and add:

   | Name | Kind | Value |
   | --- | --- | --- |
   | `GCP_PROJECT_ID` | Secret | Your project id |
   | `WIF_PROVIDER` | Secret | Output `cd_workload_identity_provider` |
   | `DEPLOY_SERVICE_ACCOUNT` | Secret | Output `cd_deployer_service_account` |
   | `GCP_REGION` | Variable | `us-central1` |
   | `CLOUD_RUN_SERVICE` | Variable | Output `cloud_run_service_name` |
   | `INGEST_JOB` | Variable | Output `ingest_job_name` |

   Read each output with `terraform -chdir=$ENV_DIR output -raw <name>`.

3. Push to `main`, or run `deploy` from the Actions tab. Protect `main` with a rule
   that requires both CI jobs: without it, a failed check does not block a merge.

## 11. Troubleshooting

| What you see | Why | What to do |
| --- | --- | --- |
| Terraform: `404 Cannot find metric(s)` | New metrics take minutes to appear | Wait 10 minutes, `plan` and `apply` |
| A new image does not change after `apply` | Terraform ignores image changes | Use `gcloud run services update` |
| "Let me get you a human" for every question | No published content | Run the content job |
| Gemini answers 404 | The model was retired, or a regional address was used | Check the versions in `cloud_run.tf`; Gemini uses `global` |
| Cloud DLP rejects your login | No quota project | `gcloud auth application-default set-quota-project $PROJECT_ID` |
| `/healthz` answers 404 | Cloud Run reserves paths that end in `z` | Use `/health` |
| A patient is not found | The name or date differs, or the record expired | Register them again |
| Trivy finds a library that is not in `requirements.txt` | Another package carries a copy inside. `pip` did, with an old `setuptools` (CVE-2025-47273) | Find it with `--format json --list-all-pkgs`, then update or remove the package that carries it. `requires` in `pyproject.toml` does not reach the image |
| The build says that the hashes do not match | The file is not the one that was checked, or `requirements.txt` was edited by hand | Do not skip the check. Generate the list again ([section 2](#2-release-a-version)) |
| The same reservation number is returned | Same patient and reason: never booked twice | Use another reason |
| No text message arrives | Delivery is simulated | Expected |
| Twilio gets 403 | No signature (trial account), wrong address, or the key is off | Check steps 2 and 4 of [the call](#4-real-phone-call); look for `signature refused` in the logs |
| Twilio "cannot reach the URL" | The instance was asleep | Wake it (step 5) |
| The call drops after a few answers | Trial limit of 10 requests, or of time | See `REQUEST` in `turn_times.py`; say everything in one sentence |
| `apply`: the state is locked | Another run is active, or one was interrupted | Make sure nothing else is running, then `terraform -chdir=$ENV_DIR force-unlock <id>` |
| The voice service has the key off after `apply` | The line is missing in `terraform.tfvars` | Add it, then a **new** `plan` and `apply` |
| `call_max_turns` or another setting has no effect | The old plan was applied | Run `plan` again before `apply` |
