"""Text-only FDE customizations, separate from operator-pinned guides."""

import hashlib
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from pydantic import BaseModel, Field, TypeAdapter

from fde import policy
from fde.runtime import SourceError
from fde.skills import SkillText as Content, bundled


OVERRIDES = Path(__file__).resolve().parents[1] / '.fde' / 'skill-edits.json'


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
    guides = {**bundled(), **policy.skill_catalog()}
    result = {}
    for name, guide in guides.items():
        editable = isinstance(guide['version'], int)
        custom = editable and name in edits
        if custom and edits[name] is None:
            continue
        content = edits[name].model_dump(include=edits[name].model_fields_set) if custom else {}
        revision = hashlib.sha256(json.dumps([name, guide, content], sort_keys=True).encode()).hexdigest()
        result[name] = dict(guide, **content, editable=editable, custom=custom, revision=revision)
    for name in edits.keys() - guides.keys():
        if edits[name]:
            result[name] = dict(edits[name].model_dump(), version=1, editable=True, custom=True)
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