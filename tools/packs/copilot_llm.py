"""Runs pack text requests through the GitHub Copilot CLI (`copilot -p`), so they bill to the Copilot plan
rather than to an Anthropic or OpenAI API key; or through Claude Code (`claude -p`) on its claude.ai login."""

from __future__ import annotations

import asyncio
import json
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path


@dataclass
class Reply:
    text: str
    input_tokens: int
    output_tokens: int
    premium_requests: float
    ai_credits: float
    list_usd: float = 0.0


def extract_json(out: str) -> str:
    """The object in a reply, without any code fence or chatter around it."""
    m = re.search(r"```(?:json)?\s*(\{.*\})\s*```", out, re.S)
    if m:
        return m.group(1)
    start, end = out.find("{"), out.rfind("}")
    if start < 0 or end < start:
        raise ValueError(f"no JSON object in reply: {out[:120]!r}")
    return out[start:end + 1]


class CopilotLLM:
    def __init__(self, model: str, effort: str = "high", timeout: float = 900, exe: str = "copilot") -> None:
        self.model, self.effort, self.timeout, self.exe = model, effort, timeout, exe

    async def complete_json(self, system: str, user: str, schema: dict, cache: bool = False) -> Reply:
        del cache
        ask = (f"{system}\n\n---\n\n{user}\n\nReply with only a JSON object matching this JSON schema, with no "
               f"code fence and nothing else:\n{json.dumps(schema)}")
        # An empty scratch directory, no tools and no custom instructions, so the CLI is just the model.
        with tempfile.TemporaryDirectory(prefix="packtext-") as tmp:
            usage = Path(tmp) / "usage.json"
            proc = await asyncio.create_subprocess_exec(
                self.exe, "-p", ask, "--model", self.model, "--reasoning-effort", self.effort, "--silent",
                "--available-tools", "--no-custom-instructions", "--no-ask-user", "--usage-output-file", str(usage),
                cwd=tmp, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE)
            try:
                out, err = await asyncio.wait_for(proc.communicate(), self.timeout)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                raise
            if proc.returncode:
                raise RuntimeError(f"copilot exited {proc.returncode}: {err.decode(errors='replace')[:200]}")
            u = json.loads(usage.read_text()) if usage.exists() else {}
        tok = u.get("tokenDetails", {})
        return Reply(
            text=out.decode(errors="replace"),  # parsed by the caller, after it counts the usage
            input_tokens=sum(tok.get(k, {}).get("tokenCount", 0) for k in ("input", "cache_read", "cache_write")),
            output_tokens=tok.get("output", {}).get("tokenCount", 0),
            premium_requests=u.get("totalPremiumRequestCost", 0.0),
            ai_credits=u.get("totalNanoAiu", 0) / 1e9,
        )


class ClaudeCodeLLM:
    """The same requests through Claude Code (`claude -p`), on its claude.ai login. Run from the home directory
    with no tools, and with ANTHROPIC_API_KEY removed so it can't fall back to billing the API key."""

    def __init__(self, model: str, effort: str = "high", timeout: float = 900, exe: str = "claude") -> None:
        self.model, self.effort, self.timeout, self.exe = model, effort, timeout, exe

    async def complete_json(self, system: str, user: str, schema: dict, cache: bool = False) -> Reply:
        del cache
        ask = (f"{user}\n\nReply with only a JSON object matching this JSON schema, with no code fence and "
               f"nothing else:\n{json.dumps(schema)}")
        env = {k: v for k, v in os.environ.items() if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")}
        proc = await asyncio.create_subprocess_exec(
            self.exe, "-p", ask, "--model", self.model, "--effort", self.effort, "--output-format", "json",
            "--tools", "", "--no-session-persistence", "--system-prompt", system,
            cwd=Path.home(), env=env, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE)
        try:
            out, err = await asyncio.wait_for(proc.communicate(), self.timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise
        if proc.returncode:
            raise RuntimeError(f"claude exited {proc.returncode}: {(err or out).decode(errors='replace')[:200]}")
        r = json.loads(out)
        if r.get("is_error"):
            raise RuntimeError(f"claude error: {str(r.get('result'))[:200]}")
        u = r.get("usage", {})
        return Reply(
            text=r.get("result", ""),
            input_tokens=sum(u.get(k, 0) for k in ("input_tokens", "cache_creation_input_tokens",
                                                   "cache_read_input_tokens")),
            output_tokens=u.get("output_tokens", 0),
            premium_requests=0.0, ai_credits=0.0, list_usd=r.get("total_cost_usd", 0.0),
        )
