"""Skill text shared by the website and the research agent. Skills guide research and are never evidence."""

import json
import re
from functools import cache
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, TypeAdapter, model_validator

from .runtime import SourceError, public_question


VENDORS = {'general': 'All clouds', 'azure': 'Microsoft Azure', 'aws': 'AWS', 'google': 'Google Cloud',
           'oracle': 'Oracle Cloud', 'github': 'GitHub Copilot', 'anthropic': 'Claude'}
FILES = [Path(__file__).with_name(name) for name in ('research_skills.json', 'vendor_guides.json', 'vendor_skills.json')]
NAME = re.compile(r'[a-z][a-z0-9-]{2,63}')
MAX_INSTRUCTIONS = 20_000
MAX_SKILLS = 160
MAX_TOTAL = 1_000_000
RUNS_COMMANDS = re.compile(r'\b(?:mcp|cli|sdks?|scripts?)\b|prerequisite|when to (?:use|activate)|quick reference|'
                           r'related skills|reporting issues|bundled files|output format|'
                           r'reference links|learn more|further reading|^references?$', re.I)
TOOLING = re.compile(r'\bmcp_|\bmcp (?:server|tools?)\b|mandatory compliance|[\w/-]+\.md\b|\*\*[\w-]+\*\* skill|`[\w-]+` (?:sub-)?skill', re.I)
FENCE = re.compile(r'^[ \t]*(`{3,}|~{3,}).*?(?:^[ \t]*\1[`~]*[ \t]*$|\Z)', re.M | re.S)


class SkillText(BaseModel, extra='forbid', strict=True, str_strip_whitespace=True):
    description: str = Field(min_length=1, max_length=1024)
    instructions: str = Field(min_length=1, max_length=MAX_INSTRUCTIONS)
    vendor: Literal[tuple(VENDORS)] = 'general'

    @model_validator(mode='after')
    def check_public(self):
        for text in (self.description, self.instructions):
            public_question(text)
            if any(ord(char) < 32 and char not in '\n\r\t' for char in text):
                raise ValueError('Invalid control characters.')
        return self


@cache
def _read(file):
    return file.read_text(encoding='utf-8')


def bundled(*, official=True):
    """Our own guides, and the ones adapted from the vendors' skill repositories."""
    return {name: item for file in FILES[:None if official else 1] for name, item in json.loads(_read(file)).items()}


def overlay(value):
    """Changes to the bundled skills: text replaces or adds a skill, None turns it off."""
    changes = TypeAdapter(dict[str, SkillText | None]).validate_python(value, strict=True)
    if (len(changes) > MAX_SKILLS or any(not NAME.fullmatch(name) for name in changes)
            or sum(len(item.instructions) + len(item.description) for item in changes.values() if item) > MAX_TOTAL):
        raise ValueError('Too many skills or an invalid skill name.')
    return changes


def allowed(line):
    try:
        public_question(line)
    except SourceError:
        return False
    return True


def tidy(lines):
    """Drop headings and rules that no longer introduce any text."""
    kept, below = [], 7
    for line in reversed(lines):
        heading = re.match(r'(#{1,6})\s+\S', line)
        if heading:
            depth = len(heading[1])
            if below >= 7 or depth >= below > 0:
                continue
            below = depth
        elif re.fullmatch(r'\s*(?:-{3,}|>)?\s*', line):
            if line.strip():
                continue
        else:
            below = 0
        kept.append(line)
    return re.sub(r'\n{3,}', '\n\n', '\n'.join(reversed(kept))).strip()


def adapt(markdown, *, drop=RUNS_COMMANDS):
    """Turn a SKILL.md written for a coding agent into guidance for an agent that only reads documentation."""
    text = markdown.replace('\r\n', '\n').lstrip('\ufeff')
    meta = {}
    if text.startswith('---\n') and '\n---' in text[4:]:
        header, _, text = text[4:].partition('\n---')
        try:
            meta = yaml.safe_load(header)
        except yaml.YAMLError:
            raise ValueError('The skill header is not valid YAML.') from None
        if not isinstance(meta, dict):
            raise ValueError('The skill header is not valid YAML.')
    text = re.sub(r'<!--.*?-->', '', text, flags=re.S)
    text, commands = FENCE.subn('', text)
    text = re.sub(r'!\[[^\]\n]*\]\([^)\n]*\)', '', text)
    text = re.sub(r'\[([^\]\n]+)\]\([^)\n]*\)', r'\1', text)
    text = re.sub(r'<?https?://[^\s<>)|]+>?', '', text)
    kept, sections, lines, skipping = [], [], 0, 0
    for line in text.split('\n'):
        heading = re.match(r'(#{1,6})\s+(.+)', line)
        if heading:
            depth = len(heading[1])
            if skipping and depth <= skipping:
                skipping = 0
            if not skipping and depth > 1 and drop and drop.search(heading[2]):
                skipping = depth
                sections.append(heading[2].strip(' #*'))
        if skipping:
            continue
        if not allowed(line) or drop and TOOLING.search(line):
            lines += 1
            continue
        kept.append(line.rstrip())
    body = tidy(kept)
    shortened = len(body) > MAX_INSTRUCTIONS
    if shortened:
        cut = body[:MAX_INSTRUCTIONS]
        body = cut[:max(cut.rfind('\n#'), cut.rfind('\n\n'), MAX_INSTRUCTIONS // 2)].strip()
    description = meta.get('description')
    description = ' '.join(description.split()) if isinstance(description, str) else ''
    description = re.sub(r'https?://\S+', '', description)[:1024].strip()
    name = meta.get('name')
    return dict(name=name if isinstance(name, str) else '', description=description, instructions=body,
                removed=dict(commands=commands, sections=sections, lines=lines, shortened=shortened))
