"""
AI API wrapper — asks a vision model to describe one image.

Claude models use the Anthropic SDK; Hetzner models use the OpenAI SDK against
Hetzner's OpenAI-compatible endpoint. Both SDKs retry temporary errors themselves.
"""

import base64
import time
from functools import cache
from pathlib import Path

import anthropic
import openai

from config import settings

# Set explicitly so a stray ANTHROPIC_BASE_URL in the environment is ignored
ANTHROPIC_URL = "https://api.anthropic.com"
HETZNER_URL = "https://inference.hetzner.com/v1"

_MAX_TOKENS = 8000  # includes thinking; the captions themselves are ~40 tokens
_MAX_RETRIES = 5
_TIMEOUT = 310.0  # Hetzner cancels after 300 s, so it is never us who give up on a paid answer


class DescribeError(Exception):
    """This photo failed; other photos may still work."""


class ModelUnavailable(DescribeError):
    """Every request to this model will fail (bad key, no access, unknown ID, spending cap reached)."""


def has_key(provider: str) -> bool:
    return bool(settings.get(f"{provider}_api_key"))


@cache
def _anthropic() -> anthropic.Anthropic:
    return anthropic.Anthropic(
        api_key=settings.anthropic_api_key,
        base_url=settings.get("anthropic_base_url", ANTHROPIC_URL),
        max_retries=_MAX_RETRIES,
        timeout=_TIMEOUT,
    )


@cache
def _hetzner() -> openai.OpenAI:
    return openai.OpenAI(
        api_key=settings.hetzner_api_key,
        base_url=settings.get("hetzner_base_url", HETZNER_URL),
        max_retries=_MAX_RETRIES,
        timeout=_TIMEOUT,
    )


@cache
def hetzner_models() -> dict[str, dict]:
    """The models Hetzner offers, by ID. "root" is the model file behind the name. Free of charge."""
    try:
        return {m.id: {"root": getattr(m, "root", None), "created": m.created} for m in _hetzner().models.list()}
    except openai.APIError as exc:
        raise ModelUnavailable(str(exc)) from exc


def list_hetzner_models() -> list[str]:
    return sorted(hetzner_models())


def _describe_anthropic(model: str, image_b64: str, system: str, user: str) -> tuple[str, int, int]:
    resp = _anthropic().messages.create(
        model=model,
        max_tokens=_MAX_TOKENS,
        output_config={"effort": "low"},
        system=system,
        messages=[{
            "role": "user",
            "content": [
                {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": image_b64}},
                {"type": "text", "text": user},
            ],
        }],
    )
    # No fallback model on refusal: the text must come from the model it is stored under
    if resp.stop_reason != "end_turn":
        raise DescribeError(f"stopped with '{resp.stop_reason}'")
    text = "".join(b.text for b in resp.content if b.type == "text")
    return text, resp.usage.input_tokens, resp.usage.output_tokens


def _describe_hetzner(model: str, image_b64: str, system: str, user: str) -> tuple[str, int, int]:
    resp = _hetzner().chat.completions.create(
        model=model,
        max_tokens=_MAX_TOKENS,
        messages=[
            {"role": "system", "content": system},
            {"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{image_b64}"}},
                {"type": "text", "text": user},
            ]},
        ],
    )
    choice = resp.choices[0]
    if choice.finish_reason != "stop":
        raise DescribeError(f"stopped with '{choice.finish_reason}'")
    usage = resp.usage
    return choice.message.content or "", usage.prompt_tokens if usage else 0, usage.completion_tokens if usage else 0


_PROVIDERS = {"anthropic": _describe_anthropic, "hetzner": _describe_hetzner}


def describe(provider: str, model: str, image: Path, system: str, user: str) -> dict:
    """Return {"text", "input_tokens", "output_tokens", "seconds"}. Raises DescribeError."""
    image_b64 = base64.standard_b64encode(image.read_bytes()).decode("ascii")
    start = time.monotonic()
    try:
        text, tokens_in, tokens_out = _PROVIDERS[provider](model, image_b64, system, user)
    except (
        anthropic.AuthenticationError, anthropic.PermissionDeniedError, anthropic.NotFoundError,
        openai.AuthenticationError, openai.PermissionDeniedError, openai.NotFoundError,
    ) as exc:
        raise ModelUnavailable(str(exc)) from exc
    except (anthropic.RateLimitError, openai.RateLimitError) as exc:
        # Still refused after the SDK's retries. Hetzner uses 429 for the monthly cap too
        raise ModelUnavailable(
            f"{provider.capitalize()} refuses more requests: rate limit or monthly spending cap reached. "
            f"Check the cap in the {provider.capitalize()} Console, then run the same command again"
        ) from exc
    except (anthropic.APIError, openai.APIError) as exc:
        raise DescribeError(str(exc)) from exc

    text = " ".join(text.split())
    if not text:
        raise DescribeError("empty response")
    return {
        "text": text,
        "input_tokens": tokens_in,
        "output_tokens": tokens_out,
        "seconds": round(time.monotonic() - start, 1),
    }
