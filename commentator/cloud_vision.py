"""System One through the booth proxy, using the SDK's question and answer types, not its transport."""
import logging

from typesafe_sdk import Image, SystemOneResponse, Usage

from .cloud_ai import CloudAI, safe_response
from .minimap import _inline_assets


class ProxyUsage(Usage):
    cost_usd: float


class ProxyVision:
    def __init__(self, ai: CloudAI) -> None:
        self.ai = ai

    async def system_one(self, state, questions, model, extra_headers, **extra) -> SystemOneResponse:
        data = await self.ai.post("vision", {
            "state": {k: str(v) if isinstance(v, Image) else v for k, v in state.items()},
            "questions": {k: v if isinstance(v, dict) else v.model_dump(mode="json") for k, v in questions.items()},
            "assets": _inline_assets(state),
        })
        with safe_response():
            answers = {}
            for name, answer in data["answers"].items():
                kind = answer["type"]
                if isinstance(kind, str) and kind not in {"noul", "choice", "score", "box"}:
                    logging.getLogger(__name__).warning("Ignoring unknown System One answer type")
                else:
                    answers[name] = answer
            used = data["usage"]
            return SystemOneResponse(model=data["model"], answers=answers, usage=ProxyUsage(
                input_tokens=used["in"], output_tokens=used["out"], cost_usd=used["cost_usd"]))
