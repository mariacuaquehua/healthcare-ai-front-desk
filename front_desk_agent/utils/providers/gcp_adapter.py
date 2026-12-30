"""
GCP adapter: Vertex AI Search, Gemini, Model Armor and Cloud Firestore.

- VertexSearchKnowledgeBase replaces BigQuery Vector Search. One
  document per approved chunk; hybrid (semantic + lexical) ranking is
  the service's own.
- ModelArmorScreen is the runtime firewall around the models.
- FirestoreSaver is the LangGraph checkpointer and
  FirestoreCallSessionStore the per-call budget and counters. Every
  document they write carries an `expire_at` Timestamp with a TTL policy
  (infra/modules/gcp/firestore.tf). Firestore deletes expired documents
  late (usually within a day), so reads also check `expire_at`
  themselves.

Terraform creates all the resources; their names arrive as settings.
"""

from __future__ import annotations

import hashlib
import logging
import re
import secrets
import time
from collections.abc import Iterator, Sequence
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from typing import Any

from langgraph.checkpoint.base import (
    WRITES_IDX_MAP,
    BaseCheckpointSaver,
    CheckpointTuple,
    get_checkpoint_id,
    get_checkpoint_metadata,
)

from front_desk_agent.utils.services import ModelComposer, RuleScreen, ScreenDecision
from src.app.call_session import CallSession, budget_exceeded, call_ref, caller_ref
from src.google_sdk import ClientOptions, discoveryengine, firestore, genai, modelarmor_v1
from src.guards.model_chain import model_chain
from src.observability.fallbacks import DETERMINISTIC, record_fallback
from src.rag.practice_brain import PracticeBrainRow, SearchHit

logger = logging.getLogger("healthcare_ai_front_desk.gcp")

SESSION_TTL = timedelta(hours=24)

# Collection ids. The TTL policies in infra/modules/gcp/firestore.tf
# name them.
SESSIONS = "front_desk_sessions"
CALLERS = "front_desk_callers"
THREADS = "front_desk_threads"  # parent path only, never written
CHECKPOINTS = "front_desk_checkpoints"
CHECKPOINT_WRITES = "front_desk_checkpoint_writes"
CONTENT_VERSIONS = "practice_content_versions"  # approved content, not session data: no TTL


def _now() -> datetime:
    return datetime.now(timezone.utc)


# --- knowledge base: Vertex AI Search ---------------------------------

_SAFE_ID = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")  # ids go into a filter expression
_IMPORT_BATCH = 100  # the API's limit for inline documents


class VertexSearchKnowledgeBase:
    """The Practice Brain on Vertex AI Search.

    Which version of a practice's content is live is one Firestore
    document, so publishing and rolling back are a single atomic write.
    Search always filters by practice and live version."""

    needs_embeddings = False  # Vertex AI Search makes its own

    def __init__(
        self,
        data_store: str,
        firestore_client,
        search_client,
        document_client,
        index_timeout_seconds: float = 600,
    ) -> None:
        self._data_store = data_store
        self._versions = firestore_client.collection(CONTENT_VERSIONS)
        self._search_client = search_client
        self._document_client = document_client
        self._index_timeout = index_timeout_seconds

    def write_rows(self, rows: list[PracticeBrainRow]) -> None:
        """Uploads the chunks. Ids are derived from practice, version
        and position, so ingesting a version twice overwrites it."""
        documents = [
            discoveryengine.Document(
                id=hashlib.sha256(
                    f"{r.practice_id}|{r.version_id}|{r.chunk_index}".encode()
                ).hexdigest()[:40],
                struct_data={
                    "practice_id": r.practice_id,
                    "version_id": r.version_id,
                    "source_uri": r.source_uri,
                    "chunk_text": r.chunk_text,
                },
            )
            for r in rows
        ]
        import_request = discoveryengine.ImportDocumentsRequest
        for start in range(0, len(documents), _IMPORT_BATCH):
            operation = self._document_client.import_documents(
                request=import_request(
                    parent=f"{self._data_store}/branches/default_branch",
                    inline_source=import_request.InlineSource(
                        documents=documents[start : start + _IMPORT_BATCH]
                    ),
                    reconciliation_mode=import_request.ReconciliationMode.INCREMENTAL,
                )
            )
            errors = list(operation.result(timeout=self._index_timeout).error_samples)
            if errors:
                raise RuntimeError(f"Vertex AI Search rejected documents: {errors[0].message}")
        for practice_id, version_id in {(r.practice_id, r.version_id) for r in rows}:
            self._versions.document(practice_id).set(
                {"practice_id": practice_id, "ingested": firestore.ArrayUnion([version_id])},
                merge=True,
            )

    def set_active_version(self, practice_id: str, version_id: str) -> None:
        """Makes one version live, once the index can find it: switching
        earlier would leave the practice with no answers for a while."""
        deadline = time.monotonic() + self._index_timeout
        while not self._search(practice_id, version_id, "", 1):
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"{practice_id}/{version_id} is not searchable yet; the live "
                    f"version is unchanged"
                )
            time.sleep(10)
        self._versions.document(practice_id).set(
            {"practice_id": practice_id, "active": version_id}, merge=True
        )

    def version_states(self) -> dict[tuple[str, str], bool]:
        """{(practice_id, version_id): is it live} for every ingested
        version."""
        states = {}
        for snapshot in self._versions.stream():
            data = snapshot.to_dict()
            for version_id in data.get("ingested", []):
                states[(data["practice_id"], version_id)] = version_id == data.get("active")
        return states

    def retrieve(self, practice_id: str, query_text: str, top_k: int) -> list[SearchHit]:
        """Return the closest chunks of the live version."""
        if not _SAFE_ID.match(practice_id):
            return []
        active = (self._versions.document(practice_id).get().to_dict() or {}).get("active")
        return self._search(practice_id, active, query_text, top_k) if active else []

    def _search(
        self, practice_id: str, version_id: str, query_text: str, top_k: int
    ) -> list[SearchHit]:
        if not (_SAFE_ID.match(practice_id) and _SAFE_ID.match(version_id)):
            raise ValueError("invalid practice or version id")
        response = self._search_client.search(
            request=discoveryengine.SearchRequest(
                serving_config=f"{self._data_store}/servingConfigs/default_config",
                query=query_text,
                filter=f'practice_id: ANY("{practice_id}") AND version_id: ANY("{version_id}")',
                page_size=top_k,
                # The default threshold drops every chunk for a plain
                # question over short documents ("What are your office
                # hours?"). Return the closest ones: the receptionist
                # prompt declines when they do not answer the question.
                relevance_threshold=discoveryengine.SearchRequest.RelevanceThreshold.LOWEST,
            )
        )
        hits = []
        for rank, result in enumerate(response.results):
            data = dict(result.document.struct_data)
            hits.append(
                SearchHit(
                    chunk_id=result.document.id,
                    chunk_text=data["chunk_text"],
                    source_uri=data["source_uri"],
                    distance=float(rank),  # results come ranked, without a distance
                )
            )
        return hits[:top_k]


# --- prompt screen: Model Armor ---------------------------------------


class ModelArmorScreen:
    """Model Armor's template (infra/modules/gcp/model_armor.tf) decides
    what is blocked. If the service fails, the local rules decide and
    the fallback is recorded: an outage must not end the call, nor go
    unnoticed."""

    def __init__(self, template: str, client) -> None:
        self._template = template
        self._client = client
        self._rules = RuleScreen()

    def check_prompt(self, redacted_text: str) -> ScreenDecision:
        """Screen the caller's redacted turn."""
        try:
            response = self._client.sanitize_user_prompt(
                request=modelarmor_v1.SanitizeUserPromptRequest(
                    name=self._template,
                    user_prompt_data=modelarmor_v1.DataItem(text=redacted_text),
                )
            )
            return self._decision(response)
        except Exception as exc:  # noqa: BLE001 — any failure falls back to the rules
            self._record(exc)
            return self._rules.check_prompt(redacted_text)

    def check_response(self, text: str) -> ScreenDecision:
        """Screen an answer a model wrote."""
        try:
            response = self._client.sanitize_model_response(
                request=modelarmor_v1.SanitizeModelResponseRequest(
                    name=self._template, model_response_data=modelarmor_v1.DataItem(text=text)
                )
            )
            return self._decision(response)
        except Exception as exc:  # noqa: BLE001
            self._record(exc)
            return self._rules.check_response(text)

    @staticmethod
    def _decision(response) -> ScreenDecision:
        result = response.sanitization_result
        if result.invocation_result == modelarmor_v1.InvocationResult.FAILURE:
            raise RuntimeError("Model Armor ran no filter")
        if result.filter_match_state == modelarmor_v1.FilterMatchState.MATCH_FOUND:
            return ScreenDecision(blocked=True, reason="model_armor")
        return ScreenDecision(blocked=False)

    @staticmethod
    def _record(error: Exception) -> None:
        record_fallback(
            component="screen", from_model="model_armor", to_model=DETERMINISTIC, error=error
        )


# --- checkpointer: Cloud Firestore ------------------------------------


class FirestoreSaver(BaseCheckpointSaver):
    """LangGraph checkpoints in Firestore, deleted 24 hours after
    writing.

    front_desk_threads/{thread|namespace}/
        front_desk_checkpoints/{checkpoint id}
        front_desk_checkpoint_writes/{checkpoint|task|index}

    Synchronous only, like the agent. Written here because the LangGraph
    packages for Firestore do not set a TTL field."""

    def __init__(self, client, ttl: timedelta = SESSION_TTL) -> None:
        super().__init__()
        self._client = client
        self._ttl = ttl

    def _thread(self, thread_id: str, namespace: str):
        return self._client.collection(THREADS).document(f"{thread_id}|{namespace}")

    def _pack(self, prefix: str, value: Any) -> dict[str, Any]:
        kind, data = self.serde.dumps_typed(value)
        return {f"{prefix}_type": kind, f"{prefix}_data": data}

    def _unpack(self, prefix: str, record: dict[str, Any]) -> Any:
        return self.serde.loads_typed((record[f"{prefix}_type"], record[f"{prefix}_data"]))

    def put(self, config, checkpoint, metadata, new_versions):
        """Store a checkpoint and return its config."""
        configurable = config["configurable"]
        thread_id, namespace = configurable["thread_id"], configurable.get("checkpoint_ns", "")
        self._thread(thread_id, namespace).collection(CHECKPOINTS).document(checkpoint["id"]).set({
            "checkpoint_id": checkpoint["id"],
            "parent_id": get_checkpoint_id(config),
            **self._pack("checkpoint", checkpoint),
            **self._pack("metadata", get_checkpoint_metadata(config, metadata)),
            "expire_at": _now() + self._ttl,
        })
        return self._config(thread_id, namespace, checkpoint["id"])

    def put_writes(
        self, config, writes: Sequence[tuple[str, Any]], task_id: str, task_path: str = ""
    ) -> None:
        """Store a task's pending writes for a checkpoint."""
        configurable = config["configurable"]
        checkpoint_id = configurable["checkpoint_id"]
        collection = self._thread(
            configurable["thread_id"], configurable.get("checkpoint_ns", "")
        ).collection(CHECKPOINT_WRITES)
        batch = self._client.batch()
        for position, (channel, value) in enumerate(writes):
            index = WRITES_IDX_MAP.get(channel, position)
            batch.set(
                collection.document(f"{checkpoint_id}|{task_id}|{index}"),
                {
                    "checkpoint_id": checkpoint_id,
                    "task_id": task_id,
                    "task_path": task_path,
                    "index": index,
                    "channel": channel,
                    **self._pack("value", value),
                    "expire_at": _now() + self._ttl,
                },
            )
        batch.commit()

    def get_tuple(self, config) -> CheckpointTuple | None:
        """Return one checkpoint, the newest by default."""
        configurable = config["configurable"]
        thread_id, namespace = configurable["thread_id"], configurable.get("checkpoint_ns", "")
        checkpoint_id = get_checkpoint_id(config)
        if checkpoint_id is None:
            return next(self.list(config, limit=1), None)
        snapshot = (
            self
            ._thread(thread_id, namespace)
            .collection(CHECKPOINTS)
            .document(checkpoint_id)
            .get()
        )
        return self._tuple(thread_id, namespace, snapshot.to_dict())

    def list(self, config, *, filter=None, before=None, limit=None) -> Iterator[CheckpointTuple]:
        """Newest first. A thread is required: listing across calls is
        never needed, and would read other callers' state."""
        if config is None:
            raise ValueError("FirestoreSaver.list needs a thread_id")
        configurable = config["configurable"]
        thread_id, namespace = configurable["thread_id"], configurable.get("checkpoint_ns", "")
        query = (
            self
            ._thread(thread_id, namespace)
            .collection(CHECKPOINTS)
            .order_by("checkpoint_id", direction="DESCENDING")
        )
        if before is not None:
            query = query.start_after({"checkpoint_id": get_checkpoint_id(before)})
        if limit is not None and not filter:
            query = query.limit(limit)
        found = 0
        for snapshot in query.stream():
            item = self._tuple(thread_id, namespace, snapshot.to_dict())
            if item is None or any(
                item.metadata.get(key) != value for key, value in (filter or {}).items()
            ):
                continue
            yield item
            found += 1
            if limit is not None and found >= limit:
                return

    def delete_thread(self, thread_id: str) -> None:
        """Deletes the thread's checkpoints. The graph has no subgraphs,
        so the root namespace is the only one."""
        thread = self._thread(thread_id, "")
        for name in (CHECKPOINTS, CHECKPOINT_WRITES):
            for snapshot in thread.collection(name).stream():
                snapshot.reference.delete()

    @staticmethod
    def _config(thread_id: str, namespace: str, checkpoint_id: str) -> dict[str, Any]:
        return {
            "configurable": {
                "thread_id": thread_id,
                "checkpoint_ns": namespace,
                "checkpoint_id": checkpoint_id,
            }
        }

    def _tuple(
        self, thread_id: str, namespace: str, record: dict[str, Any] | None
    ) -> CheckpointTuple | None:
        if record is None or record["expire_at"] <= _now():
            return None
        checkpoint_id = record["checkpoint_id"]
        writes = [
            snapshot.to_dict()
            for snapshot in self
            ._thread(thread_id, namespace)
            .collection(CHECKPOINT_WRITES)
            .where("checkpoint_id", "==", checkpoint_id)
            .stream()
        ]
        writes.sort(key=lambda w: (w["task_path"], w["task_id"], w["index"]))
        parent_id = record["parent_id"]
        return CheckpointTuple(
            config=self._config(thread_id, namespace, checkpoint_id),
            checkpoint=self._unpack("checkpoint", record),
            metadata=self._unpack("metadata", record),
            parent_config=self._config(thread_id, namespace, parent_id) if parent_id else None,
            pending_writes=[
                (w["task_id"], w["channel"], self._unpack("value", w)) for w in writes
            ],
        )


# --- call sessions: Cloud Firestore -----------------------------------


class FirestoreCallSessionStore:
    """CallSessionStore (src/app/call_session.py) shared by every Cloud
    Run instance: the caps of a call hold wherever its turns land.
    Checks and counts happen in one transaction."""

    def __init__(self, client, idle_timeout_seconds: float) -> None:
        self._client = client
        self._idle_timeout = timedelta(seconds=idle_timeout_seconds)

    def _document(self, session: CallSession):
        return self._client.collection(SESSIONS).document(session.ref)

    def _transact(self, step):
        return firestore.transactional(step)(self._client.transaction())

    def open(self, practice_id: str, call_id: str) -> tuple[CallSession, bool]:
        """Return the call's session and whether it is new."""
        ref = call_ref(practice_id, call_id)
        document = self._client.collection(SESSIONS).document(ref)
        now = _now()

        def step(transaction):
            data = document.get(transaction=transaction).to_dict()
            is_new = (
                data is None
                or data["expire_at"] <= now
                or now - data["last_seen"] > self._idle_timeout
            )
            if is_new:
                data = {
                    "thread_id": f"{ref}-{secrets.token_hex(4)}",
                    "turns": 0,
                    "spent_usd": 0.0,
                    "booking_attempted": False,
                    "booking_completed": False,
                    "expire_at": now + SESSION_TTL,
                }
            data["last_seen"] = now
            transaction.set(document, data)
            return data, is_new

        data, is_new = self._transact(step)
        session = CallSession(
            ref=ref,
            last_seen=now.timestamp(),
            thread_id=data["thread_id"],
            turns=data["turns"],
            spent_usd=data["spent_usd"],
            booking_attempted=data["booking_attempted"],
            booking_completed=data["booking_completed"],
        )
        return session, is_new

    def admit_turn(self, session: CallSession, max_cost_usd: float, max_turns: int) -> str | None:
        """Count the turn, or return the cap it would exceed."""
        document = self._document(session)

        def step(transaction):
            data = document.get(transaction=transaction).to_dict()
            session.turns, session.spent_usd = data["turns"], data["spent_usd"]
            cap = budget_exceeded(session, max_cost_usd, max_turns)
            if cap is None:
                session.turns += 1
                transaction.update(document, {"turns": session.turns})
            return cap

        return self._transact(step)

    def record_cost(self, session: CallSession, cost_usd: float) -> None:
        """Add a turn's estimated cost to the call."""
        cost = max(0.0, cost_usd)
        session.spent_usd += cost
        if cost:
            self._document(session).update({"spent_usd": firestore.Increment(cost)})

    def record_booking(self, session: CallSession, outcome: str | None) -> list[str]:
        """Return the milestones reached for the first time."""
        if outcome is None or (
            session.booking_attempted and (outcome != "completed" or session.booking_completed)
        ):
            return []
        document = self._document(session)

        def step(transaction):
            data = document.get(transaction=transaction).to_dict()
            reached = []
            if not data["booking_attempted"]:
                reached.append("attempted")
            if outcome == "completed" and not data["booking_completed"]:
                reached.append("completed")
            if reached:
                transaction.update(document, {f"booking_{name}": True for name in reached})
            return reached

        reached = self._transact(step)
        session.booking_attempted = True
        session.booking_completed = session.booking_completed or outcome == "completed"
        return reached

    def count_caller_message(self, practice_id: str, phone_number: str) -> int:
        """The caller's temporary profile: messages in its 24-hour
        window."""
        return self._count("messages", practice_id, phone_number)

    def count_patient_lookup(self, practice_id: str, phone_number: str) -> int:
        """Searches for a patient from this phone, by code or by name,
        in the same window (ADR-062)."""
        return self._count("lookups", practice_id, phone_number)

    def _count(self, counter: str, practice_id: str, phone_number: str) -> int:
        document = self._client.collection(CALLERS).document(caller_ref(practice_id, phone_number))
        now = _now()

        def step(transaction):
            data = document.get(transaction=transaction).to_dict()
            if data is None or data["expire_at"] <= now:
                data = {"expire_at": now + SESSION_TTL}
            data[counter] = data.get(counter, 0) + 1
            transaction.set(document, data)
            return data[counter]

        return self._transact(step)


# --- what front_desk_agent/config.py asks for -------------------------


@lru_cache(maxsize=1)
def _firestore_client(project_id: str, database: str):
    return firestore.Client(project=project_id, database=database)


@lru_cache(maxsize=1)
def _knowledge_base(
    project_id: str, database: str, data_store: str, location: str
) -> VertexSearchKnowledgeBase:
    options = None
    if location != "global":
        options = ClientOptions(api_endpoint=f"{location}-discoveryengine.googleapis.com")
    return VertexSearchKnowledgeBase(
        data_store=data_store,
        firestore_client=_firestore_client(project_id, database),
        search_client=discoveryengine.SearchServiceClient(client_options=options),
        document_client=discoveryengine.DocumentServiceClient(client_options=options),
    )


@lru_cache(maxsize=1)
def _screen(template: str) -> ModelArmorScreen:
    location = template.split("/locations/")[1].split("/")[0]
    client = modelarmor_v1.ModelArmorClient(
        transport="rest",
        client_options=ClientOptions(api_endpoint=f"modelarmor.{location}.rep.googleapis.com"),
    )
    return ModelArmorScreen(template, client)


@lru_cache(maxsize=1)
def _composer(project_id: str, location: str, models: tuple[str, ...]) -> ModelComposer:
    return ModelComposer(
        genai.Client(vertexai=True, project=project_id, location=location), list(models)
    )


def get_knowledge_base(settings) -> VertexSearchKnowledgeBase:
    """Return the Vertex AI Search knowledge base."""
    settings.require_gcp_resources("firestore_database", "vertex_search_data_store")
    return _knowledge_base(
        settings.gcp_project_id,
        settings.firestore_database,
        settings.vertex_search_data_store,
        settings.vertex_search_data_store.split("/locations/")[1].split("/")[0],
    )


def get_composer(settings) -> ModelComposer:
    """Return the Gemini answer composer."""
    models = model_chain(settings.model_scheduler, settings.model_scheduler_fallback)
    return _composer(settings.gcp_project_id, settings.gemini_location, tuple(models))


def get_screen(settings) -> ModelArmorScreen:
    """Return the Model Armor screen."""
    settings.require_gcp_resources("model_armor_template")
    return _screen(settings.model_armor_template)


def get_checkpointer(settings) -> FirestoreSaver:
    """Return the Firestore checkpointer."""
    settings.require_gcp_resources("firestore_database")
    return FirestoreSaver(_firestore_client(settings.gcp_project_id, settings.firestore_database))


def get_session_store(settings) -> FirestoreCallSessionStore:
    """Return the Firestore call session store."""
    settings.require_gcp_resources("firestore_database")
    return FirestoreCallSessionStore(
        _firestore_client(settings.gcp_project_id, settings.firestore_database),
        idle_timeout_seconds=settings.call_session_idle_minutes * 60,
    )
