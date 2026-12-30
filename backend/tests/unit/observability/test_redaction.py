from app.observability.redaction import SENSITIVE_KEY_RE, redact, redact_record


def test_masks_sensitive_keys_recursively():
    payload = {"user": {"email": "a@b.com", "password": "x"},
               "headers": {"Authorization": "Bearer abc"}}
    out = redact(payload, "REDACTED")
    assert out["user"]["email"] == "***"
    assert out["user"]["password"] == "***"
    assert out["headers"]["Authorization"] == "***"


def test_masks_patterns_inside_plain_strings():
    out = redact({"note": "key=sk-abcdef123456 phone=13800138000"}, "REDACTED")
    assert "sk-abcdef123456" not in out["note"]
    assert "13800138000" not in out["note"]


def test_full_mode_passthrough_and_metadata_mode_empty():
    payload = {"api_key": "sk-1", "text": "hello"}
    assert redact(payload, "FULL") == payload
    assert redact(payload, "METADATA") is None


def test_record_redaction_keeps_structure_and_drops_bodies_in_metadata():
    rec = {"kind": "trace.start", "input": {"api_key": "sk-1", "q": "hi"}}
    out = redact_record(rec, "METADATA")
    assert out["input"] is None
    assert out["kind"] == "trace.start"

    out2 = redact_record(rec, "REDACTED")
    assert out2["input"]["api_key"] == "***"
    assert out2["input"]["q"] == "hi"


def test_token_counts_ids_and_timestamps_are_never_masked():
    """计数字段/主键/时间戳是观测数据本身，脱敏损坏它们等于丢数据。"""
    rec = {"tenant_id": "00000000-0000-0000-0000-000000000001",
           "trace_id": "a" * 32, "span_id": "b" * 16,
           "start_time": "2026-11-25T00:00:00Z",
           "kind": "llm.close",
           "usage": {"prompt_tokens": 12, "completion_tokens": 8,
                     "total_tokens": 20, "cached_tokens": 0},
           "total_tokens": 20, "total_cost": None,
           "api_key": "sk-should-be-masked"}
    out = redact_record(rec, "REDACTED")
    assert out["tenant_id"] == rec["tenant_id"]
    assert out["trace_id"] == rec["trace_id"]
    assert out["span_id"] == rec["span_id"]
    assert out["start_time"] == rec["start_time"]
    assert out["usage"]["total_tokens"] == 20
    assert out["total_tokens"] == 20
    assert out["total_cost"] is None
    assert out["api_key"] == "***"


def test_masks_anthropic_style_keys():
    key = "sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123456789"
    out = redact({"note": f"key={key}"}, "REDACTED")
    assert key not in out["note"]
    assert "sk-***" in out["note"]


def test_masks_jwt_strings():
    jwt = (
        "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
        "eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkpvaG4ifQ."
        "signature_abc123"
    )
    out = redact({"note": f"token {jwt}"}, "REDACTED")
    assert jwt not in out["note"]
    assert "eyJhbGci" not in out["note"]


def test_masks_url_user_pass_credentials():
    out = redact(
        {"note": "postgresql://edgepilot:s3cr3tpass@db.internal:5432/app"},
        "REDACTED",
    )
    assert "s3cr3tpass" not in out["note"]
    assert "edgepilot:" not in out["note"]
    assert "db.internal:5432/app" in out["note"]


def test_masks_email_addresses_inside_strings():
    out = redact({"note": "contact alice.smith+tag@example.com now"}, "REDACTED")
    assert "alice.smith" not in out["note"]
    assert "example.com" not in out["note"]
    assert out["note"].startswith("contact ") and out["note"].endswith(" now")


def test_metadata_redacts_retained_fields_and_top_level_keys():
    import json

    rec = {
        "kind": "span.close",
        "trace_id": "a" * 32,
        "input": {"prompt": "sk-body-12345678"},
        "metadata": {
            "api_key": "sk-meta-12345678",
            "nested": {"password": "p@ssw0rd", "safe": "hello"},
            "note": "call 13800138000",
        },
        "error": {
            "code": "auth_failed",
            "message": "Authorization: Bearer abc.def.ghi",
            "email": "alice@example.com",
        },
        "meta": {"authorization": "Bearer token-value", "id_card": "110101199001011234"},
        "links": [{"url": "postgresql://edgepilot:s3cr3t@db.internal:5432/app"}],
        "api_key": "top-level-secret",
        "usage": {"total_tokens": 20, "prompt_tokens": 12},
    }
    out = redact_record(rec, "METADATA")

    assert out["input"] is None
    assert out["kind"] == "span.close"
    assert out["trace_id"] == rec["trace_id"]
    assert out["api_key"] == "***"
    assert out["metadata"]["api_key"] == "***"
    assert out["metadata"]["nested"]["password"] == "***"
    assert out["metadata"]["nested"]["safe"] == "hello"
    assert out["error"]["email"] == "***"
    assert out["meta"]["authorization"] == "***"
    assert out["meta"]["id_card"] == "***"
    assert out["usage"] == {"total_tokens": 20, "prompt_tokens": 12}

    dumped = json.dumps(out, ensure_ascii=False)
    for leaked in (
        "sk-meta-12345678",
        "p@ssw0rd",
        "13800138000",
        "alice@example.com",
        "token-value",
        "110101199001011234",
        "s3cr3t",
        "top-level-secret",
        "abc.def.ghi",
    ):
        assert leaked not in dumped, leaked
    # 原始记录不被就地修改。
    assert rec["metadata"]["api_key"] == "sk-meta-12345678"
