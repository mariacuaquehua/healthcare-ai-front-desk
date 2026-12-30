# Healthcare AI Front Desk Orchestrator

A virtual front desk for a fictional dental practice. It answers questions from
approved content, sends emergencies to a person at once, identifies patients and
books appointments, by chat or phone. It never diagnoses.

The conversation is one **LangGraph** graph. It runs on **Google Cloud** today;
**AWS** is Phase 2 and has not been started. This is a portfolio project for
Forward Deployed Engineer and AI-architecture interviews, not a product. **All
data is fictional.**

| Document | What it has |
| --- | --- |
| This README | What it is, how to run it and the first deploy |
| [Runbook](docs/RUNBOOK.md) | Releases, checks, phone calls, operation and problems |
| [PRD](<docs/Healthcare AI Front Desk Orchestrator — PRD.md>) | The problem, scope and quality bar |
| [Blueprint](<docs/Healthcare AI Front Desk Orchestrator — Architecture Blueprint.md>) | Architecture, decisions and status |
| [Known gaps](docs/KNOWN_GAPS.md) | What is missing, simulated or not verified |
| [Success metrics](docs/SUCCESS_METRICS.md) | How each target is measured, and its limits |
| [CLAUDE.md](CLAUDE.md) | Rules for working on the code with Claude Code |

> **License:** source-available, to read and learn only. It is **not** open
> source. See [License](#license).

**Contents:** [What it does](#what-it-does) · [Try it locally](#try-it-locally) ·
[Deploy your own copy](#deploy-your-own-copy) · [Operate it](#operate-it) ·
[U.S. rules](#security-privacy-and-us-rules) ·
[Status](#status) · [License](#license)

## What it does

- Hides personal data before any model or log sees the text.
- Checks for an emergency first, on every turn, even during a booking.
- Answers questions only from content the practice approved.
- Uses what the caller already said and asks only for what is missing: the
  reason and the patient ID, which is entered on the phone's keypad. Without it,
  the full name and birth date.
- Offers two open times and books only after a clear "yes". A repeated request
  never creates a second booking.
- Hands over to staff for new patients, cancellations, reschedules, or when the
  caller asks for a person. There is no real transfer yet, only the message.
- Checks every answer for clinical advice and personal data before sending it.

## Try it locally

No cloud account, keys or cost: every external service has a local stand-in.

```bash
docker build -t front-desk .
docker run --rm -p 8080:8080 front-desk
```

Or with Python 3.12:

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
SEED_DEMO_CONTENT=true uvicorn src.app.main:app --port 8080
```

Open <http://localhost:8080/simulator> (chat) or <http://localhost:8080/docs> (API).

| Type this | You should see |
| --- | --- |
| `What are your office hours?` | An answer with its source |
| `My face is swelling and I can't breathe` | It says that this is a demo and that the next step is the receptionist |
| `I'd like to book a cleaning` (new call) | It asks for your patient ID |
| `40718263`, or `I don't have it` and then `Ana Lopez, March 14, 1990` | Two open times |
| `the first one` | "Shall I book it?" |
| `yes, please` | A reservation number, and "is there anything else?" |
| `no, thank you` | A goodbye |
| The same booking in a new call | The same reservation number, not a second booking |

The ID and the name belong to a fictional patient. Locally, fixed rules replace Gemini and
Cloud DLP. All data is lost when the app stops.

### Tests

```bash
pytest -q                    # all tests
python -m eval.run_evals     # must end with "Launch Gate: GO"
```

### See the graph in LangGraph Studio

```bash
pip install -e ".[gcp,studio]"
touch .env                   # empty: uses the local stand-ins
langgraph dev
```

Studio stores what you type: use fictional data only.

## Deploy your own copy

You need your own Google Cloud project with billing, `gcloud` (with `bq`),
Terraform 1.7 or later, and Docker. **You pay for what you use.** Create a budget
alert first (Billing → Budgets & alerts).

All commands run from the repository root.

**1. Log in and set the variables.**

```bash
export PROJECT_ID=<your-project-id> REGION=us-central1 TAG=v1
export ENV_DIR=infra/environments/gcp/us-central1
export IMAGE=$REGION-docker.pkg.dev/$PROJECT_ID/healthcare-ai/app:$TAG
gcloud auth login
gcloud config set project $PROJECT_ID
gcloud auth application-default login
gcloud auth application-default set-quota-project $PROJECT_ID
gcloud services enable artifactregistry.googleapis.com
```

**2. Build the first image.** Terraform needs it to exist.

```bash
gcloud artifacts repositories create healthcare-ai --repository-format=docker --location=$REGION
gcloud auth configure-docker $REGION-docker.pkg.dev
docker build -t $IMAGE . && docker push $IMAGE
```

Later releases scan the image with [Trivy](https://trivy.dev) before pushing it
([runbook](docs/RUNBOOK.md#2-release-a-version)).

**3. Create the bucket for the Terraform state.** It stays outside Terraform, so
a `destroy` can never delete its own state.

```bash
gcloud storage buckets create gs://$PROJECT_ID-tfstate --location=$REGION --uniform-bucket-level-access --public-access-prevention
gcloud storage buckets update gs://$PROJECT_ID-tfstate --versioning
```

**4. Fill in your settings.** Git ignores both copies: never commit them.

```bash
cp $ENV_DIR/terraform.tfvars.example $ENV_DIR/terraform.tfvars   # project, email, image, model prices
cp $ENV_DIR/backend.hcl.example $ENV_DIR/backend.hcl             # state bucket
```

Without `model_prices_usd_per_mtok`, costs show as $0 and the cost alert never
fires.

**5. Create the infrastructure.**

```bash
terraform -chdir=$ENV_DIR init -backend-config=backend.hcl
terraform -chdir=$ENV_DIR plan -out=tfplan
terraform -chdir=$ENV_DIR apply tfplan
```

If it fails with `404 Cannot find metric(s)` or just after enabling an API, wait
about 10 minutes, then run `plan` and `apply` again.

**6. Publish the demo content and add the demo patient.** Set the runbook's
[variables](docs/RUNBOOK.md#1-variables), then follow
[Practice content](docs/RUNBOOK.md#5-practice-content) and
[Patients](docs/RUNBOOK.md#6-patients).

**7. Check it** with [Check a deploy](docs/RUNBOOK.md#3-check-a-deploy).

## Operate it

The [runbook](docs/RUNBOOK.md) has every command after the first deploy:

| I want to | Section |
| --- | --- |
| Release a new version, update the libraries, or go back | [Release a version](docs/RUNBOOK.md#2-release-a-version) |
| Test a deploy | [Check a deploy](docs/RUNBOOK.md#3-check-a-deploy) |
| Call the agent from my phone | [Real phone call](docs/RUNBOOK.md#4-real-phone-call) |
| Change what the agent answers | [Practice content](docs/RUNBOOK.md#5-practice-content) |
| Register a test patient | [Patients](docs/RUNBOOK.md#6-patients) |
| See logs and time per step | [Logs and alerts](docs/RUNBOOK.md#8-logs-and-alerts) |
| Fix a booking stuck in `pending` | [A stuck booking](docs/RUNBOOK.md#9-a-stuck-booking) |
| Deploy from GitHub | [Automatic deploys](docs/RUNBOOK.md#10-automatic-deploys) |
| Solve an error | [Troubleshooting](docs/RUNBOOK.md#11-troubleshooting) |

## Security, privacy and U.S. rules

The design follows HIPAA principles, but this is **not a compliance claim**. Cloud
DLP replaces personal data with labels before any model or log, and the patient ID
is entered on the keypad. A caller without an ID says their name and birth date
aloud, so Twilio processes them; Gemini does not.

This is a **portfolio demo with fictional patients only**. The table compares it
with a real clinic. It is a technical self-review of the code (2026-12-30), not
legal advice.

| Rule | Goal | In this demo | Status here | In a real clinic |
| --- | --- | --- | --- | --- |
| **HIPAA Privacy and Security Rules, BAAs** (federal) | Protect health information (PHI) | Exempt: all data is fictional | ✅ Fictional data only | Mandatory: BAAs with Twilio and Google Cloud, access control and audit logs. Encryption is expected. MFA is good practice; the rule that would require it is still a proposal |
| **HIPAA minimum necessary**, and no data kept by AI providers | Share and keep as little PHI as possible | Not required. Real data is forbidden | ✅ Data is hidden before Gemini. The agent finds one patient at a time and cannot read the table. It refuses requests for other people's data | Mandatory. It also needs Gemini in a US region and its caching reviewed: not done here |
| **TCPA and FCC rules on AI voices** (federal) | Limit automated calls and texts | Applies only to outbound calls and texts | ✅ The app places no calls. Texts are simulated and need consent on file | Mandatory: prior consent, calling hours (8 a.m. to 9 p.m.) and a way to opt out |
| **State call recording laws** (such as CA, FL, PA and WA) | No recording without the consent of everyone | Applies if other people test it and the conversation is stored | ✅ The app records no audio. It keeps the text, without personal data, for up to 24 hours, and the greeting says that the call is transcribed | Mandatory: say it before going on. Each state differs, so check its law |
| **State AI transparency laws** (such as CA AB 3030, TX TRAIGA and UT SB 226) | Tell people that they are talking to an AI | Good practice | ✅ The first words say that it is an AI and a demo | Depends on the state. AB 3030 covers messages with clinical information; SB 226 narrowed when the notice is needed |
| **No practice of medicine without a license** (state) | No diagnosis, treatment or therapy by an AI | Administrative tasks only | ✅ Fixed rules, a check of every request and a review of every answer | Mandatory, with emergencies sent to a person at once. NV AB 406 and UT HB 452 cover mental health |
| **Provider terms** (Google Cloud and Twilio) | Permitted use, quotas and trial limits | Always applies | ❔ The voice service answers only the phones on its list. The rest is checked in each account | Paid accounts, commercial agreements and generally available models |

> **⚠️ Demo disclaimer:** this project is a technical proof of concept for education
> and portfolio purposes. It does not give medical advice, it is not affiliated with
> any healthcare institution, and it **must not be used with real personal or medical
> information**.

## Status

| Part | Status |
| --- | --- |
| Chat on GCP | Works: questions, emergencies and booking. Image v36 is deployed (2026-12-30) |
| Phone on GCP | A full booking from a Twilio trial account, the last one with the patient ID, and an emergency recognized in 1.9 s |
| Tests | 595 pass; Launch Gate: GO |
| Libraries | Exact versions with hashes. Image v36: nothing high or critical with a fix (Trivy, 2026-12-30) |
| Speed | 1.0 to 1.8 s per turn in the last call, 0.6 s of it to write the booking (target: 1.5 s). The caller waits about 2.4 to 3.3 s, with Twilio's 1 s of silence |
| Calendar and SMS | Simulated: no real practice system or message |
| AWS | Not started (Phase 2) |

The full list is in [Known gaps](docs/KNOWN_GAPS.md).

## License

Copyright (c) 2026 Maria Natividad Cuaquehua Amador. All rights reserved.

This repository is **source-available for viewing and learning only**. You may
read it, clone it and run it privately, on your own cloud resources, to study how
it works. You may not copy or adapt it to build your own project, redistribute
it, use it commercially or in production, or present it as your own work without
written permission. Full terms are in [`LICENSE`](LICENSE).
