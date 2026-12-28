"""Shared, storage-independent runtime paths and public input checks."""

import re
from datetime import datetime, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
FOUNDRY_SCOPE = "https://ai.azure.com/.default"
SCOPE_MESSAGE = ('I can only help with questions about Azure or Microsoft. '
                 'Which Azure service or Microsoft product is your question about?')
SMALL_MODEL = 'gpt-5.4-mini'
REPORT_MODELS = ('gpt-6.3-astra', 'gpt-6.1-sol', 'gpt-5.4')
ANSWER_MODELS = (*REPORT_MODELS, SMALL_MODEL)
RESEARCH_PHASES = {
    'scope': 'Checking topic', 'quick': 'Preparing a short answer', 'standard': 'Checking the decision',
    'design': 'Planning the architecture', 'lead': 'Considering the question', 'plan_design': 'Planning decisions',
    'load_skill': 'Reading design guidance', 'intake': 'Reconciling requirements',
    'evidence': 'Checking service constraints', 'decisions': 'Working through dependencies',
    'audit': 'Reviewing the design', 'synthesis': 'Preparing the design report',
    'diagram': 'Checking the architecture diagram', 'start_design': 'Expanding the design review',
    'tools': 'Consulting sources', 'validation': 'Checking the answer', 'search_docs': 'Finding Microsoft Learn guides',
    'read_doc': 'Reading Microsoft Learn', 'writing': 'Writing the response', 'throttled': 'Waiting for model capacity',
    'list_skills': 'Selecting guidance', 'consult_learn': 'Consulting Microsoft Learn',
    'read_official': 'Reading sources', 'search_official': 'Finding sources', 'find_meters': 'Finding price meters',
    'retail_price': 'Checking prices', 'review_design': 'Validating the answer', 'reviewer': 'Reviewing the evidence',
}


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