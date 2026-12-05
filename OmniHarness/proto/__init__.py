"""Sync protocol JSON Schema loading and validation helpers."""

import json
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker

SCHEMA_PATH = Path(__file__).with_name("sync_protocol.json")
SCHEMA = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
FORMAT_CHECKER = FormatChecker()
VALIDATOR = Draft202012Validator(SCHEMA, format_checker=FORMAT_CHECKER)


def validate_message(message: object) -> None:
    """Raise ValidationError unless *message* conforms to the sync envelope schema."""
    VALIDATOR.validate(message)
