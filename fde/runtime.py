"""Shared, storage-independent runtime paths and public input checks."""

import re
from datetime import datetime, timezone
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
QUESTION_LIMIT = 20_000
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
    'tools': 'Consulting sources', 'validation': 'Checking the answer', 'search_docs': 'Finding official documentation',
    'read_doc': 'Reading official documentation', 'find_passages': 'Checking opened documentation',
    'prepare_answer': 'Recalling selected evidence', 'writing': 'Writing the response', 'throttled': 'Waiting for model capacity',
    'list_skills': 'Selecting guidance', 'consult_learn': 'Consulting Microsoft Learn',
    'read_official': 'Reading sources', 'search_official': 'Finding sources', 'find_meters': 'Finding price meters',
    'retail_price': 'Checking prices', 'vendor_prices': 'Checking prices', 'review_design': 'Validating the answer', 'reviewer': 'Reviewing the evidence',
}


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class SourceError(Exception):
    pass


class ResearchFailure(ValueError):
    codes = ('unverified_link', 'no_final_answer', 'output_limit', 'unexpected_tool', 'incomplete',
             'model_read_timeout', 'model_timeout', 'model_rate_limit', 'model_capacity', 'turn_timeout',
             'model_connection', 'model_access', 'model_response_error', 'provider_transient',
             'response_failed', 'response_incomplete', 'content_filter', 'output_rejected', 'run_failed')

    def __init__(self, code, *, tools, queries, guides):
        super().__init__('No verified public answer.')
        if not isinstance(code, str) or not (code in self.codes or re.fullmatch('model_http_[45][0-9]{2}', code)):
            code = 'other'
        self.code = code
        self.counts = dict(tools=tools, queries=queries, guides=guides)
        if any(type(count) is not int or not 0 <= count <= 100_000 for count in self.counts.values()):
            raise ValueError('Invalid research counts.')


CREDENTIAL = re.compile(
    r"-----BEGIN [A-Z ]{0,40}-----.*?(?:-----END [A-Z ]{0,40}-----|\Z)"
    r"|\bbearer\s+(?=[\w.~+/-]*\d)[\w.~+/-]{16,}=*"
    r"|\b(?P<name>password|pwd|api[_-]?key|account[_-]?key|shared[_-]?access[_-]?key|(?:access|client)[_-]?(?:token|secret)|token|secret|sig)"
    r"(?:=(?![=\s<{$\[])|\s*[:=]\s*[\"'`]?(?=[^\s\"'`|]*\d)(?=[^\s\"'`|]*[a-z])(?=[^\s\"'`|]{8}))[^\s\"'`|]+", re.I | re.S)


def redact_credentials(text):
    """Remove only values that look like real credentials. Ordinary wording about tokens and secrets stays."""
    return CREDENTIAL.sub(lambda match: f"{match['name']}=[redacted]" if match['name'] else '[redacted]', text)


def shareable(text):
    """Drop just the sentences that must not be sent on, instead of the whole text."""
    kept = []
    for line in text.split('\n'):
        try:
            public_question(line)
        except SourceError:
            parts = []
            for part in re.split(r'(?<=[.!?;|])\s+', line):
                try:
                    public_question(part)
                except SourceError:
                    continue
                parts.append(part)
            line = ' '.join(parts)
        kept.append(line)
    text = '\n'.join(kept)
    try:
        public_question(text)
    except SourceError:
        return ''
    return text


def public_question(question):
    question = re.sub(r'(?i)(?<![^\s(\[{"*`])(?:Database|OracleDB)@Azure'
                      r'(?=$|[\s)\]}"*`,;:!?]|\.(?!\S))',
                      lambda match: match.group().replace("@", " "), question)
    if CREDENTIAL.search(question) or re.search(
            r"(?im)(?:\S+@\S+|https?://|\b(?:password|api[_-]?key|token|secret)\s*(?:=|:[ \t]*\S+[ \t]*$)|"
            r"\bbearer\s+(?!(?:tokens?|auth\w*|access|assertions?|headers?|schemes?|credentials?|grants?|formats?|and|or|is|in|for|with|from|to)\b)\S+|"
            r"\bbearer\s+tokens?\s+(?=\S*\d)\S{16,}|"
            r"-----BEGIN |\b[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b)", question):
        raise SourceError("Remove identifiers, URLs and credentials. Only public or synthetic questions are allowed.")