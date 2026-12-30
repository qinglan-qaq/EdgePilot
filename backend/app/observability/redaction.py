import re

# 注意排除 *_tokens 计数：token 既可能是凭据名，也可能是用量字段，
# 只有真正像凭据的键才脱敏
TOKEN_COUNT_KEY_RE = re.compile(
    r"^(total|prompt|completion|cached|input|output)?_?tokens?(_count)?$", re.I)
SENSITIVE_KEY_RE = re.compile(
    r"(api[_-]?key|authorization|token|password|secret|cookie|credential"
    r"|phone|id_card|email)", re.I)
BEARER_RE = re.compile(r"Bearer\s+[A-Za-z0-9._\-]+")
# 兼容 sk-... 与 sk-ant-...（Anthropic）等带连字符的密钥形态。
SK_RE = re.compile(r"\bsk-(?:ant-)?[A-Za-z0-9][A-Za-z0-9_\-]{7,}")
# JWT：三段 base64url（header 通常以 eyJ 开头）。
JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\b")
# URL 内嵌 user:pass 凭据；保留 scheme 与 host 便于排障。
URL_CRED_RE = re.compile(
    r"(\b[a-zA-Z][a-zA-Z0-9+.\-]*://)([^/\s:@]+):([^/\s@]+)@"
)
EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
PHONE_RE = re.compile(r"\b1[3-9]\d{9}\b")
ID_CARD_RE = re.compile(r"\b\d{17}[\dXx]\b")

# 这些字段只在 REDACTED/FULL 里出现内容，METADATA 一律置 null
BODY_FIELDS = ("input", "output", "request_messages", "rendered_messages",
               "input_arguments", "output_result", "raw_response",
               "structured_response", "final_context", "retrieved_documents",
               "reranked_documents", "variables", "events", "llm_calls",
               "tool_calls", "retrievals")


def is_sensitive_key(key: str) -> bool:
    return bool(SENSITIVE_KEY_RE.search(key)) and not TOKEN_COUNT_KEY_RE.match(key)


def redact(value, mode: str):
    if mode in ("OFF", "METADATA"):
        return None
    if mode == "FULL":
        return value
    if isinstance(value, dict):
        return {k: ("***" if is_sensitive_key(k) else redact(v, mode))
                for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v, mode) for v in value]
    if isinstance(value, str):
        return _scrub(value)
    return value


def _scrub(text: str) -> str:
    text = BEARER_RE.sub("Bearer ***", text)
    text = URL_CRED_RE.sub(r"\1***:***@", text)
    text = JWT_RE.sub("***", text)
    text = SK_RE.sub("sk-***", text)
    text = EMAIL_RE.sub("***", text)
    text = PHONE_RE.sub("***", text)
    text = ID_CARD_RE.sub("***", text)
    return text


def redact_record(record: dict, mode: str) -> dict:
    """按采集模式裁剪一条观测记录的内容字段。

    关键节点：
        1. FULL 原样返回，只有生产显式开启且具备权限时才应使用；
        2. METADATA 把 BODY_FIELDS 全部置 None，保留字段仍按键名/文本脱敏；
        3. REDACTED 递归脱敏敏感键与文本中的凭据/手机号/身份证号；
        4. kind/ids/tenant_id/时间戳/计数永远原样保留，保证链路可关联。

    Args:
        record: 待写入的观测记录。
        mode: 已解析的采集模式。

    Returns:
        脱敏后的新记录；FULL 模式返回原对象。
    """
    if mode == "FULL":
        return record
    if mode == "METADATA":
        result: dict = {}
        for key, value in record.items():
            if key in BODY_FIELDS:
                result[key] = None
            elif is_sensitive_key(key):
                result[key] = "***"
            else:
                result[key] = redact(value, "REDACTED")
        return result
    return redact(record, "REDACTED")
