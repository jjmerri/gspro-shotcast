from ..config import LLMConfig
from .base import LLMClient, LLMResult


def build_llm(cfg: LLMConfig, *, ai=None) -> LLMClient:
    if cfg.provider == "shotcast":
        from .shotcast_client import ShotcastClient

        if ai is None:
            raise RuntimeError("RoundLocker model calls need a paired booth session")
        return ShotcastClient(cfg, ai)
    if cfg.provider == "anthropic":
        from .anthropic_client import AnthropicClient

        return AnthropicClient(cfg)
    if cfg.provider == "openai":
        from .openai_client import OpenAIClient

        return OpenAIClient(cfg)
    if cfg.provider == "openrouter":
        from .openrouter_client import OpenRouterClient

        return OpenRouterClient(cfg)
    from .ollama_client import OllamaClient

    return OllamaClient(cfg)


__all__ = ["LLMClient", "LLMResult", "build_llm"]
