"""Durable progress state for UpstreamSync (task U05).

The ledger is the only module allowed to mutate durable state (``docs/architecture.md`` §
Layering rule 2).  It answers four questions for the rest of the tool:

* how far did we already account for each ``(repo, ref, stream)``?  (:class:`Cursor`)
* which task ids did we promise to create, and how far did that get?  (:class:`Intent`)
* what did we decide about each event?  (:class:`Record` dispositions)
* who is allowed to write right now?  (writer leases)

Two interchangeable backends implement :class:`~upstream_sync.ledger.base.Ledger`:

* :class:`~upstream_sync.ledger.local.LocalLedger` — SQLite (WAL, one transaction per write,
  exclusive OS file lock) for the local executor;
* :class:`~upstream_sync.ledger.remote.RemoteLedger` — one CAS-updated JSON document on the
  ``upstream-state`` ref for the cloud executor.

:class:`~upstream_sync.ledger.base.ScanDriver` runs the ordered protocol
``intent -> create -> verify -> commit_cursor -> record`` with one durable step per method, so
a crash can be injected between any two of them and recovery follows the table in
:mod:`upstream_sync.ledger.base`.
"""

from __future__ import annotations

from .base import (
    DEFAULT_DISPOSITION,
    DEFAULT_LEASE_SECONDS,
    DEFAULT_LOOKUP_ATTEMPTS,
    DEFAULT_MAX_RETRY_DELAY,
    DEFAULT_RETRY_DELAY,
    DEFAULT_RETRY_JITTER,
    DEFAULT_VERIFY_ATTEMPTS,
    CreatedIssue,
    EventPlan,
    IssueSnapshot,
    Ledger,
    PlannedEvent,
    ScanBackend,
    ScanDriver,
    ScanLease,
    ScanOutcome,
    ScanPlan,
    WriterLeaseHandle,
)
from .local import LocalLedger, OSFileLock
from .records import (
    ALLOWED_EVIDENCE_KEYS,
    BLOCK_REASONS,
    BLOCKING_CURSOR_INTENT_STATES,
    DISPOSITIONS,
    EVIDENCE_KINDS,
    EXECUTOR_MODES,
    INTENT_STATES,
    MAX_PUBLIC_STRING_LENGTH,
    OUTSTANDING_INTENT_STATES,
    SCAN_SCOPE,
    TERMINAL_DISPOSITIONS,
    AmbiguousStateError,
    BlockedError,
    Claim,
    Cursor,
    CursorConflictError,
    CursorRegressionError,
    ExecutorModeError,
    Intent,
    IntentConflictError,
    IntentStateError,
    LeaseConflictError,
    LeaseFence,
    LedgerError,
    Record,
    RecordConflictError,
    StaleFenceError,
    StoreCorruptionError,
    WriterLease,
    assert_public_document,
    cursor_digest,
    digest_text,
    digest_value,
    payload_digest,
    record_digest,
    repo_scope,
    validate_block_reason,
    validate_evidence,
    validate_payload,
    validate_reason_detail,
)
from .remote import (
    DEFAULT_CAS_ATTEMPTS,
    DEFAULT_CAS_BACKOFF,
    DEFAULT_CAS_MAX_BACKOFF,
    DOCUMENT_SCHEMA_VERSION,
    RemoteLedger,
    StateStore,
    decode_document,
    encode_document,
)

__all__ = [
    "ALLOWED_EVIDENCE_KEYS",
    "BLOCKING_CURSOR_INTENT_STATES",
    "BLOCK_REASONS",
    "DEFAULT_CAS_ATTEMPTS",
    "DEFAULT_CAS_BACKOFF",
    "DEFAULT_CAS_MAX_BACKOFF",
    "DEFAULT_MAX_RETRY_DELAY",
    "DEFAULT_RETRY_JITTER",
    "EVIDENCE_KINDS",
    "MAX_PUBLIC_STRING_LENGTH",
    "DEFAULT_DISPOSITION",
    "DEFAULT_LEASE_SECONDS",
    "DEFAULT_LOOKUP_ATTEMPTS",
    "DEFAULT_RETRY_DELAY",
    "DEFAULT_VERIFY_ATTEMPTS",
    "DISPOSITIONS",
    "DOCUMENT_SCHEMA_VERSION",
    "EXECUTOR_MODES",
    "INTENT_STATES",
    "OUTSTANDING_INTENT_STATES",
    "SCAN_SCOPE",
    "TERMINAL_DISPOSITIONS",
    "AmbiguousStateError",
    "BlockedError",
    "Claim",
    "CreatedIssue",
    "Cursor",
    "CursorConflictError",
    "CursorRegressionError",
    "EventPlan",
    "ExecutorModeError",
    "Intent",
    "IntentConflictError",
    "IntentStateError",
    "IssueSnapshot",
    "LeaseConflictError",
    "LeaseFence",
    "Ledger",
    "LedgerError",
    "LocalLedger",
    "OSFileLock",
    "PlannedEvent",
    "Record",
    "RecordConflictError",
    "RemoteLedger",
    "ScanBackend",
    "ScanDriver",
    "ScanLease",
    "ScanOutcome",
    "ScanPlan",
    "StaleFenceError",
    "StateStore",
    "StoreCorruptionError",
    "WriterLease",
    "WriterLeaseHandle",
    "assert_public_document",
    "cursor_digest",
    "decode_document",
    "digest_text",
    "digest_value",
    "encode_document",
    "payload_digest",
    "record_digest",
    "repo_scope",
    "validate_block_reason",
    "validate_evidence",
    "validate_payload",
    "validate_reason_detail",
]
