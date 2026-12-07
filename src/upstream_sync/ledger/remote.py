"""Remote ledger: one canonical JSON document on the ``upstream-state`` ref (task U05).

The cloud executor keeps its progress state in a single JSON document committed to a dedicated
branch through the GitHub contents API.  ``GitHubClient.read_state_ledger`` /
``write_state_ledger`` give compare-and-swap semantics (the blob ``sha`` read must match the
``sha`` sent), which is the only concurrency primitive a stateless runner has.  Everything in
this module exists to use that primitive correctly.

Decisions recorded here
-----------------------
CAS with bounded re-apply, never last-write-wins
    Every mutation is a function ``apply(document) -> (action, result)``.  The loop is
    read -> apply on a deep copy -> write with the ``expected_sha`` from *that same read*.  A
    lost race is never resolved by writing again with stale content: the document is re-read
    and the *semantic* mutation is re-applied against the fresh state, so a rewind refusal or
    an intent conflict is re-decided instead of overwritten.  After
    :data:`DEFAULT_CAS_ATTEMPTS` failures the caller gets ``StateError`` (exit 6).

Public metadata only, payloads reduced to digests
    The document stores cursors, intent bookkeeping and disposition records — never a task
    payload.  An intent keeps ``payload_digest`` (identity) while the caller keeps the payload,
    so the remote state stays small, reviewable and free of upstream content.  On top of that,
    :func:`~upstream_sync.ledger.records.assert_public_document` refuses the whole write when a
    forbidden key name or a credential-shaped value appears anywhere in the document
    (``PolicyError``, exit 7).  Two independent layers, both tested.

Read-your-own-write is tolerated, not assumed
    GitHub's contents API is eventually consistent: a read issued right after a successful
    write can still return the previous blob.  Mutations therefore return *the state they
    committed* (computed from the document they wrote) instead of re-reading, and
    ``put_cursor`` retries within the CAS bound when the replica it read has not yet caught up
    with the intent verification it is confirming.  A stale read never causes a duplicate issue
    in the first place, because the driver always searches for the existing marker before
    creating (see :mod:`upstream_sync.ledger.base`).

The document is versioned and deterministic
    ``schema_version`` is checked on every read (an unknown version is refused, never guessed),
    every stored digest is recomputed (a hand-edited document is ``StoreCorruptionError``), and
    the bytes written are key-sorted compact JSON with a trailing newline — identical state
    produces identical bytes, so a diff of the state ref is reviewable.  The document is also
    size bounded: an oversized document is a bug, and a bug must not be committed.

Leases live in the document but do not bump ``revision``
    ``revision`` counts content mutations; a lease acquire/release is ephemeral coordination.
    Bumping ``revision`` for a lease would create one git commit per heartbeat and one more per
    scan with no upstream change — the "无意义 commit" ``DESIGN.md`` §状态与幂等 forbids.  A
    separate ``lease_epoch`` still advances monotonically so a takeover is visible.
"""

from __future__ import annotations

import base64
import copy
import time
from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import Any, Protocol

from ..contracts import loads_strict
from ..errors import ContractError, StateError
from ..github.api import STATE_REF, LedgerRef
from .base import DEFAULT_LEASE_SECONDS, Ledger, WriterLeaseHandle
from .records import (
    BLOCKING_CURSOR_INTENT_STATES,
    INTENT_STATES,
    MAX_DOCUMENT_BYTES,
    Cursor,
    ExecutorModeError,
    Intent,
    IntentStateError,
    LeaseConflictError,
    Record,
    StoreCorruptionError,
    WriterLease,
    assert_public_document,
    canonical_json,
    cursor_digest,
    decide_begin_intent,
    decide_cursor_advance,
    decide_intent_transition,
    decide_lease,
    decide_mark_created,
    decide_mark_verified,
    decide_record,
    digest_value,
    new_lease_token,
    record_digest,
    utc_now,
    validate_digest,
    validate_disposition,
    validate_event_id,
    validate_evidence,
    validate_mode,
    validate_owner,
    validate_payload,
    validate_reason,
    validate_ref,
    validate_repo,
    validate_scope,
    validate_sha,
    validate_stream,
    validate_task_id,
    validate_timestamp,
)
from .records import (
    payload_digest as payload_digest_of,
)

#: Schema version of the remote document (independent of the SQLite schema version).
DOCUMENT_SCHEMA_VERSION = "1"
#: CAS attempts before the write is reported as lost.
DEFAULT_CAS_ATTEMPTS = 5
#: Multiplier for the (injectable) delay between CAS attempts.
DEFAULT_CAS_BACKOFF = 0.0
#: Storage key separator; repo/ref/stream can never contain ``|``.
KEY_SEPARATOR = "|"

_CURSOR_FIELDS = frozenset({"sha", "event_id", "position", "updated_at", "digest"})
_INTENT_FIELDS = frozenset(
    {
        "event_id",
        "repo",
        "ref",
        "stream",
        "payload_digest",
        "position",
        "state",
        "attempts",
        "created_at",
        "updated_at",
        "expires_at",
        "issue_number",
        "issue_url",
        "verified_at",
        "body_digest",
        "reason",
    }
)
_RECORD_FIELDS = frozenset(
    {
        "repo",
        "ref",
        "stream",
        "event_id",
        "disposition",
        "evidence",
        "evidence_digest",
        "recorded_at",
        "updated_at",
        "digest",
    }
)
_LEASE_FIELDS = frozenset(
    {
        "owner",
        "fence",
        "epoch",
        "acquired_at",
        "expires_at",
        "took_over",
        "previous_owner",
        "previous_expires_at",
    }
)
_TOP_LEVEL_FIELDS = frozenset(
    {
        "schema_version",
        "revision",
        "updated_at",
        "executor_mode",
        "lease_epoch",
        "cursors",
        "intents",
        "records",
        "leases",
    }
)


class StateStore(Protocol):
    """The two GitHub calls the remote ledger needs (structurally satisfied by ``GitHubClient``)."""

    def read_state_ledger(self, repo: str, ref: str = ...) -> LedgerRef | None:
        """Read the ledger document, or ``None`` when it does not exist."""

    def write_state_ledger(
        self,
        repo: str,
        *,
        content_b64: str,
        expected_sha: str | None,
        message: str,
        ref: str = ...,
    ) -> LedgerRef:
        """Create (``expected_sha=None``) or CAS-update the ledger document."""


class _StaleRead(Exception):
    """Internal: the replica we read had not yet caught up with our own previous write."""


class RemoteLedger(Ledger):
    """Ledger stored as one JSON document on the dedicated ``upstream-state`` ref."""

    name = "remote-state"

    def __init__(
        self,
        store: StateStore,
        state_repo: str,
        *,
        ref: str = STATE_REF,
        executor_mode: str = "cloud",
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        cas_attempts: int = DEFAULT_CAS_ATTEMPTS,
        cas_backoff: float = DEFAULT_CAS_BACKOFF,
        max_document_bytes: int = MAX_DOCUMENT_BYTES,
    ) -> None:
        self._store = store
        self._state_repo = validate_repo(state_repo)
        self._ref = _validate_state_ref(ref)
        self._mode = validate_mode(executor_mode)
        self._clock = clock
        self._sleep = sleep
        if isinstance(cas_attempts, bool) or not isinstance(cas_attempts, int) or cas_attempts < 1:
            raise ContractError("cas_attempts must be an integer >= 1", detail=repr(cas_attempts))
        if isinstance(cas_backoff, bool) or not isinstance(cas_backoff, (int, float)):
            raise ContractError("cas_backoff must be a number", detail=repr(cas_backoff))
        if cas_backoff < 0:
            raise ContractError("cas_backoff must not be negative", detail=repr(cas_backoff))
        if (
            isinstance(max_document_bytes, bool)
            or not isinstance(max_document_bytes, int)
            or max_document_bytes < 1024
        ):
            raise ContractError("max_document_bytes must be an integer >= 1024")
        self._cas_attempts = cas_attempts
        self._cas_backoff = float(cas_backoff)
        self._max_document_bytes = max_document_bytes

    # -- introspection ----------------------------------------------------
    @property
    def state_repo(self) -> str:
        return self._state_repo

    @property
    def ref(self) -> str:
        return self._ref

    @property
    def executor_mode(self) -> str:
        return self._mode

    def now(self) -> float:
        return float(self._clock())

    @property
    def revision(self) -> int:
        document, _sha = self._read_document()
        return int(document["revision"])

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"RemoteLedger({self._state_repo}@{self._ref}, mode={self._mode!r})"

    # -- document plumbing ------------------------------------------------
    def _empty_document(self) -> dict[str, Any]:
        return {
            "schema_version": DOCUMENT_SCHEMA_VERSION,
            "revision": 0,
            "updated_at": utc_now(self._clock),
            "executor_mode": self._mode,
            "lease_epoch": 0,
            "cursors": {},
            "intents": {},
            "records": {},
            "leases": {},
        }

    def _read_document(self) -> tuple[dict[str, Any], str | None]:
        """Read and validate the document; returns ``(document, blob_sha_or_None)``."""
        ledger_ref = self._store.read_state_ledger(self._state_repo, ref=self._ref)
        if ledger_ref is None:
            return self._empty_document(), None
        return self._parse(ledger_ref.content), ledger_ref.sha

    def _parse(self, content: bytes) -> dict[str, Any]:
        if not isinstance(content, (bytes, bytearray)):
            raise StoreCorruptionError("the remote ledger content is not bytes")
        if len(content) > self._max_document_bytes:
            raise StoreCorruptionError(
                "the remote ledger document exceeds the size limit",
                detail=f"{len(content)} bytes > {self._max_document_bytes}",
            )
        try:
            text = bytes(content).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise StoreCorruptionError("the remote ledger document is not UTF-8") from exc
        try:
            parsed = loads_strict(text, max_bytes=self._max_document_bytes)
        except Exception as exc:  # ContractError is an UpstreamSyncError, not a ValueError
            raise StoreCorruptionError(
                "the remote ledger document is not strict JSON", detail=str(exc)
            ) from exc
        if not isinstance(parsed, dict):
            raise StoreCorruptionError("the remote ledger document is not a JSON object")
        document: dict[str, Any] = parsed
        unknown = set(document) - _TOP_LEVEL_FIELDS
        if unknown:
            raise StoreCorruptionError(
                "the remote ledger document has unknown top-level fields",
                detail=", ".join(sorted(unknown)),
            )
        if document.get("schema_version") != DOCUMENT_SCHEMA_VERSION:
            raise StoreCorruptionError(
                "the remote ledger uses an unsupported schema version",
                detail=(
                    f"found {document.get('schema_version')!r}, "
                    f"supported {DOCUMENT_SCHEMA_VERSION!r}; refusing to guess"
                ),
            )
        revision = document.get("revision")
        if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
            raise StoreCorruptionError("the remote ledger revision is not a non-negative integer")
        mode = document.get("executor_mode")
        if mode not in ("local", "cloud"):
            raise StoreCorruptionError("the remote ledger has no valid executor mode", detail=repr(mode))
        if mode != self._mode:
            raise ExecutorModeError(
                "this remote ledger was created for the other executor mode",
                detail=(
                    f"{self._state_repo}@{self._ref}: stored executor_mode={mode!r}, "
                    f"requested {self._mode!r}; local and cloud executors never share a queue"
                ),
            )
        for section in ("cursors", "intents", "records", "leases"):
            if not isinstance(document.get(section), dict):
                raise StoreCorruptionError(f"the remote ledger section {section!r} is not an object")
        self._validate_entries(document)
        return document

    def _validate_entries(self, document: dict[str, Any]) -> None:
        """Recompute every stored digest, so a hand-edited document is refused."""
        for key, entry in document["cursors"].items():
            if not isinstance(entry, dict) or set(entry) != _CURSOR_FIELDS:
                raise StoreCorruptionError("malformed cursor entry", detail=str(key))
            for value in (entry["sha"], entry["event_id"], entry["updated_at"], entry["digest"]):
                if not isinstance(value, str):
                    raise StoreCorruptionError("malformed cursor entry", detail=str(key))
            position = entry["position"]
            if isinstance(position, bool) or not isinstance(position, int) or position < 0:
                raise StoreCorruptionError("malformed cursor position", detail=str(key))
            if str(key).count(KEY_SEPARATOR) != 2:
                raise StoreCorruptionError("malformed cursor key", detail=str(key))
            cursor = self._cursor_from_entry(str(key), entry)
            if cursor.digest != cursor_digest(cursor):
                raise StoreCorruptionError("stored cursor failed its digest check", detail=str(key))
        for key, entry in document["intents"].items():
            if not isinstance(entry, dict) or set(entry) != _INTENT_FIELDS:
                raise StoreCorruptionError("malformed intent entry", detail=str(key))
            if entry["state"] not in INTENT_STATES:
                raise StoreCorruptionError("malformed intent state", detail=str(key))
            self._intent_from_entry(str(key), entry)
        for key, entry in document["records"].items():
            if not isinstance(entry, dict) or set(entry) != _RECORD_FIELDS:
                raise StoreCorruptionError("malformed record entry", detail=str(key))
            record = self._record_from_entry(str(key), entry)
            if record.digest != record_digest(record):
                raise StoreCorruptionError("stored record failed its digest check", detail=str(key))
        for key, entry in document["leases"].items():
            if not isinstance(entry, dict) or set(entry) != _LEASE_FIELDS:
                raise StoreCorruptionError("malformed lease entry", detail=str(key))
            self._lease_from_entry(str(key), entry)

    def _encode(self, document: Mapping[str, Any]) -> str:
        """Validate and deterministically encode the document as base64 for the contents API."""
        assert_public_document(document)
        data = encode_document(document)
        if len(data) > self._max_document_bytes:
            raise StateError(
                "the remote ledger document would exceed the size limit",
                detail=f"{len(data)} bytes > {self._max_document_bytes}",
            )
        return base64.b64encode(data).decode("ascii")

    def _mutate(
        self,
        apply: Callable[[dict[str, Any]], tuple[str, Any]],
        *,
        message: str,
        bump_revision: bool = True,
    ) -> Any:
        """Read, apply, CAS-write; re-read and re-apply (bounded) whenever the race is lost."""
        conflict: BaseException | None = None
        for attempt in range(1, self._cas_attempts + 1):
            document, sha = self._read_document()
            candidate = copy.deepcopy(document)
            try:
                action, payload = apply(candidate)
            except _StaleRead as stale:
                if attempt == self._cas_attempts:
                    raise StateError(
                        "the remote ledger replica did not catch up with our own write",
                        detail=f"{self._state_repo}@{self._ref}: {stale}",
                    ) from stale
                self._sleep(self._cas_backoff * attempt)
                continue
            if action == "noop":
                return payload
            if bump_revision:
                candidate["revision"] = int(document["revision"]) + 1
            candidate["updated_at"] = utc_now(self._clock)
            content_b64 = self._encode(candidate)
            try:
                self._store.write_state_ledger(
                    self._state_repo,
                    content_b64=content_b64,
                    expected_sha=sha,
                    message=message,
                    ref=self._ref,
                )
            except StateError as exc:
                # The only StateError the client raises for a write is a precondition/CAS
                # failure; re-read and re-apply instead of forcing anything.
                conflict = exc
                if attempt == self._cas_attempts:
                    break
                self._sleep(self._cas_backoff * attempt)
                continue
            return payload
        raise StateError(
            "the remote ledger update lost the CAS race too many times",
            detail=(
                f"{self._state_repo}@{self._ref}: {self._cas_attempts} attempts; last conflict: {conflict}"
            ),
        )

    # -- entry mapping ----------------------------------------------------
    @staticmethod
    def _cursor_key(repo: str, ref: str, stream: str) -> str:
        return KEY_SEPARATOR.join((repo, ref, stream))

    @staticmethod
    def _cursor_from_entry(key: str, entry: Mapping[str, Any]) -> Cursor:
        repo, ref, stream = str(key).split(KEY_SEPARATOR)
        return Cursor(
            repo=repo,
            ref=ref,
            stream=stream,
            sha=str(entry["sha"]),
            event_id=str(entry["event_id"]),
            position=int(entry["position"]),
            updated_at=str(entry["updated_at"]),
            digest=str(entry["digest"]),
        )

    @staticmethod
    def _cursor_entry(cursor: Cursor) -> dict[str, Any]:
        return {
            "sha": cursor.sha,
            "event_id": cursor.event_id,
            "position": cursor.position,
            "updated_at": cursor.updated_at,
            "digest": cursor.digest,
        }

    @staticmethod
    def _intent_from_entry(task_id: str, entry: Mapping[str, Any]) -> Intent:
        position = entry["position"]
        if position is not None and (isinstance(position, bool) or not isinstance(position, int)):
            raise StoreCorruptionError("malformed intent position", detail=task_id)
        issue_number = entry["issue_number"]
        if issue_number is not None and (isinstance(issue_number, bool) or not isinstance(issue_number, int)):
            raise StoreCorruptionError("malformed intent issue number", detail=task_id)
        attempts = entry["attempts"]
        if isinstance(attempts, bool) or not isinstance(attempts, int):
            raise StoreCorruptionError("malformed intent attempts", detail=task_id)
        for name in ("event_id", "repo", "ref", "stream", "payload_digest", "created_at"):
            if not isinstance(entry[name], str):
                raise StoreCorruptionError(f"malformed intent field {name}", detail=task_id)
        return Intent(
            task_id=task_id,
            event_id=str(entry["event_id"]),
            repo=str(entry["repo"]),
            ref=str(entry["ref"]),
            stream=str(entry["stream"]),
            payload_digest=str(entry["payload_digest"]),
            payload=None,
            position=position,
            state=str(entry["state"]),
            attempts=attempts,
            created_at=str(entry["created_at"]),
            updated_at=str(entry["updated_at"]),
            expires_at=entry["expires_at"],
            issue_number=issue_number,
            issue_url=entry["issue_url"],
            verified_at=entry["verified_at"],
            body_digest=entry["body_digest"],
            reason=entry["reason"],
        )

    @staticmethod
    def _intent_entry(intent: Intent) -> dict[str, Any]:
        return {
            "event_id": intent.event_id,
            "repo": intent.repo,
            "ref": intent.ref,
            "stream": intent.stream,
            "payload_digest": intent.payload_digest,
            "position": intent.position,
            "state": intent.state,
            "attempts": intent.attempts,
            "created_at": intent.created_at,
            "updated_at": intent.updated_at,
            "expires_at": intent.expires_at,
            "issue_number": intent.issue_number,
            "issue_url": intent.issue_url,
            "verified_at": intent.verified_at,
            "body_digest": intent.body_digest,
            "reason": intent.reason,
        }

    @staticmethod
    def _record_from_entry(task_id: str, entry: Mapping[str, Any]) -> Record:
        evidence = entry["evidence"]
        if not isinstance(evidence, dict):
            raise StoreCorruptionError("malformed record evidence", detail=task_id)
        return Record(
            task_id=task_id,
            repo=str(entry["repo"]),
            ref=str(entry["ref"]),
            stream=str(entry["stream"]),
            event_id=str(entry["event_id"]),
            disposition=str(entry["disposition"]),
            evidence=dict(evidence),
            evidence_digest=str(entry["evidence_digest"]),
            recorded_at=str(entry["recorded_at"]),
            updated_at=str(entry["updated_at"]),
            digest=str(entry["digest"]),
        )

    @staticmethod
    def _record_entry(record: Record) -> dict[str, Any]:
        return {
            "repo": record.repo,
            "ref": record.ref,
            "stream": record.stream,
            "event_id": record.event_id,
            "disposition": record.disposition,
            "evidence": dict(record.evidence),
            "evidence_digest": record.evidence_digest,
            "recorded_at": record.recorded_at,
            "updated_at": record.updated_at,
            "digest": record.digest,
        }

    @staticmethod
    def _lease_from_entry(scope: str, entry: Mapping[str, Any]) -> WriterLease:
        epoch = entry["epoch"]
        if isinstance(epoch, bool) or not isinstance(epoch, int):
            raise StoreCorruptionError("malformed lease epoch", detail=scope)
        return WriterLease(
            scope=scope,
            owner=str(entry["owner"]),
            fence=str(entry["fence"]),
            epoch=epoch,
            acquired_at=str(entry["acquired_at"]),
            expires_at=str(entry["expires_at"]),
            took_over=bool(entry["took_over"]),
            previous_owner=entry["previous_owner"],
            previous_expires_at=entry["previous_expires_at"],
        )

    @staticmethod
    def _lease_entry(lease: WriterLease) -> dict[str, Any]:
        return {
            "owner": lease.owner,
            "fence": lease.fence,
            "epoch": lease.epoch,
            "acquired_at": lease.acquired_at,
            "expires_at": lease.expires_at,
            "took_over": lease.took_over,
            "previous_owner": lease.previous_owner,
            "previous_expires_at": lease.previous_expires_at,
        }

    # -- cursors ----------------------------------------------------------
    def get_cursor(self, repo: str, ref: str, stream: str) -> Cursor | None:
        repo = validate_repo(repo)
        ref = validate_ref(ref)
        stream = validate_stream(stream)
        document, _sha = self._read_document()
        key = self._cursor_key(repo, ref, stream)
        entry = document["cursors"].get(key)
        return None if entry is None else self._cursor_from_entry(key, entry)

    def put_cursor(
        self,
        repo: str,
        ref: str,
        stream: str,
        cursor: Cursor,
        *,
        via_intent: str | None = None,
        allow_rewind: bool = False,
    ) -> Cursor:
        repo = validate_repo(repo)
        ref = validate_ref(ref)
        stream = validate_stream(stream)
        if not isinstance(cursor, Cursor):
            raise ContractError("cursor must be a Cursor", detail=type(cursor).__name__)
        if (cursor.repo, cursor.ref, cursor.stream) != (repo, ref, stream):
            raise ContractError(
                "cursor does not belong to the requested stream",
                detail=f"cursor={cursor.repo} {cursor.ref} {cursor.stream}",
            )
        validate_sha(cursor.sha, stream=stream)
        if cursor.event_id:
            validate_event_id(cursor.event_id)
        design = Cursor(
            repo=repo,
            ref=ref,
            stream=stream,
            sha=cursor.sha,
            event_id=cursor.event_id,
            position=cursor.position,
            updated_at=utc_now(self._clock),
        )
        sealed = replace(design, digest=cursor_digest(design))
        key = self._cursor_key(repo, ref, stream)

        def apply(document: dict[str, Any]) -> tuple[str, Any]:
            entry = document["cursors"].get(key)
            stored = None if entry is None else self._cursor_from_entry(key, entry)
            blocking = [
                self._intent_from_entry(task_id, item)
                for task_id, item in document["intents"].items()
                if item["repo"] == repo
                and item["ref"] == ref
                and item["stream"] == stream
                and item["state"] in BLOCKING_CURSOR_INTENT_STATES
            ]
            via: Intent | None = None
            if via_intent is not None:
                confirmed = validate_task_id(via_intent)
                via_entry = document["intents"].get(confirmed)
                if via_entry is None:
                    raise IntentStateError("the confirming intent does not exist", detail=confirmed)
                via = self._intent_from_entry(confirmed, via_entry)
                if via.state == "pending":
                    raise IntentStateError(
                        "a cursor may only be confirmed by a verified intent",
                        detail=f"{confirmed} is still pending",
                    )
                if via.state != "verified":
                    # We may have just written the verification and be reading an older
                    # replica: retry within the CAS bound instead of treating it as a
                    # pending event (which would be an incorrect, permanent refusal).
                    raise _StaleRead(f"intent {confirmed} is still {via.state} on this replica")
            decision = decide_cursor_advance(
                stored,
                sealed,
                blocking_intents=blocking,
                via_intent=via,
                allow_rewind=allow_rewind,
            )
            if decision == "noop":
                return "noop", stored
            document["cursors"][key] = self._cursor_entry(sealed)
            return "write", sealed

        return self._mutate(apply, message=f"upstream-sync: advance cursor {key}")

    # -- intents ----------------------------------------------------------
    def begin_intent(
        self,
        task_id: str,
        *,
        event_id: str,
        repo: str,
        ref: str,
        stream: str,
        payload_digest: str | None = None,
        payload: Mapping[str, Any] | None = None,
        expires_at: str | None = None,
        position: int | None = None,
    ) -> Intent:
        task_id = validate_task_id(task_id)
        event_id = validate_event_id(event_id)
        repo = validate_repo(repo)
        ref = validate_ref(ref)
        stream = validate_stream(stream)
        materialised = validate_payload(payload)
        computed = payload_digest_of(materialised)
        if payload_digest is not None:
            validate_digest(payload_digest, label="payload_digest")
            if materialised is not None and payload_digest != computed:
                raise ContractError(
                    "payload_digest does not match the payload",
                    detail=f"declared {payload_digest[:12]}…, computed {computed[:12]}…",
                )
            digest = payload_digest
        else:
            digest = computed
        if expires_at is not None:
            validate_timestamp(expires_at, "expires_at")
        if position is not None and (isinstance(position, bool) or not isinstance(position, int)):
            raise ContractError("position must be an integer", detail=repr(position))

        def apply(document: dict[str, Any]) -> tuple[str, Any]:
            entry = document["intents"].get(task_id)
            existing = None if entry is None else self._intent_from_entry(task_id, entry)
            decision = decide_begin_intent(existing, payload_digest=digest)
            if decision == "noop":
                return "noop", existing
            now = utc_now(self._clock)
            intent = Intent(
                task_id=task_id,
                event_id=event_id,
                repo=repo,
                ref=ref,
                stream=stream,
                payload_digest=digest,
                payload=None,
                position=position,
                state="pending",
                attempts=0,
                created_at=now,
                updated_at=now,
                expires_at=expires_at,
            )
            document["intents"][task_id] = self._intent_entry(intent)
            return "write", intent

        return self._mutate(apply, message=f"upstream-sync: record intent {task_id}")

    def get_intent(self, task_id: str) -> Intent | None:
        task_id = validate_task_id(task_id)
        document, _sha = self._read_document()
        entry = document["intents"].get(task_id)
        return None if entry is None else self._intent_from_entry(task_id, entry)

    def mark_intent_creating(self, task_id: str, *, attempt: int = 1) -> Intent:
        task_id = validate_task_id(task_id)
        if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 1:
            raise ContractError("attempt must be a positive integer", detail=repr(attempt))

        def apply(document: dict[str, Any]) -> tuple[str, Any]:
            entry = document["intents"].get(task_id)
            if entry is None:
                raise IntentStateError("no intent is recorded for this task", detail=task_id)
            intent = self._intent_from_entry(task_id, entry)
            decision = decide_intent_transition(intent, action="mark_creating", target_state="creating")
            if decision == "noop":
                return "noop", intent
            updated = replace(
                intent,
                state="creating",
                attempts=max(intent.attempts, attempt),
                updated_at=utc_now(self._clock),
            )
            document["intents"][task_id] = self._intent_entry(updated)
            return "write", updated

        return self._mutate(apply, message=f"upstream-sync: mark intent creating {task_id}")

    def mark_intent_created(self, task_id: str, issue_number: int, issue_url: str | None = None) -> Intent:
        task_id = validate_task_id(task_id)

        def apply(document: dict[str, Any]) -> tuple[str, Any]:
            entry = document["intents"].get(task_id)
            if entry is None:
                raise IntentStateError("no intent is recorded for this task", detail=task_id)
            intent = self._intent_from_entry(task_id, entry)
            decision = decide_mark_created(intent, issue_number=issue_number, issue_url=issue_url)
            if decision == "noop":
                return "noop", intent
            updated = replace(
                intent,
                state="created",
                issue_number=issue_number,
                issue_url=issue_url if issue_url is not None else intent.issue_url,
                updated_at=utc_now(self._clock),
            )
            document["intents"][task_id] = self._intent_entry(updated)
            return "write", updated

        return self._mutate(apply, message=f"upstream-sync: record issue for {task_id}")

    def mark_intent_verified(self, task_id: str, verified_at: str, body_digest: str) -> Intent:
        task_id = validate_task_id(task_id)
        validate_timestamp(verified_at, "verified_at")

        def apply(document: dict[str, Any]) -> tuple[str, Any]:
            entry = document["intents"].get(task_id)
            if entry is None:
                raise IntentStateError("no intent is recorded for this task", detail=task_id)
            intent = self._intent_from_entry(task_id, entry)
            decision = decide_mark_verified(intent, body_digest=body_digest)
            if decision == "noop":
                return "noop", intent
            updated = replace(
                intent,
                state="verified",
                verified_at=verified_at,
                body_digest=body_digest,
                updated_at=utc_now(self._clock),
            )
            document["intents"][task_id] = self._intent_entry(updated)
            return "write", updated

        return self._mutate(apply, message=f"upstream-sync: verify intent {task_id}")

    def abandon_intent(self, task_id: str, reason: str) -> Intent:
        task_id = validate_task_id(task_id)
        reason = validate_reason(reason)

        def apply(document: dict[str, Any]) -> tuple[str, Any]:
            entry = document["intents"].get(task_id)
            if entry is None:
                raise IntentStateError("no intent is recorded for this task", detail=task_id)
            intent = self._intent_from_entry(task_id, entry)
            if intent.state == "abandoned":
                return "noop", intent
            decide_intent_transition(intent, action="abandon", target_state="abandoned")
            updated = replace(intent, state="abandoned", reason=reason, updated_at=utc_now(self._clock))
            document["intents"][task_id] = self._intent_entry(updated)
            return "write", updated

        return self._mutate(apply, message=f"upstream-sync: block intent {task_id}")

    def pending_intents(
        self,
        repo: str | None = None,
        older_than: str | None = None,
        *,
        ref: str | None = None,
        stream: str | None = None,
    ) -> list[Intent]:
        if repo is not None:
            repo = validate_repo(repo)
        if ref is not None:
            ref = validate_ref(ref)
        if stream is not None:
            stream = validate_stream(stream)
        if older_than is not None:
            validate_timestamp(older_than, "older_than")
        document, _sha = self._read_document()
        result: list[Intent] = []
        for task_id, entry in document["intents"].items():
            intent = self._intent_from_entry(task_id, entry)
            if repo is not None and intent.repo != repo:
                continue
            if ref is not None and intent.ref != ref:
                continue
            if stream is not None and intent.stream != stream:
                continue
            if older_than is not None and intent.created_at > older_than:
                continue
            if (
                intent.state in ("pending", "creating", "created")
                or intent.state == "verified"
                and task_id not in document["records"]
            ):
                result.append(intent)
        return sorted(result, key=lambda item: (item.created_at, item.task_id))

    def blocked_intents(
        self,
        repo: str | None = None,
        *,
        ref: str | None = None,
        stream: str | None = None,
    ) -> list[Intent]:
        if repo is not None:
            repo = validate_repo(repo)
        if ref is not None:
            ref = validate_ref(ref)
        if stream is not None:
            stream = validate_stream(stream)
        document, _sha = self._read_document()
        result: list[Intent] = []
        for task_id, entry in document["intents"].items():
            intent = self._intent_from_entry(task_id, entry)
            if intent.state != "abandoned":
                continue
            if repo is not None and intent.repo != repo:
                continue
            if ref is not None and intent.ref != ref:
                continue
            if stream is not None and intent.stream != stream:
                continue
            result.append(intent)
        return sorted(result, key=lambda item: (item.created_at, item.task_id))

    # -- dispositions -----------------------------------------------------
    def record_disposition(
        self,
        task_id: str,
        disposition: str,
        *,
        evidence: Mapping[str, Any] | None = None,
        allow_override: bool = False,
    ) -> Record:
        task_id = validate_task_id(task_id)
        disposition = validate_disposition(disposition)
        materialised = validate_evidence(evidence)
        evidence_digest = digest_value(materialised)

        def apply(document: dict[str, Any]) -> tuple[str, Any]:
            entry = document["intents"].get(task_id)
            if entry is None:
                raise IntentStateError(
                    "no intent is recorded for this task; a disposition attaches to a task the "
                    "ledger has already seen",
                    detail=task_id,
                )
            intent = self._intent_from_entry(task_id, entry)
            existing_entry = document["records"].get(task_id)
            existing = None if existing_entry is None else self._record_from_entry(task_id, existing_entry)
            decision = decide_record(
                existing,
                disposition=disposition,
                evidence_digest=evidence_digest,
                allow_override=allow_override,
            )
            if decision == "noop":
                return "noop", existing
            now = utc_now(self._clock)
            prototype = Record(
                task_id=task_id,
                repo=intent.repo,
                ref=intent.ref,
                stream=intent.stream,
                event_id=intent.event_id,
                disposition=disposition,
                evidence=materialised,
                evidence_digest=evidence_digest,
                recorded_at=existing.recorded_at if existing is not None else now,
                updated_at=now,
                digest="",
            )
            record = replace(prototype, digest=record_digest(prototype))
            document["records"][task_id] = self._record_entry(record)
            return "write", record

        return self._mutate(apply, message=f"upstream-sync: record disposition {task_id}")

    def find_task(self, task_id: str) -> Record | None:
        task_id = validate_task_id(task_id)
        document, _sha = self._read_document()
        entry = document["records"].get(task_id)
        return None if entry is None else self._record_from_entry(task_id, entry)

    def list_records(
        self,
        repo: str | None = None,
        *,
        ref: str | None = None,
        stream: str | None = None,
        disposition: str | None = None,
        limit: int | None = None,
    ) -> list[Record]:
        if repo is not None:
            repo = validate_repo(repo)
        if ref is not None:
            ref = validate_ref(ref)
        if stream is not None:
            stream = validate_stream(stream)
        if disposition is not None:
            disposition = validate_disposition(disposition)
        if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 0):
            raise ContractError("limit must be a non-negative integer", detail=repr(limit))
        document, _sha = self._read_document()
        records: list[Record] = []
        for task_id, entry in document["records"].items():
            record = self._record_from_entry(task_id, entry)
            if repo is not None and record.repo != repo:
                continue
            if ref is not None and record.ref != ref:
                continue
            if stream is not None and record.stream != stream:
                continue
            if disposition is not None and record.disposition != disposition:
                continue
            records.append(record)
        records.sort(key=lambda item: (item.recorded_at, item.task_id))
        return records if limit is None else records[:limit]

    # -- writer leases ----------------------------------------------------
    def acquire_writer(
        self, scope: str, owner: str, *, lease_seconds: int | float = DEFAULT_LEASE_SECONDS
    ) -> WriterLeaseHandle:
        scope = validate_scope(scope)
        owner = validate_owner(owner)
        if (
            isinstance(lease_seconds, bool)
            or not isinstance(lease_seconds, (int, float))
            or lease_seconds <= 0
        ):
            raise ContractError("lease_seconds must be a positive number", detail=repr(lease_seconds))

        def apply(document: dict[str, Any]) -> tuple[str, Any]:
            entry = document["leases"].get(scope)
            existing = None if entry is None else self._lease_from_entry(scope, entry)
            moment = self.now()
            decision = decide_lease(existing, scope=scope, owner=owner, now=moment)
            if decision == "held":
                assert existing is not None
                raise LeaseConflictError(
                    "another writer holds a live lease",
                    detail=(
                        f"{scope} is owned by {existing.owner!r} until {existing.expires_at}; "
                        "a second writer must fail fast, not wait"
                    ),
                )
            lease = WriterLease(
                scope=scope,
                owner=owner,
                fence=new_lease_token(),
                epoch=(existing.epoch + 1) if existing is not None else 1,
                acquired_at=utc_now(self._clock),
                expires_at=utc_now(lambda: moment + float(lease_seconds)),
                took_over=decision == "takeover",
                previous_owner=existing.owner if existing is not None else None,
                previous_expires_at=existing.expires_at if existing is not None else None,
            )
            document["leases"][scope] = self._lease_entry(lease)
            document["lease_epoch"] = int(document.get("lease_epoch", 0)) + 1
            return "write", lease

        lease = self._mutate(
            apply,
            message=f"upstream-sync: acquire writer lease {scope}",
            bump_revision=False,
        )
        return WriterLeaseHandle(self, lease)

    def release_writer(self, handle: WriterLeaseHandle) -> bool:
        if not isinstance(handle, WriterLeaseHandle):
            raise ContractError("release_writer expects a WriterLeaseHandle")

        def apply(document: dict[str, Any]) -> tuple[str, Any]:
            entry = document["leases"].get(handle.scope)
            if entry is None:
                return "noop", False
            stored = self._lease_from_entry(handle.scope, entry)
            if stored.fence != handle.fence:
                return "noop", False
            del document["leases"][handle.scope]
            document["lease_epoch"] = int(document.get("lease_epoch", 0)) + 1
            return "write", True

        return bool(
            self._mutate(
                apply,
                message=f"upstream-sync: release writer lease {handle.scope}",
                bump_revision=False,
            )
        )


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def _validate_state_ref(ref: str) -> str:
    """The state ref is a *branch name*, never ``main`` and never a product branch."""
    if not isinstance(ref, str) or not ref or ref.startswith("/") or ref.endswith("/"):
        raise ContractError("the state ref must be a branch name", detail=repr(ref))
    if ref in ("main", "master", "HEAD", "refs/heads/main", "refs/heads/master"):
        raise ContractError("the remote ledger must never live on the default branch", detail=repr(ref))
    if any(character in ref for character in ("..", "//", "@{", "\\")):
        raise ContractError("malformed state ref", detail=repr(ref))
    if any(character.isspace() for character in ref):
        raise ContractError("the state ref must not contain whitespace", detail=repr(ref))
    return ref


def encode_document(document: Mapping[str, Any]) -> bytes:
    """Deterministic bytes of a ledger document (used by tests and by future export)."""
    return (canonical_json(document) + "\n").encode("utf-8")


def decode_document(content: bytes) -> dict[str, Any]:
    """Strictly decode ledger document bytes (no duplicate keys, no NaN)."""
    try:
        parsed = loads_strict(content.decode("utf-8"), max_bytes=MAX_DOCUMENT_BYTES)
    except Exception as exc:
        raise StoreCorruptionError("the ledger document is not strict JSON", detail=str(exc)) from exc
    if not isinstance(parsed, dict):
        raise StoreCorruptionError("the ledger document is not a JSON object")
    return parsed


__all__ = [
    "DEFAULT_CAS_ATTEMPTS",
    "DEFAULT_CAS_BACKOFF",
    "DOCUMENT_SCHEMA_VERSION",
    "KEY_SEPARATOR",
    "RemoteLedger",
    "StateStore",
    "decode_document",
    "encode_document",
]
