"""Schema-level tests for the edge/cloud sync protocol envelope (spec §7.1)."""

import json
from pathlib import Path

import pytest
from jsonschema import ValidationError

from proto import validate_message

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "sync"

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
        validate_message({"operation": "UPSERT"})


def test_rejects_unknown_operation() -> None:
    with pytest.raises(ValidationError):
        validate_message(envelope("MOVE"))


def test_rejects_negative_revision() -> None:
    with pytest.raises(ValidationError):
        validate_message(envelope("HELLO", revision=-1, manifest_root=SHA, manifest=[]))


# --- declared formats ---------------------------------------------------------


def test_rejects_invalid_msg_id_format() -> None:
    with pytest.raises(ValidationError):
        validate_message(upsert(msg_id="not-a-uuid"))


def test_rejects_invalid_event_id_format() -> None:
    with pytest.raises(ValidationError):
        validate_message(upsert(event_id="not-a-uuid"))


def test_rejects_invalid_timestamp_format() -> None:
    with pytest.raises(ValidationError):
        validate_message(upsert(timestamp="2026-12-04 00:00:00"))


# --- UPSERT -------------------------------------------------------------------


def test_accepts_upsert_with_unified_diff() -> None:
    validate_message(upsert())


def test_rejects_upsert_without_event_id() -> None:
    message = upsert()
    del message["event_id"]
    with pytest.raises(ValidationError):
        validate_message(message)


def test_rejects_upsert_without_path() -> None:
    message = upsert()
    del message["path"]
    with pytest.raises(ValidationError):
        validate_message(message)


def test_rejects_upsert_without_sha256() -> None:
    message = upsert()
    del message["sha256"]
    with pytest.raises(ValidationError):
        validate_message(message)


def test_rejects_upsert_without_patch_or_content() -> None:
    message = upsert()
    del message["patch_or_content"]
    with pytest.raises(ValidationError):
        validate_message(message)


# --- DELETE -------------------------------------------------------------------


def test_accepts_delete_with_base_hash() -> None:
    validate_message(
        envelope(
            "DELETE",
            event_id=EVENT_ID,
            path="src/a.py",
            base_sha256=OTHER_SHA,
        )
    )


def test_rejects_delete_without_event_id() -> None:
    message = envelope("DELETE", path="src/a.py", base_sha256=OTHER_SHA)
    with pytest.raises(ValidationError):
        validate_message(message)


def test_rejects_delete_without_path() -> None:
    message = envelope("DELETE", event_id=EVENT_ID, base_sha256=OTHER_SHA)
    with pytest.raises(ValidationError):
        validate_message(message)


# --- CONFLICT -----------------------------------------------------------------


def test_accepts_conflict_with_both_hashes() -> None:
    validate_message(conflict())


def test_rejects_conflict_without_conflict_object() -> None:
    message = conflict()
    del message["conflict"]
    with pytest.raises(ValidationError):
        validate_message(message)


# --- SYNC_ACK -----------------------------------------------------------------


def test_accepts_ack_with_needs_full() -> None:
    validate_message(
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
        }
    )


def test_rejects_ack_without_applied_revision() -> None:
    message = envelope("SYNC_ACK", ack_msg_id=ACK_ID)
    with pytest.raises(ValidationError):
        validate_message(message)


def test_rejects_needs_full_outside_sync_ack() -> None:
    with pytest.raises(ValidationError):
        validate_message(
            envelope(
                "HELLO",
                manifest_root=SHA,
                manifest=[],
                needs_full=True,
            )
        )


# --- HELLO / RECONCILE --------------------------------------------------------


def test_accepts_hello_with_manifest() -> None:
    validate_message(
        envelope(
            "HELLO",
            manifest_root=SHA,
            manifest=[{"path": "src/a.py", "sha256": SHA, "size": 1, "mode": 420, "deleted": False}],
        )
    )


def test_rejects_hello_without_manifest_root() -> None:
    with pytest.raises(ValidationError):
        validate_message(envelope("HELLO", manifest=[]))


def test_rejects_hello_without_manifest() -> None:
    with pytest.raises(ValidationError):
        validate_message(envelope("HELLO", manifest_root=SHA))


def test_accepts_reconcile_with_manifest() -> None:
    validate_message(envelope("RECONCILE", manifest_root=SHA, manifest=[]))


def test_rejects_reconcile_without_manifest_root() -> None:
    with pytest.raises(ValidationError):
        validate_message(envelope("RECONCILE", manifest=[]))


def test_rejects_reconcile_without_manifest() -> None:
    with pytest.raises(ValidationError):
        validate_message(envelope("RECONCILE", manifest_root=SHA))


# --- path safety (spec §7.1.1 / global constraints) ---------------------------


def test_rejects_absolute_path() -> None:
    with pytest.raises(ValidationError):
        validate_message(upsert(path="/etc/passwd"))


def test_rejects_parent_traversal_path() -> None:
    with pytest.raises(ValidationError):
        validate_message(upsert(path="src/../../etc/passwd"))


def test_rejects_nul_in_path() -> None:
    with pytest.raises(ValidationError):
        validate_message(upsert(path="src/a\x00.py"))


def test_rejects_windows_drive_path() -> None:
    with pytest.raises(ValidationError):
        validate_message(upsert(path="C:\\win"))


def test_rejects_windows_drive_path_with_forward_slash() -> None:
    with pytest.raises(ValidationError):
        validate_message(upsert(path="C:/win"))


def test_rejects_backslash_path() -> None:
    with pytest.raises(ValidationError):
        validate_message(upsert(path="dir\\a.py"))


def test_accepts_double_dot_inside_filename() -> None:
    validate_message(upsert(path="a..b"))


# --- ERROR --------------------------------------------------------------------


def _fixture(name: str) -> object:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def test_accepts_fixture_error_envelope() -> None:
    validate_message(_fixture("valid_error.json"))


def test_rejects_fixture_error_without_code() -> None:
    with pytest.raises(ValidationError):
        validate_message(_fixture("invalid_error_missing_code.json"))


def test_rejects_error_without_message() -> None:
    message = _fixture("valid_error.json")
    del message["message"]
    with pytest.raises(ValidationError):
        validate_message(message)


def test_error_envelope_allows_retryable_and_correlation() -> None:
    message = _fixture("valid_error.json")
    message["retryable"] = True
    validate_message(message)


# --- fixed fixtures -----------------------------------------------------------


def test_accepts_fixture_upsert_and_conflict() -> None:
    validate_message(_fixture("valid_upsert.json"))
    validate_message(_fixture("valid_conflict.json"))


def test_accepts_fixture_manifest_and_needs_full_ack() -> None:
    validate_message(
        envelope(
            "HELLO",
            manifest_root=SHA,
            manifest=_fixture("valid_manifest.json"),
        )
    )
    validate_message(_fixture("valid_ack_needs_full.json"))


def test_rejects_fixture_absolute_path() -> None:
    with pytest.raises(ValidationError):
        validate_message(_fixture("invalid_upsert_absolute_path.json"))
