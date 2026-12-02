"""Analyze YouTube videos for clickbait using an LLM."""

import os
import json
import re
import threading
import time
from typing import Optional
from openai import APIConnectionError, InternalServerError, OpenAI
from pydantic import BaseModel


# Discovery doubles as the liveness probe, so it gets a short timeout rather
# than LLM_TIMEOUT. An endpoint that fails is skipped for ENDPOINT_RETRY_SECONDS
# so concurrent analyses don't each wait on it; after that it is tried again,
# which is how the primary comes back without a restart.
MODEL_PROBE_TIMEOUT = 5.0
ENDPOINT_RETRY_SECONDS = 60.0
_down_until: dict[str, float] = {}
_down_until_lock = threading.Lock()


def discover_model(client: OpenAI, base_url: str, models: dict[str, str]) -> str:
    """Return the model name served by the endpoint.

    Queries GET {base_url}/models and uses the first entry. `models` is a
    per-request dict (base_url -> model name): the caller creates one per
    request and passes it to every analysis in that request, so /models is hit
    once per request and a model swapped on the server is picked up on the
    next request. Raises RuntimeError if the endpoint is unavailable.
    """
    if base_url in models:
        return models[base_url]

    with _down_until_lock:
        if time.monotonic() < _down_until.get(base_url, 0):
            raise RuntimeError(f"Endpoint {base_url} failed recently, skipping")

    try:
        listed = client.with_options(timeout=MODEL_PROBE_TIMEOUT).models.list()
    except Exception as e:
        mark_endpoint_down(base_url, models)
        raise RuntimeError(f"Could not list models at {base_url}: {e}")

    available = [m.id for m in listed.data]
    if not available:
        mark_endpoint_down(base_url, models)
        raise RuntimeError(f"Endpoint {base_url} lists no models")

    if len(available) > 1:
        print(f"INFO: {base_url} serves {len(available)} models {available}, using {available[0]!r}")

    models[base_url] = available[0]
    return available[0]


def mark_endpoint_down(base_url: str, models: dict[str, str]) -> None:
    """Skip an endpoint for a while and forget its model for this request."""
    models.pop(base_url, None)
    with _down_until_lock:
        _down_until[base_url] = time.monotonic() + ENDPOINT_RETRY_SECONDS


def llm_endpoints() -> list[tuple[str, str]]:
    """Return (base_url, auth_token) pairs in the order they should be tried.

    The fallback has its own token so the primary's is not sent to another host.
    The fallback is disabled unless ANTHROPIC_FALLBACK_BASE_URL is set.
    """
    endpoints = [
        (
            os.getenv("ANTHROPIC_BASE_URL", "http://localhost:8000/v1"),
            os.getenv("ANTHROPIC_AUTH_TOKEN", "token"),
        ),
        (
            os.getenv("ANTHROPIC_FALLBACK_BASE_URL", ""),
            os.getenv("ANTHROPIC_FALLBACK_AUTH_TOKEN", "token"),
        ),
    ]
    return [endpoint for endpoint in endpoints if endpoint[0]]


def create_completion(llm_timeout: float, models: dict[str, str], **params) -> tuple[str, str]:
    """Run a chat completion on the first endpoint that responds.

    Only outages move on to the next endpoint; a 4xx is a problem with the
    request and is raised as is. `models` is the per-request model lookup
    (see discover_model). Returns (response_text, model).
    """
    errors = []
    for base_url, auth_token in llm_endpoints():
        # Use OpenAI client for llama.cpp server compatibility
        client = OpenAI(base_url=base_url, api_key=auth_token, timeout=llm_timeout, max_retries=0)
        try:
            model = discover_model(client, base_url, models)
            response = client.chat.completions.create(model=model, **params)
        except (RuntimeError, APIConnectionError, InternalServerError) as e:
            if not isinstance(e, RuntimeError):
                mark_endpoint_down(base_url, models)
            print(f"WARNING: LLM endpoint {base_url} unavailable: {e}")
            errors.append(str(e))
            continue
        return response.choices[0].message.content, model

    raise RuntimeError(f"No LLM endpoint available: {'; '.join(errors)}")


class ClickbaitAnalysis(BaseModel):
    """Result of clickbait analysis."""

    is_clickbait: bool
    clickbait_score: int  # 0 to 100
    reasoning: str


def analyze_for_clickbait(
    title: str,
    description: str,
    transcript: Optional[str],
    models: Optional[dict[str, str]] = None,
) -> ClickbaitAnalysis:
    """
    Analyze a YouTube video for clickbait.

    Compares what the title/thumbnail promises vs what the actual content delivers.
    Pass the same `models` dict to every call made for one request so the
    endpoint's /models is queried once per request; omitted, it is queried
    on this call.
    """
    if models is None:
        models = {}

    # Optional LLM parameters from environment
    temperature = float(os.getenv("LLM_TEMPERATURE", 0.1))
    max_tokens = os.getenv("LLM_MAX_TOKENS")  # Optional - only pass if set
    max_tokens = int(max_tokens) if max_tokens else None

    llm_timeout = float(os.getenv("LLM_TIMEOUT", 300))

    max_words = int(os.getenv("TRANSCRIPT_MAX_WORDS", 2000))
    if transcript:
        words = transcript.split()
        if len(words) > max_words:
            transcript = " ".join(words[:max_words]) + " [transcript truncated]"
        content_section = transcript
    else:
        content_section = "No transcript available"

    today = __import__('datetime').date.today().isoformat()
    system_prompt = f"""Today is {today}. You are a YouTube clickbait detector. Your job is to analyze whether a video's title makes claims that the video content does not substantiate.

Key indicators of clickbait:
- Title makes a definitive claim (e.g., "Leak confirmed", "Breaking news") but the video only contains speculation or rumors
- Title promises revelation but content is vague or inconclusive
- Presenter presents guesses, rumors, or speculation as if they were facts
- Title uses sensational language not supported by the actual content

Be strict: if the title says "confirmed" but the video only speculates, that's clickbait."""

    user_prompt = f"""Analyze this YouTube video for clickbait.

TITLE: {title}

DESCRIPTION: {description}

TRANSCRIPT: {content_section}

Respond with valid JSON only, with these fields:
- is_clickbait: boolean - is this clickbait?
- clickbait_score: integer between 0 and 100 representing the percentage likelihood this is clickbait
- reasoning: a single paragraph explaining why this is or isn't clickbait, citing specific examples from the title and content"""

    response_text, model = create_completion(
        llm_timeout,
        models,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        temperature=temperature,
        # Constrain decoding to the schema; asking for JSON in the prompt alone
        # still lets the model emit things like unquoted string values.
        response_format={
            "type": "json_schema",
            "json_schema": {
                "name": "clickbait_analysis",
                "schema": ClickbaitAnalysis.model_json_schema(),
            },
        },
        **( {"max_tokens": max_tokens} if max_tokens else {} )
    )

    if not response_text or not response_text.strip():
        raise RuntimeError(f"LLM returned empty response (model: {model})")

    # Try to extract JSON from the response
    json_match = re.search(r"\{.*\}", response_text, re.DOTALL)
    if json_match:
        json_str = json_match.group(0)
        try:
            data = json.loads(json_str)
        except json.JSONDecodeError as e:
            raise RuntimeError(f"Failed to parse LLM response as JSON: {e}\nRaw response: {response_text[:500]}")
    else:
        raise RuntimeError(f"No JSON found in LLM response: {response_text[:500]}")

    return ClickbaitAnalysis(
        is_clickbait=data.get("is_clickbait", False),
        clickbait_score=data.get("clickbait_score", 0),
        reasoning=data.get("reasoning", ""),
    )
