"""Shared LLM plumbing: load `prompts/*.md` templates and pull JSON out of model replies."""

from __future__ import annotations

import re
from functools import cache
from importlib import resources
from string import Template
from typing import Final

__all__ = ["USER_MARKER", "extract_json", "load_prompt_file", "parse_prompt", "strip_fences"]

USER_MARKER: Final = "<!-- user -->"

_FENCE: Final = re.compile(r"^\s*```[a-zA-Z0-9_-]*\s*\n?(.*?)\n?\s*```\s*$", re.DOTALL)


def parse_prompt(text: str, name: str = "prompt") -> tuple[Template, Template]:
    """Split prompt file text at the user marker into (system, user) templates."""
    system, sep, user = text.partition(USER_MARKER)
    if not sep:
        raise ValueError(f"{name} has no {USER_MARKER} separator")
    return Template(system.strip()), Template(user.strip())


@cache
def load_prompt_file(name: str) -> tuple[Template, Template]:
    """Load `agent/prompts/<name>` as (system, user) templates."""
    try:
        text = resources.files("triage_hitl.agent").joinpath("prompts", name).read_text("utf-8")
    except FileNotFoundError as exc:
        raise ValueError(f"unknown prompt file {name!r}") from exc
    return parse_prompt(text, name)


def strip_fences(text: str | None) -> str:
    """Remove a ```json ... ``` markdown fence if the model wrapped its reply in one."""
    raw = (text or "").strip()
    fenced = _FENCE.match(raw)
    return fenced.group(1).strip() if fenced else raw


def extract_json(text: str | None) -> str:
    """Best-effort JSON object text: drop fences and any prose around the outer braces."""
    raw = strip_fences(text)
    if not raw.startswith("{"):
        start, end = raw.find("{"), raw.rfind("}")
        if start != -1 and end > start:
            raw = raw[start : end + 1]
    return raw
