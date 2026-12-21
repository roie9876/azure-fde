"""Shared, storage-independent runtime paths and public input checks."""

import re
from datetime import datetime, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class SourceError(Exception):
    pass


def public_question(question):
    question = re.sub(r'(?i)(?<![^\s(\[{"*`])(?:Database|OracleDB)@Azure'
                      r'(?=$|[\s)\]}"*`,;:!?]|\.(?!\S))',
                      lambda match: match.group().replace("@", " "), question)
    if re.search(r"(?i)(?:\S+@\S+|https?://|\b(?:password|api[_-]?key|token|secret)\s*[:=]|\bbearer\s+\S+|"
                 r"-----BEGIN |\b[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b)", question):
        raise SourceError("Remove identifiers, URLs and credentials. Only public or synthetic questions are allowed.")