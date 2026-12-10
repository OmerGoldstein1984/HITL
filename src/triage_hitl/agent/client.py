"""NVIDIA NIM client: the `openai` SDK pointed at NIM's OpenAI-compatible endpoint."""

from __future__ import annotations

from openai import AsyncOpenAI

from triage_hitl.models import Settings

__all__ = ["NIM_MAX_RETRIES", "NIM_TIMEOUT_S", "NimConfigError", "make_nim_client"]

NIM_TIMEOUT_S = 30.0
NIM_MAX_RETRIES = 2  # SDK-level retries for transport errors, 408/409/429 and 5xx


class NimConfigError(RuntimeError):
    """NIM cannot be called as configured (for example, no API key)."""


def make_nim_client(settings: Settings) -> AsyncOpenAI:
    """Build an async client for NIM. Raises `NimConfigError` if `NVIDIA_API_KEY` is unset."""
    key = settings.nvidia_api_key.get_secret_value().strip() if settings.nvidia_api_key else ""
    if not key:
        raise NimConfigError(
            "NVIDIA_API_KEY is not set; it is needed to call NVIDIA NIM "
            f"({settings.nim_base_url}). Set it in the environment or in .env."
        )
    return AsyncOpenAI(
        api_key=key,
        base_url=settings.nim_base_url,
        timeout=NIM_TIMEOUT_S,
        max_retries=NIM_MAX_RETRIES,
    )
