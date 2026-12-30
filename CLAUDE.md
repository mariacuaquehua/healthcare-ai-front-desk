# AI Front Desk (Healthcare) — Project Instructions for Claude Code

## What this project is

A portfolio project: a healthcare AI front desk (virtual clinical receptionist) that triages intent,
applies deterministic administrative rules (never medical diagnosis), checks prep protocols (e.g.
fasting) and books appointments. Verifying insurance coverage is out of the MVP (ADR-031), and
rescheduling or cancelling goes to staff (ADR-025).

Its specific purpose is to demonstrate **AI agent design and evaluation capability** for FDE/AI
architecture interviews — not general FDE/TPM capability (that is demonstrated by a separate
project, Aquatrails). Keep that framing in mind when making trade-offs: prefer decisions that make
the design defensible in an interview over decisions that just ship faster.

Full architecture context lives in
`docs/Healthcare AI Front Desk Orchestrator — Architecture Blueprint.md` (decisions, status). Read it before making architectural changes; this file covers conventions and current state,
not the full rationale.

**Documentation is seven files, one topic each** (ADR-054): in `docs/`, the PRD, the blueprint,
`RUNBOOK.md` (operate), `KNOWN_GAPS.md` and `SUCCESS_METRICS.md`; then `README.md` (run, first
deploy) and this file. Update those; do not add new documents. When a change opens or closes a gap,
a command or a metric, update its document in the same change.

## Current state (2026-12-30)

- **GCP is deployed on LangGraph**: Cloud Run, Firestore (24h TTL), Vertex AI Search and Model Armor
  in `us-central1`. Chat is validated.
- **Voice is validated on a Twilio trial account** (`gather` mode, 2026-12-30): a full booking and
  an emergency, one real call each. A booking with the keypad code and the new
  call flow (ADR-062, 064, 066) also worked once; without the code, not tried to the end.
- **Image v36 is deployed** with its infrastructure, and tested by the owner (2026-12-30): patients'
  data apart from the agent (ADR-067) and libraries with exact versions (ADR-068).
- **AWS has not been started.** `aws_adapter.py` is a placeholder that fails with a clear message.

The architecture is **multi-cloud** (GCP + AWS), portable via a Factory/Adapter pattern:

```python
# front_desk_agent/config.py
CLOUD_PROVIDER = os.getenv("CLOUD_PROVIDER", "gcp")  # "gcp" | "aws"
```

**Sequencing — do not build both clouds in parallel:**
1. GCP first: done (see above).
2. Validate end to end on GCP (chat + voice) before starting any AWS work: done (2026-12-30).
3. AWS second: new Terraform module, Bedrock adapter, DynamoDB with TTL, Bedrock Guardrails —
   reusing the business logic (nodes, prompts, tools) already validated on GCP.

AWS region is not yet decided — ask before hardcoding one into Terraform or adapter code.

## Refactoring equivalences (ADK → LangGraph)

| ADK concept | LangGraph equivalent |
| --- | --- |
| `LlmAgent` | A pure node function, e.g. `def nodo_recepcionista(state)` |
| `sub_agents` | Explicit routing via `add_conditional_edges` |
| Tools declared in `tools=` | Functions decorated with `@tool` |
| `session.state` | A strongly-typed schema (`TypedDict` / Pydantic) |

The migration is done. The table stays as the reference for how each piece was translated.

## Repository structure

```
front_desk_agent/            # The graph
├── agent.py                 # Graph assembly (StateGraph, nodes, edges, checkpointer), turn runner
├── config.py                # Factory: reads CLOUD_PROVIDER, returns the adapters
├── studio.py                # LangGraph Studio entry point
└── utils/
    ├── state.py             # FrontDeskState (typed)
    ├── nodes.py             # Pure nodes
    ├── tools.py             # Agnostic @tool functions
    ├── prompts.py           # System prompts and safety constraints
    ├── services.py          # Injected services
    └── providers/           # gcp_adapter, local_adapter, aws_adapter (Phase 2)
src/                         # app, guards, agents, booking, rag, mcp_server, observability
tests/                       # Unit and API tests
eval/                        # Launch Gate (must-pass scenarios)
scripts/                     # Content, patient registration, success metrics
content/approved/            # Approved practice content (data, not documentation)
local_voice/                 # Helpers for a real Twilio call
infra/                       # Terraform, kept separate from application code
├── modules/gcp/             # Resources (modules/aws/ arrives in Phase 2)
└── environments/gcp/us-central1/   # Where Terraform runs: main.tf, backend.tf, versions.tf
docs/                        # PRD, blueprint, runbook, known gaps, success metrics
langgraph.json · Dockerfile
pyproject.toml               # The packages the app needs
requirements.txt             # Exact versions with hashes, generated (ADR-068)
trivy-secret.yaml            # Trivy's rules for passwords, tests included
```

## Code standards (non-negotiable)

- **PEP 8** throughout: `snake_case`, docstrings written to be read by the LLM (they double as
  tool/node descriptions).
- Nodes are **pure functions** that return only the modified partial state dictionary — no
  side effects, no mutation of the full state.
- `FrontDeskState` is a **strongly-typed schema** (`TypedDict` or Pydantic), never a loose dict.
- **Dependency injection** for models and adapters — code must work identically whether
  `CLOUD_PROVIDER=gcp` or `aws`, with no cloud-specific branching outside `config.py` and
  `providers/`.
- **Zero credentials in code** (12-Factor App) — everything cloud-specific comes from environment
  variables or the adapter modules, never hardcoded.
- Triage logic is **deterministic**, never left to free-form LLM judgment — the agent must never
  improvise a medical diagnosis or urgency call.
- **Libraries**: add them in `pyproject.toml` and generate `requirements.txt` again (RUNBOOK,
  section 2). Never edit `requirements.txt` by hand.

## Compliance constraints

- **Synthetic data only.** Never generate, accept, or commit real patient data (PHI/PII). All
  fixtures, test data, and demo scenarios use fictional patients.
- Processing real PHI would require signed BAAs with GCP, AWS, and Twilio — out of scope for this
  portfolio project. Don't design features that assume BAAs are in place.
- Session data expires via TTL (24h) on both clouds (Firestore / DynamoDB) — any new persistence
  must respect this, not add untracked long-lived storage.

## Workflow notes

- The blueprint in `docs/` is the source of truth. Copies kept elsewhere may be out of date.
- When a change contradicts something in the blueprint document, flag it explicitly rather than
  silently diverging — the blueprint is the artifact of record for the portfolio narrative.