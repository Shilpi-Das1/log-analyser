"""LLM entry point. Every analysis, classification and patch is produced by the watsonx Orchestrate
agent `log_analysis_engine`; there is no other backend (no Bob Shell, no direct model API calls).
Every caller uses `llm.chat()`."""
from core import llm_orchestrate


def configured() -> bool:
    return llm_orchestrate.configured()


def chat(messages: list[dict], max_tokens: int | None = None, temperature: float = 0.2) -> dict:
    """Return {content, prompt_tokens, completion_tokens, elapsed_s}."""
    return llm_orchestrate.chat(messages, max_tokens, temperature)
