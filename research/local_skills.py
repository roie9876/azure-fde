"""Text-only FDE customizations, separate from operator-pinned guides."""

import hashlib
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from pydantic import BaseModel, Field, TypeAdapter, model_validator

from fde import policy
from fde.runtime import SourceError, public_question


OVERRIDES = Path(__file__).resolve().parents[1] / '.fde' / 'skill-edits.json'


class Content(BaseModel, extra='forbid', strict=True, str_strip_whitespace=True):
    description: str = Field(min_length=1, max_length=1024)
    instructions: str = Field(min_length=1, max_length=8000)

    @model_validator(mode='after')
    def check_public(self):
        for text in (self.description, self.instructions):
            public_question(text)
            if any(ord(char) < 32 and char not in '\n\r\t' for char in text):
                raise ValueError('Invalid control characters.')
        return self


class Change(BaseModel, extra='forbid', strict=True):
    revision: str = Field(pattern=r'^[a-f0-9]{64}$')
    content: Content | None


def overrides():
    if os.getenv('WEBSITE_HOSTNAME') or os.getenv('FDE_MANAGED_IDENTITY') == '1':
        return {}
    try:
        if OVERRIDES.resolve() != OVERRIDES:
            raise ValueError
        return TypeAdapter(dict[str, Content]).validate_json(OVERRIDES.read_bytes())
    except FileNotFoundError:
        return {}
    except (ValueError, OSError, SourceError):
        raise SourceError('Saved skill edits are unreadable or invalid.') from None


def catalog(edits=None):
    if os.getenv('FDE_SKILLS', '1') != '1':
        return {}
    if edits is None:
        edits = overrides()
    result = {}
    for name, guide in policy.skill_catalog().items():
        editable = isinstance(guide['version'], int)
        custom = editable and name in edits
        content = edits[name].model_dump() if custom else {}
        revision = hashlib.sha256(json.dumps([name, guide, content], sort_keys=True).encode()).hexdigest()
        result[name] = dict(guide, **content, editable=editable, custom=custom, revision=revision)
    return result


def save(name, change):
    if os.getenv('WEBSITE_HOSTNAME') or os.getenv('FDE_MANAGED_IDENTITY') == '1':
        raise SourceError('Shared skill changes are disabled.')
    edits = overrides()
    if change.content is None:
        edits.pop(name, None)
    else:
        edits[name] = change.content
    payload = {key: value.model_dump() for key, value in edits.items()}
    OVERRIDES.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=OVERRIDES.parent, delete=False) as stream:
        temp = Path(stream.name)
    try:
        temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        temp.replace(OVERRIDES)
    finally:
        temp.unlink(missing_ok=True)