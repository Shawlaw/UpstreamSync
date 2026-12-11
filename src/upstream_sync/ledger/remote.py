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
    (``PolicyError``, exit 7), when any string is longer than 300 characters or holds control
    characters, and when an ``https://`` value points at a repository outside the allow-list
    (``evidence_repositories``, default: the repository that owns the state ref).  Event ids are
    validated against the four canonical contract shapes, so a free-form blob cannot be
    published as an id either.  Four layers, all tested.

Read-your-own-write is tolerated, not assumed
    GitHub's contents API is eventually consistent: a read issued right after a successful
    write can still return the previous blob.  Mutations therefore return *the state they
    committed* (computed from the document they wrote) instead of re-reading, and
    ``put_cursor`` retries within the CAS bound when the replica it read has not yet caught up
    with the intent verification it is confirming.  A stale read never causes a duplicate issue
    in the first place, because the driver always searches for the existing marker before
    creating (see :mod:`upstream_sync.ledger.base`).

The document is versioned, migratable and deterministic
    ``schema_version`` is checked on every read (an unknown version is refused, never guessed)
    and older documents are upgraded in memory and written back as the current version on the
    next mutation, so a state ref written by an earlier build stays readable instead of failing
    closed on an incompatible field.  Every stored digest is recomputed (a hand-edited document
    is ``StoreCorruptionError``), including the record's **evidence** map: it is re-hashed with
    the same canonical :func:`~upstream_sync.ledger.records.digest_value` the writer used, so
    editing ``evidence.issue_number`` while leaving both declared digests in place is refused
    on every read (open, refresh after a CAS write, read-only open).  Intent entries are not
    digest-signed as a whole — ``payload_digest``/``body_digest`` cover the payload and the
    verified issue body, while the intent's ``issue_number``/``issue_url`` are verification
    bookkeeping written next to them.  A remote export never follows those fields to locate a
    carrier (the record's evidence is the carrier) and the issue URL / body-digest checks refuse
    a wrong carrier, so they cannot redirect a task.  An editor who changes evidence *and*
    consistently recomputes both digests produces a different document this tool cannot tell
    from a legitimately written one; the state ref therefore has to be treated as trusted state
    (write access is the state token).  The bytes written are key-sorted compact JSON with a
    trailing newline — identical state produces identical bytes, so a diff of the state ref is
    reviewable.  The document is also size bounded: an oversized document is a bug, and a bug
    must not be committed.

Leases live in the document but do not bump ``revision``
    ``revision`` counts content mutations; a lease acquire/release is ephemeral coordination.
    Bumping ``revision`` for a lease would blur what "the state changed" means.  A separate
    ``lease_epoch`` advances monotonically so a takeover is visible.

    Not bumping ``revision`` does **not** make a lease write cheap: every write is a git commit
    on the state ref.  That is why ``ScanDriver.run`` plans first and only takes a lease when
    there is something to do — a scan with no pending event and no lost record performs **zero**
    PUTs and leaves the document byte-identical (proved by a test that counts the PUTs).

A *mutating* scan still writes leases; an idle one writes nothing
    ``ScanDriver.run`` therefore plans first and returns before touching a lease when there is
    nothing to do (see below).  When there is work, the two leases cost two acquires and two
    releases on top of the content writes, which is the price of a write path that cannot be
    double-run.

A takeover needs a liveness answer, not just a clock
    An expired lease *may* be reclaimed, but ``PROTOCOL.md`` §Claim 与证据 requires checking whether the
    owner is actually gone.  ``lease_reclaimer`` is that check: a callable that receives the
    :class:`~upstream_sync.ledger.records.WriterLease` and answers "is this owner still alive?".
    Configure it (a runner that knows its own run ids can answer it) and the ledger both
    reclaims a *live-looking* lease whose owner is provably dead (immediate crash recovery, no
    waiting for the TTL) and refuses to steal an expired lease whose owner is still alive.
    A reclaimer that raises is treated as "alive" — fail closed.  With no reclaimer the expiry
    itself is the only liveness signal, which is why every claim carries the lease fence: a
    writer that was taken over cannot claim a task any more.
"""

from __future__ import annotations

import base64
import copy
import random
import time
from collections.abc import Callable, Collection, Mapping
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
    Claim,
    Cursor,
    ExecutorModeError,
    Intent,
    IntentStateError,
    LeaseConflictError,
    LeaseFence,
    Record,
    StaleFenceError,
    StoreCorruptionError,
    WriterLease,
    assert_public_document,
    canonical_json,
    cursor_digest,
    decide_abandon,
    decide_begin_intent,
    decide_block_resolution,
    decide_claim_intent,
    decide_cursor_advance,
    decide_lease,
    decide_lease_renewal,
    decide_mark_created,
    decide_mark_verified,
    decide_record,
    digest_value,
    intent_evidence_problem,
    new_lease_token,
    record_digest,
    utc_now,
    validate_block_reason,
    validate_count,
    validate_digest,
    validate_disposition,
    validate_event_id,
    validate_evidence,
    validate_lease_fence,
    validate_lease_seconds,
    validate_mode,
    validate_operator_note,
    validate_owner,
    validate_payload,
    validate_reason_detail,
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
#: ``2`` added ``intents.*.claimed_by`` and the ``resolutions`` audit list; ``3`` added
#: ``intents.*.observed_digest`` (the acknowledged content of a ``content-changed`` block);
#: ``4`` added ``intents.*.blocked_from_state`` (what ``accept_content`` restores) and the two
#: digests in the audit entries.  Older documents are still *read* (upgraded in memory, written
#: back as ``4`` on the next mutation) so a state ref written by an earlier build stays readable.
DOCUMENT_SCHEMA_VERSION = "4"
#: Document versions this build can read.
SUPPORTED_DOCUMENT_VERSIONS: tuple[str, ...] = ("1", "2", "3", "4")
#: CAS attempts before the write is reported as lost.
DEFAULT_CAS_ATTEMPTS = 5
#: First (injectable) delay between CAS attempts, in seconds.  Non-zero: a retry loop that never
#: sleeps just re-reads the same stale replica three more times.
DEFAULT_CAS_BACKOFF = 0.5
#: Cap for the exponential CAS delay (seconds).
DEFAULT_CAS_MAX_BACKOFF = 8.0
#: Fraction of the CAS delay that is jittered away.
DEFAULT_CAS_JITTER = 0.5
#: How many BLOCKED resolutions the public audit list keeps (older entries fall off the end).
MAX_RESOLUTIONS = 50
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
        "claimed_by",
        "observed_digest",
        "blocked_from_state",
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
        "resolutions",
    }
)
_RESOLUTION_FIELDS = frozenset(
    {
        "task_id",
        "operator",
        "issue",
        "reason",
        "state",
        "payload_digest",
        "observed_digest",
        "at",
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
        cas_max_backoff: float = DEFAULT_CAS_MAX_BACKOFF,
        cas_jitter: float = DEFAULT_CAS_JITTER,
        max_document_bytes: int = MAX_DOCUMENT_BYTES,
        lease_reclaimer: Callable[[WriterLease], bool] | None = None,
        evidence_repositories: Collection[str] | None = None,
        evidence_hosts: Collection[str] | None = None,
        rand: Callable[[], float] = random.random,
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
            isinstance(cas_max_backoff, bool)
            or not isinstance(cas_max_backoff, (int, float))
            or cas_max_backoff < cas_backoff
        ):
            raise ContractError(
                "cas_max_backoff must be a number >= cas_backoff", detail=repr(cas_max_backoff)
            )
        if (
            isinstance(cas_jitter, bool)
            or not isinstance(cas_jitter, (int, float))
            or not 0 <= cas_jitter <= 1
        ):
            raise ContractError("cas_jitter must be between 0 and 1", detail=repr(cas_jitter))
        if lease_reclaimer is not None and not callable(lease_reclaimer):
            raise ContractError("lease_reclaimer must be callable or None")
        if (
            isinstance(max_document_bytes, bool)
            or not isinstance(max_document_bytes, int)
            or max_document_bytes < 1024
        ):
            raise ContractError("max_document_bytes must be an integer >= 1024")
        self._cas_attempts = cas_attempts
        self._cas_backoff = float(cas_backoff)
        self._cas_max_backoff = float(cas_max_backoff)
        self._cas_jitter = float(cas_jitter)
        self._max_document_bytes = max_document_bytes
        self._lease_reclaimer = lease_reclaimer
        self._rand = rand
        if evidence_repositories is None:
            # Public metadata may name the repository that owns the state ref, and nothing else:
            # an issue URL of some *other* repository could name a private project.
            allowed: tuple[str, ...] = (self._state_repo,)
        else:
            allowed = tuple(validate_repo(item) for item in evidence_repositories)
        self._evidence_repositories = frozenset(item.casefold() for item in allowed)
        hosts: tuple[str, ...] = ("github.com",) if evidence_hosts is None else tuple(evidence_hosts)
        for host in hosts:
            if not isinstance(host, str) or not host or "/" in host or " " in host:
                raise ContractError("evidence_hosts must be bare host names", detail=repr(host))
        self._evidence_hosts = frozenset(host.casefold() for host in hosts)
        #: Whether the state document existed at the latest read; ``None`` until one happens.
        #: A read failure raises, so ``False`` always means "the store answered: no document".
        self._initialised: bool | None = None

    # -- introspection ----------------------------------------------------
    @property
    def state_repo(self) -> str:
        return self._state_repo

    @property
    def ref(self) -> str:
        return self._ref

    @property
    def evidence_repositories(self) -> frozenset[str]:
        """Repositories whose URLs may appear in the public document (case-folded)."""
        return self._evidence_repositories

    @property
    def evidence_hosts(self) -> frozenset[str]:
        """Hosts whose URLs may appear in the public document (case-folded)."""
        return self._evidence_hosts

    @property
    def executor_mode(self) -> str:
        return self._mode

    def now(self) -> float:
        return float(self._clock())

    @property
    def revision(self) -> int:
        document, _sha = self._read_document()
        return int(document["revision"])

    @property
    def initialised(self) -> bool:
        """Whether the state document existed at the latest read.

        Every document read refreshes the answer, and a write that creates the document
        counts as initialised.  The first access before any read performs one (validating)
        read, so this property is never a stale guess.  A network/auth failure or a corrupt
        document raises instead of answering ``False``: "not initialised" must only ever
        describe a store that explicitly said it has no document.
        """
        if self._initialised is None:
            self._read_document()
        return bool(self._initialised)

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
            "resolutions": [],
        }

    def _read_document(self) -> tuple[dict[str, Any], str | None]:
        """Read and validate the document; returns ``(document, blob_sha_or_None)``."""
        ledger_ref = self._store.read_state_ledger(self._state_repo, ref=self._ref)
        if ledger_ref is None:
            self._initialised = False
            return self._empty_document(), None
        document = self._parse(ledger_ref.content)
        self._initialised = True
        return document, ledger_ref.sha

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
        version = document.get("schema_version")
        if version not in SUPPORTED_DOCUMENT_VERSIONS:
            raise StoreCorruptionError(
                "the remote ledger uses an unsupported schema version",
                detail=(
                    f"found {version!r}, supported {list(SUPPORTED_DOCUMENT_VERSIONS)!r}; refusing to guess"
                ),
            )
        if version != DOCUMENT_SCHEMA_VERSION:
            self._upgrade_document(document, str(version))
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
        resolutions = document.get("resolutions", [])
        if not isinstance(resolutions, list) or len(resolutions) > MAX_RESOLUTIONS:
            raise StoreCorruptionError("the remote ledger resolutions audit is malformed")
        for entry in resolutions:
            if not isinstance(entry, dict) or set(entry) != _RESOLUTION_FIELDS:
                raise StoreCorruptionError("malformed resolution entry")
        self._validate_entries(document)
        return document

    @staticmethod
    def _upgrade_document(document: dict[str, Any], version: str) -> None:
        """Bring an older document up to the current shape *in memory* (the next write emits 3).

        Two different kinds of gap are filled: fields that simply did not exist yet, and entries
        whose *shape* changed (the ``resolutions`` audit entries written by ``1`` have five fields
        and no ``state``, so they are normalised here rather than rejected by the validator later).
        """
        if version not in ("1", "2", "3"):  # pragma: no cover - defensive: supported but unhandled
            raise StoreCorruptionError(
                "the remote ledger document cannot be upgraded",
                detail=f"no upgrade path from schema {version!r}",
            )
        intents = document.get("intents", {})
        if isinstance(intents, dict):
            for entry in intents.values():
                if isinstance(entry, dict):
                    entry.setdefault("claimed_by", None)
                    entry.setdefault("observed_digest", None)
                    # A pre-schema-4 block did not record which state it came from, and it is
                    # *not* inferable: those builds allowed ``content-changed`` from
                    # ``pending``/``creating``/``created`` as well as ``verified``.  Leave it
                    # ``None``; ``decide_block_resolution`` then refuses ``accept_content``
                    # rather than fabricating a ``verified`` state for a phantom event.
                    entry.setdefault("blocked_from_state", None)
        resolutions = document.setdefault("resolutions", [])
        if isinstance(resolutions, list):
            for entry in resolutions:
                if isinstance(entry, dict):
                    # A schema-1 entry predates ``state``: that build always restored ``pending``.
                    entry.setdefault("state", "pending")
                    entry.setdefault("payload_digest", None)
                    entry.setdefault("observed_digest", None)
        document["schema_version"] = DOCUMENT_SCHEMA_VERSION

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
            intent = self._intent_from_entry(str(key), entry)
            problem = intent_evidence_problem(intent)
            if problem is not None:
                # A fabricated state must never be trusted: it would mark an event handled with
                # no issue in existence (U05R6-F1).
                raise StoreCorruptionError(
                    "intent state is not backed by evidence", detail=f"{key}: {problem}"
                )
            if intent.claimed_by is not None:
                try:
                    validate_owner(intent.claimed_by)
                except ContractError as exc:
                    raise StoreCorruptionError(
                        "intent records an invalid claiming owner", detail=str(key)
                    ) from exc
            # The digests are the identity: a malformed one is corruption, not data.
            for field in ("payload_digest", "body_digest", "observed_digest"):
                if entry[field] is None:
                    continue
                try:
                    validate_digest(entry[field], label=f"intents.{field}")
                except ContractError as exc:  # pragma: no cover - message only
                    raise StoreCorruptionError("malformed intent digest", detail=f"{key}: {field}") from exc
            if entry["state"] not in INTENT_STATES:
                raise StoreCorruptionError("malformed intent state", detail=str(key))
            self._intent_from_entry(str(key), entry)
        for key, entry in document["records"].items():
            if not isinstance(entry, dict) or set(entry) != _RECORD_FIELDS:
                raise StoreCorruptionError("malformed record entry", detail=str(key))
            record = self._record_from_entry(str(key), entry)
            # F02: ``record_digest`` binds only the *declared* evidence digest, so the evidence
            # map itself must be re-derived with the same canonical ``digest_value`` the writer
            # used.  Without this an edited ``evidence.issue_number`` travels with unchanged
            # digests.  Fail closed, name the task id, and never "repair" the document.
            if digest_value(record.evidence) != record.evidence_digest:
                raise StoreCorruptionError("stored evidence does not match its digest", detail=str(key))
            if record.digest != record_digest(record):
                raise StoreCorruptionError("stored record failed its digest check", detail=str(key))
        for key, entry in document["leases"].items():
            if not isinstance(entry, dict) or set(entry) != _LEASE_FIELDS:
                raise StoreCorruptionError("malformed lease entry", detail=str(key))
            lease = self._lease_from_entry(str(key), entry)
            for field in ("owner", "previous_owner"):
                value = getattr(lease, field)
                if value is None:
                    continue
                try:
                    validate_owner(value)
                except ContractError as exc:
                    raise StoreCorruptionError("lease records an invalid owner", detail=str(key)) from exc
        for entry in document.get("resolutions", []):
            if not isinstance(entry, dict):
                continue
            try:
                validate_owner(entry.get("operator"))
            except ContractError as exc:
                raise StoreCorruptionError(
                    "resolution records an invalid operator", detail=str(entry.get("task_id"))
                ) from exc

    def _encode(self, document: Mapping[str, Any]) -> str:
        """Validate and deterministically encode the document as base64 for the contents API."""
        assert_public_document(
            document,
            allowed_repositories=self._evidence_repositories,
            allowed_hosts=self._evidence_hosts,
        )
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
                self._wait(attempt)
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
                self._wait(attempt)
                continue
            # A successful write created the document if it did not exist yet.
            self._initialised = True
            return payload
        raise StateError(
            "the remote ledger update lost the CAS race too many times",
            detail=(
                f"{self._state_repo}@{self._ref}: {self._cas_attempts} attempts; last conflict: {conflict}"
            ),
        )

    def backoff(self, attempt: int) -> float:
        """Exponential, capped, jittered CAS delay for the ``attempt``-th retry (1-based)."""
        if attempt < 1 or self._cas_backoff <= 0:
            return 0.0
        capped = min(self._cas_backoff * (2 ** (attempt - 1)), self._cas_max_backoff)
        return capped * (1.0 - self._cas_jitter * min(max(self._rand(), 0.0), 1.0))

    def _wait(self, attempt: int) -> None:
        delay = self.backoff(attempt)
        if delay > 0:
            self._sleep(delay)

    def _owner_is_alive(self, lease: WriterLease) -> bool:
        """Ask the configured liveness source; a failing check counts as "alive" (fail closed)."""
        if self._lease_reclaimer is None:
            return True
        try:
            return bool(self._lease_reclaimer(lease))
        except Exception:  # a broken liveness probe must never authorise a takeover
            return True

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
            reason_detail=None,  # never published: it is human text (local store only)
            claimed_by=entry["claimed_by"],
            observed_digest=entry["observed_digest"],
            blocked_from_state=entry["blocked_from_state"],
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
            "claimed_by": intent.claimed_by,
            "observed_digest": intent.observed_digest,
            "blocked_from_state": intent.blocked_from_state,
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
        validate_count(cursor.position, label="cursor position", minimum=0)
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
        if position is not None:
            validate_count(position, label="position", minimum=0)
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

    def mark_intent_creating(
        self,
        task_id: str,
        *,
        attempt: int = 1,
        fence: LeaseFence | None = None,
    ) -> Claim:
        task_id = validate_task_id(task_id)
        validate_count(attempt, label="attempt")
        validate_lease_fence(fence)

        def apply(document: dict[str, Any]) -> tuple[str, Any]:
            entry = document["intents"].get(task_id)
            if entry is None:
                raise IntentStateError("no intent is recorded for this task", detail=task_id)
            intent = self._intent_from_entry(task_id, entry)
            lease = None
            if fence is not None:
                lease_entry = document["leases"].get(fence.scope)
                lease = None if lease_entry is None else self._lease_from_entry(fence.scope, lease_entry)
            decision = decide_claim_intent(intent, fence=fence, lease=lease)
            if decision == "noop":
                return "noop", Claim(applied=False, previous_state=intent.state, intent=intent)
            updated = replace(
                intent,
                state="creating",
                attempts=max(intent.attempts, attempt),
                claimed_by=fence.owner if fence is not None else None,
                updated_at=utc_now(self._clock),
            )
            document["intents"][task_id] = self._intent_entry(updated)
            return "write", Claim(applied=True, previous_state=intent.state, intent=updated)

        return self._mutate(apply, message=f"upstream-sync: claim intent {task_id}")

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

    def abandon_intent(
        self,
        task_id: str,
        reason: str,
        *,
        detail: str | None = None,
        observed_digest: str | None = None,
    ) -> Intent:
        task_id = validate_task_id(task_id)
        reason = validate_block_reason(reason)
        # ``detail`` is human text: it is deliberately *not* written to the public document.
        validate_reason_detail(detail)

        def apply(document: dict[str, Any]) -> tuple[str, Any]:
            entry = document["intents"].get(task_id)
            if entry is None:
                raise IntentStateError("no intent is recorded for this task", detail=task_id)
            intent = self._intent_from_entry(task_id, entry)
            if decide_abandon(intent, reason=reason, observed_digest=observed_digest) == "noop":
                return "noop", intent
            updated = replace(
                intent,
                state="abandoned",
                reason=reason,
                # A later block (e.g. ``create-outcome-unknown``) must not erase the digest an
                # acknowledgement still needs: only a content-change block sets it.
                observed_digest=(observed_digest if observed_digest is not None else intent.observed_digest),
                blocked_from_state=intent.state,
                updated_at=utc_now(self._clock),
            )
            document["intents"][task_id] = self._intent_entry(updated)
            return "write", updated

        return self._mutate(apply, message=f"upstream-sync: block intent {task_id}")

    def resolve_block(
        self,
        task_id: str,
        *,
        operator: str,
        note: str,
        evidence: int | None = None,
        allow_retry: bool = False,
        accept_content: bool = False,
    ) -> Intent:
        task_id = validate_task_id(task_id)
        operator = validate_owner(operator)
        validate_operator_note(note)  # validated, then *not* published (the state ref is public)

        def apply(document: dict[str, Any]) -> tuple[str, Any]:
            entry = document["intents"].get(task_id)
            if entry is None:
                raise IntentStateError("no intent is recorded for this task", detail=task_id)
            intent = self._intent_from_entry(task_id, entry)
            restored_state, number = decide_block_resolution(
                intent,
                evidence_issue=evidence,
                allow_retry=allow_retry,
                accept_content=accept_content,
            )
            now = utc_now(self._clock)
            # The URL is not synthesized here: ``intent.repo`` is the *upstream* repository, and
            # the issue lives in the target repository that owns this state ref.  The number is
            # the durable knowledge; the backend re-reads it and the URL comes back from the API.
            updated = replace(
                intent,
                state=restored_state,
                issue_number=number if number is not None else intent.issue_number,
                reason=None,
                claimed_by=None,
                updated_at=now,
            )
            document["intents"][task_id] = self._intent_entry(updated)
            audit = document.setdefault("resolutions", [])
            audit.append(
                {
                    "task_id": task_id,
                    "operator": operator,
                    "issue": number,
                    "reason": intent.reason,
                    "state": restored_state,
                    "payload_digest": intent.payload_digest,
                    "observed_digest": intent.observed_digest,
                    "at": now,
                }
            )
            del audit[:-MAX_RESOLUTIONS]
            return "write", updated

        return self._mutate(apply, message=f"upstream-sync: resolve block {task_id}")

    def resolutions(self, task_id: str) -> list[dict[str, Any]]:
        """Audit trail of BLOCKED resolutions for one task (oldest first, note never published)."""
        task_id = validate_task_id(task_id)
        document, _sha = self._read_document()
        return [
            {
                "operator": entry["operator"],
                "note": None,
                "evidence": entry["issue"],
                "reason": entry["reason"],
                "restored_state": entry["state"],
                "payload_digest": entry["payload_digest"],
                "observed_digest": entry["observed_digest"],
                "resolved_at": entry["at"],
            }
            for entry in document.get("resolutions", [])
            if isinstance(entry, dict) and entry.get("task_id") == task_id
        ]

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
        lease_seconds = validate_lease_seconds(lease_seconds)

        def apply(document: dict[str, Any]) -> tuple[str, Any]:
            entry = document["leases"].get(scope)
            existing = None if entry is None else self._lease_from_entry(scope, entry)
            moment = self.now()
            decision = decide_lease(existing, scope=scope, owner=owner, now=moment)
            # PROTOCOL.md §Claim 与证据: a takeover has to check liveness, not only a clock.  The check
            # also runs for a lease with the *same* owner string: a workflow re-run naturally
            # reuses its run id, and a dead owner must be reclaimed immediately rather than
            # after the TTL.  Same owner + alive is still a conflict (two live writers).
            if decision == "held" and existing is not None and not self._owner_is_alive(existing):
                decision = "takeover"
            if (
                decision == "takeover"
                and existing is not None
                and self._lease_reclaimer is not None
                and self._owner_is_alive(existing)
            ):
                raise LeaseConflictError(
                    "the previous lease looks expired but its owner is still alive",
                    detail=(
                        f"{scope}: owner {existing.owner!r} (expires {existing.expires_at}) "
                        "reported alive by the liveness check; refusing to steal the lease"
                    ),
                )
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

    def renew_writer(
        self, handle: WriterLeaseHandle, *, lease_seconds: int | float = DEFAULT_LEASE_SECONDS
    ) -> WriterLease:
        if not isinstance(handle, WriterLeaseHandle):
            raise ContractError("renew_writer expects a WriterLeaseHandle")
        lease_seconds = validate_lease_seconds(lease_seconds)

        def apply(document: dict[str, Any]) -> tuple[str, Any]:
            entry = document["leases"].get(handle.scope)
            if entry is None:
                raise StaleFenceError(
                    "cannot renew a lease that no longer exists",
                    detail=f"{handle.scope}: fence {handle.fence[:8]}…",
                )
            stored = self._lease_from_entry(handle.scope, entry)
            moment = self.now()
            decide_lease_renewal(
                stored,
                fence=LeaseFence.of(stored),
                scope=handle.scope,
                owner=handle.owner,
                now=moment,
            )
            if stored.fence != handle.fence:
                raise StaleFenceError(
                    "cannot renew a lease this writer no longer holds",
                    detail=f"{handle.scope}: fence {handle.fence[:8]}…",
                )
            renewed = replace(stored, expires_at=utc_now(lambda: moment + float(lease_seconds)))
            document["leases"][handle.scope] = self._lease_entry(renewed)
            document["lease_epoch"] = int(document.get("lease_epoch", 0)) + 1
            return "write", renewed

        return self._mutate(
            apply,
            message=f"upstream-sync: renew writer lease {handle.scope}",
            bump_revision=False,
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
