"""Schema-level tests for the edge/cloud sync protocol envelope (spec §7.1)."""

import json
from pathlib import Path

import pytest
from jsonschema import ValidationError, validate

SCHEMA = json.loads((Path(__file__).parents[2] / "proto" / "sync_protocol.json").read_text())

MSG_ID = "00000000-0000-0000-0000-000000000001"
EVENT_ID = "00000000-0000-0000-0000-000000000002"
ACK_ID = "00000000-0000-0000-0000-000000000003"
SHA = "a" * 64
OTHER_SHA = "b" * 64
TIMESTAMP = "2026-12-04T00:00:00Z"


def envelope(operation: str, **fields: object) -> dict:
    message = {
        "msg_id": MSG_ID,
        "workspace_id": "ws1",
        "device_id": "dev1",
        "revision": 1,
        "operation": operation,
        "timestamp": TIMESTAMP,
    }
    message.update(fields)
    return message


def upsert(**fields: object) -> dict:
    body = {
        "event_id": EVENT_ID,
        "path": "src/a.py",
        "sha256": SHA,
        "base_sha256": None,
        "patch_or_content": {
            "kind": "unified_diff",
            "base_sha256": OTHER_SHA,
            "diff": "--- a/src/a.py\n+++ b/src/a.py\n",
        },
    }
    body.update(fields)
    return envelope("UPSERT", **body)


def conflict(**fields: object) -> dict:
    body = {
        "event_id": EVENT_ID,
        "path": "src/a.py",
        "conflict": {
            "path": "src/a.py",
            "local_sha256": SHA,
            "remote_sha256": OTHER_SHA,
            "base_sha256": "c" * 64,
            "local_conflict_path": "src/a.py.local.conflict",
        },
    }
    body.update(fields)
    return envelope("CONFLICT", **body)


# --- required envelope fields -------------------------------------------------


def test_rejects_invalid_envelope() -> None:
    with pytest.raises(ValidationError):
        validate({"operation": "UPSERT"}, SCHEMA)


def test_rejects_unknown_operation() -> None:
    with pytest.raises(ValidationError):
        validate(envelope("MOVE"), SCHEMA)


def test_rejects_negative_revision() -> None:
    with pytest.raises(ValidationError):
        validate(envelope("HELLO", revision=-1, manifest_root=SHA, manifest=[]), SCHEMA)


# --- UPSERT -------------------------------------------------------------------


def test_accepts_upsert_with_unified_diff() -> None:
    validate(upsert(), SCHEMA)


def test_rejects_upsert_without_event_id() -> None:
    message = upsert()
    del message["event_id"]
    with pytest.raises(ValidationError):
        validate(message, SCHEMA)


def test_rejects_upsert_without_path() -> None:
    message = upsert()
    del message["path"]
    with pytest.raises(ValidationError):
        validate(message, SCHEMA)


def test_rejects_upsert_without_sha256() -> None:
    message = upsert()
    del message["sha256"]
    with pytest.raises(ValidationError):
        validate(message, SCHEMA)


def test_rejects_upsert_without_patch_or_content() -> None:
    message = upsert()
    del message["patch_or_content"]
    with pytest.raises(ValidationError):
        validate(message, SCHEMA)


# --- DELETE -------------------------------------------------------------------


def test_accepts_delete_with_base_hash() -> None:
    validate(
        envelope(
            "DELETE",
            event_id=EVENT_ID,
            path="src/a.py",
            base_sha256=OTHER_SHA,
        ),
        SCHEMA,
    )


def test_rejects_delete_without_event_id() -> None:
    message = envelope("DELETE", path="src/a.py", base_sha256=OTHER_SHA)
    with pytest.raises(ValidationError):
        validate(message, SCHEMA)


def test_rejects_delete_without_path() -> None:
    message = envelope("DELETE", event_id=EVENT_ID, base_sha256=OTHER_SHA)
    with pytest.raises(ValidationError):
        validate(message, SCHEMA)


# --- CONFLICT -----------------------------------------------------------------


def test_accepts_conflict_with_both_hashes() -> None:
    validate(conflict(), SCHEMA)


def test_rejects_conflict_without_conflict_object() -> None:
    message = conflict()
    del message["conflict"]
    with pytest.raises(ValidationError):
        validate(message, SCHEMA)


# --- SYNC_ACK -----------------------------------------------------------------


def test_accepts_ack_with_needs_full() -> None:
    validate(
        {
            "msg_id": MSG_ID,
            "workspace_id": "ws1",
            "device_id": "dev1",
            "revision": 1,
            "operation": "SYNC_ACK",
            "ack_msg_id": ACK_ID,
            "applied_revision": 2,
            "needs_full": True,
            "timestamp": TIMESTAMP,
        },
        SCHEMA,
    )


def test_rejects_ack_without_applied_revision() -> None:
    message = envelope("SYNC_ACK", ack_msg_id=ACK_ID)
    with pytest.raises(ValidationError):
        validate(message, SCHEMA)


def test_rejects_needs_full_outside_sync_ack() -> None:
    with pytest.raises(ValidationError):
        validate(
            envelope(
                "HELLO",
                manifest_root=SHA,
                manifest=[],
                needs_full=True,
            ),
            SCHEMA,
        )


# --- HELLO / RECONCILE --------------------------------------------------------


def test_accepts_hello_with_manifest() -> None:
    validate(
        envelope(
            "HELLO",
            manifest_root=SHA,
            manifest=[{"path": "src/a.py", "sha256": SHA, "size": 1, "mode": 420, "deleted": False}],
        ),
        SCHEMA,
    )


def test_rejects_hello_without_manifest_root() -> None:
    with pytest.raises(ValidationError):
        validate(envelope("HELLO", manifest=[]), SCHEMA)


def test_rejects_hello_without_manifest() -> None:
    with pytest.raises(ValidationError):
        validate(envelope("HELLO", manifest_root=SHA), SCHEMA)


def test_accepts_reconcile_with_manifest() -> None:
    validate(envelope("RECONCILE", manifest_root=SHA, manifest=[]), SCHEMA)


def test_rejects_reconcile_without_manifest_root() -> None:
    with pytest.raises(ValidationError):
        validate(envelope("RECONCILE", manifest=[]), SCHEMA)


def test_rejects_reconcile_without_manifest() -> None:
    with pytest.raises(ValidationError):
        validate(envelope("RECONCILE", manifest_root=SHA), SCHEMA)


# --- path safety (spec §7.1.1 / global constraints) ---------------------------


def test_rejects_absolute_path() -> None:
    with pytest.raises(ValidationError):
        validate(upsert(path="/etc/passwd"), SCHEMA)


def test_rejects_parent_traversal_path() -> None:
    with pytest.raises(ValidationError):
        validate(upsert(path="src/../../etc/passwd"), SCHEMA)


def test_rejects_nul_in_path() -> None:
    with pytest.raises(ValidationError):
        validate(upsert(path="src/a\x00.py"), SCHEMA)
