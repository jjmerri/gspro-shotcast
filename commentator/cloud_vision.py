"""System One through the booth proxy, using the SDK's question and answer types, not its transport."""
from typesafe_sdk import Image, SystemOneResponse, Usage

from .cloud_ai import CloudAI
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
        used = data["usage"]
        return SystemOneResponse(model=data["model"], answers=data["answers"], usage=ProxyUsage(
            input_tokens=used["in"], output_tokens=used["out"], cost_usd=used["cost_usd"]))
