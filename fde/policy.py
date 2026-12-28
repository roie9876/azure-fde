"""Research limits, skill loading and checks shared by the agent runtimes."""

import hashlib
import json
import os
import re
from decimal import Decimal
from pathlib import Path
from typing import NamedTuple

import yaml

from .runtime import SourceError
from .skills import bundled


SKILL_FILE = Path(__file__).with_name("research_skills.json")
SKILL_PACK = SKILL_FILE.parents[1] / ".fde" / "reviewed-skills"


def skill_catalog():
    catalog = bundled(official=False)
    if os.getenv("FDE_MANAGED_IDENTITY") == "1" or not os.getenv("FDE_AZURE_SKILL_PINS"):
        return catalog
    try:
        pins = json.loads(os.environ["FDE_AZURE_SKILL_PINS"])
        if not isinstance(pins, dict) or len(pins) > 24:
            raise ValueError
        for name, pin in pins.items():
            if not re.fullmatch(r"azure-[a-z0-9][a-z0-9-]{1,55}", name) or name in catalog:
                raise ValueError
            source = SKILL_PACK / name / "SKILL.md"
            if source.resolve() != source or not source.is_file() or source.stat().st_size > 65536:
                raise ValueError
            body = source.read_bytes()
            if hashlib.sha256(body).hexdigest() != pin:
                raise ValueError
            header, metadata, content = body.decode("utf-8").replace("\r\n", "\n").split("---\n", 2)
            if header or len(metadata) > 4096 or not 1 <= len(content.strip()) <= 30000:
                raise ValueError
            spec = yaml.safe_load(metadata)
            if not isinstance(spec, dict) or spec.get("name") != name or not isinstance(spec.get("description"), str):
                raise ValueError
            if not 1 <= len(spec["description"].strip()) <= 1024:
                raise ValueError
            catalog[name] = dict(version=pin[:12], description=spec["description"], instructions=content.strip())
    except (OSError, ValueError, TypeError, yaml.YAMLError):
        raise SourceError("Reviewed Azure skill pack unavailable or changed. Check the operator-approved hashes.") from None
    return catalog


class Limits(NamedTuple):
    seconds: int
    calls: int
    tokens: int
    tools: int
    pages: int
    effort: str


PROFILES = {
    "quick": Limits(30, 5, 50000, 4, 8, "low"),
    "research": Limits(300, 16, 180000, 10, 16, "low"),
    "deep": Limits(1200, 40, 420000, 20, 24, "medium"),
    "engineering": Limits(3600, 60, 650000, 30, 32, "high"),
}


def reviewer_name(model):
    name = os.getenv("FDE_REVIEW_DEPLOYMENT") or model
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", name):
        raise SourceError("Check the research reviewer deployment name.")
    return name


def audit_digest(packet):
    return hashlib.sha256(json.dumps(packet, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def usd_amounts(text):
    amounts = re.findall(r"(?:\$|\bUSD)\s*(\d[\d,]*(?:\.\d+)?)", text, re.I)
    amounts.extend(re.findall(r"\b(\d[\d,]*(?:\.\d+)?)\s*(?:USD\b|dollars?\b|\$)", text, re.I))
    return {Decimal(value.replace(",", "")) for value in amounts}