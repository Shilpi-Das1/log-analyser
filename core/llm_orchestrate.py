"""watsonx Orchestrate backend: sends each prompt to an Orchestrate agent and returns the same shape
as the HTTP client. The agent (orchestrate/agents/log_analysis_engine.yaml) has no tools, so the
classification, "needs more info" questions and patches are produced by the agent, not by a CLI.

Auth: the IBM Cloud API key is exchanged for an IAM bearer token, cached until shortly before it
expires and refreshed on a 401.
Each call uses a fresh thread (no thread_id), so analyses never share memory.
The endpoint ignores `system` messages (verified live: the category list and JSON schema never
reached the agent), so every call is flattened into one user message by `collapse()`.
"""
import threading
import time

import httpx

from core import config
from core.errors import LLMError

_IAM_URL = "https://iam.cloud.ibm.com/identity/token"
_lock = threading.Lock()
_token = {"value": "", "expires": 0.0}


def collapse(messages: list[dict]) -> list[dict]:
    """One user message: system text, prior turns as context, last turn as the question."""
    system = [m["content"] for m in messages if m["role"] == "system"]
    turns = [m for m in messages if m["role"] != "system"]
    parts = list(system[-1:])
    if len(turns) == 1:
        parts.append(turns[0]["content"])
    elif turns:
        prior = "\n\n".join(f"[{'USER' if m['role'] == 'user' else 'ASSISTANT'}]\n{m['content']}"
                            for m in turns[:-1])
        parts += [f"=== CONTEXT ===\n{prior}", f"=== QUESTION ===\n{turns[-1]['content']}"]
    return [{"role": "user", "content": "\n\n".join(parts)}]


def configured() -> bool:
    return bool(config.ORCHESTRATE_API_KEY and config.ORCHESTRATE_URL and config.ORCHESTRATE_AGENT_ID)


def _fetch_token() -> str:
    try:
        resp = httpx.post(_IAM_URL, headers={"Accept": "application/json"}, timeout=30,
                          data={"grant_type": "urn:ibm:params:oauth:grant-type:apikey",
                                "apikey": config.ORCHESTRATE_API_KEY})
        resp.raise_for_status()
        data = resp.json()
        _token["value"] = data["access_token"]
        _token["expires"] = time.time() + int(data.get("expires_in", 3600)) - 120
    except httpx.HTTPStatusError as exc:
        raise LLMError(f"IBM Cloud IAM rejected the API key ({exc.response.status_code}).") from exc
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        raise LLMError(f"Could not get an IBM Cloud IAM token: {exc}") from exc
    return _token["value"]


def _bearer(force: bool = False) -> str:
    with _lock:
        if force or not _token["value"] or time.time() >= _token["expires"]:
            return _fetch_token()
        return _token["value"]


def _endpoint() -> str:
    base = config.ORCHESTRATE_URL.rstrip("/")
    if not base.endswith("/v1"):
        base += "/v1"
    return f"{base}/orchestrate/{config.ORCHESTRATE_AGENT_ID}/chat/completions"


def _post(payload: dict) -> httpx.Response:
    for attempt in range(2):
        resp = httpx.post(_endpoint(), json=payload, timeout=config.LLM_TIMEOUT_S,
                          headers={"Authorization": f"Bearer {_bearer(force=attempt == 1)}",
                                   "Content-Type": "application/json"})
        if resp.status_code != 401:
            break
    resp.raise_for_status()
    return resp


def chat(messages: list[dict], max_tokens: int | None = None, temperature: float = 0.2) -> dict:
    """Same contract as the HTTP client. `max_tokens` and `temperature` are set on the agent, not per call."""
    if not configured():
        raise LLMError("ORCHESTRATE_API_KEY, ORCHESTRATE_URL and ORCHESTRATE_AGENT_ID must be set "
                       "(see .env.example).")
    started = time.perf_counter()
    try:
        resp = _post({"stream": False, "messages": collapse(messages)})
    except httpx.TimeoutException as exc:
        raise LLMError("Orchestrate agent request timed out.") from exc
    except httpx.HTTPStatusError as exc:
        raise LLMError(f"Orchestrate API error {exc.response.status_code}: {exc.response.text[:400]}") from exc
    except httpx.HTTPError as exc:
        raise LLMError(f"Orchestrate request failed: {exc}") from exc

    try:
        data = resp.json()
        content = data["choices"][0]["message"]["content"].strip()
    except (ValueError, KeyError, IndexError, AttributeError) as exc:
        raise LLMError(f"Unexpected Orchestrate response: {resp.text[:300]}") from exc
    if not content:
        raise LLMError("The Orchestrate agent returned an empty reply.")

    usage = data.get("usage", {})
    return {
        "content": content,
        "prompt_tokens": usage.get("prompt_tokens", 0),
        "completion_tokens": usage.get("completion_tokens", 0),
        "elapsed_s": round(time.perf_counter() - started, 2),
    }
