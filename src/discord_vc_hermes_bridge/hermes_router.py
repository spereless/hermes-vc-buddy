from __future__ import annotations

import asyncio
import logging
import re
import shlex
import time
from dataclasses import dataclass

logger = logging.getLogger(__name__)
ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


@dataclass(frozen=True)
class HermesRequestContext:
    guild_id: int
    voice_channel_id: int
    user_id: int
    username: str | None


class HermesReadOnlyRouter:
    """Run a read-only, skill-aware Hermes query for Realtime function calls."""

    def __init__(self, *, command: str, timeout_seconds: int, toolsets: str) -> None:
        self.command = command
        self.timeout_seconds = timeout_seconds
        self.toolsets = toolsets

    def build_argv(self, query: str, context: HermesRequestContext) -> list[str]:
        base = shlex.split(self.command)
        base = [part for part in base if part not in {"-q", "--query"}]
        envelope = (
            "You are answering a spoken request from Discord VC. READ-ONLY MODE. "
            "Do not send messages, modify files, control devices, place trades, or perform any external side effect. "
            "If the request requires an action or approval, say it must be confirmed in Discord text. "
            "For live facts, use web tools or non-mutating terminal/API lookups. "
            "If one web-search backend is unavailable, try the browser, x-cli for X, or an appropriate configured API; "
            "do not stop after the first unavailable source. "
            "For prior conversations, use session_search. Load and follow relevant installed skills when useful. "
            "You have the default Hermes profile's memories, session history, skills, configured APIs, and MCP tools "
            "that are available through the allowlisted toolsets. "
            "Return only the direct answer in one to three short sentences suitable for speech. "
            "No preamble, background, repeated question, caveats, disclaimers, or warnings unless requested or essential for safety. "
            "Do not address the speaker by name or repeat their name.\n"
            f"Context: guild_id={context.guild_id} voice_channel_id={context.voice_channel_id} "
            f"speaker_id={context.user_id} speaker={context.username or 'unknown'}\n"
            f"Request: {query}"
        )
        if "-Q" not in base and "--quiet" not in base:
            base.append("-Q")
        argv = [
            *base,
            "--source",
            "tool",
            "--max-turns",
            "12",
        ]
        skills = self._skills_for_query(query)
        if skills:
            argv.extend(["--skills", ",".join(skills)])
        return [
            *argv,
            "--toolsets",
            self.toolsets,
            "-q",
            envelope,
        ]

    @staticmethod
    def _skills_for_query(query: str) -> list[str]:
        lowered = query.lower()
        skills: list[str] = []
        if re.search(r"\b(x|twitter|tweet|tweets|post|posts|zerohedge)\b", lowered):
            skills.extend(["xitter", "sam-market-api-toolkit"])
        if re.search(r"\b(gex|gamma exposure|0dte|zero.dte|options flow)\b", lowered):
            skills.extend(["massive-options-uoa-gex-event-study", "sam-market-api-toolkit"])
        if re.search(r"\b(dexscreener|robinhood chain|solana|token|coin|liquidity|market cap|fdv)\b", lowered):
            skills.append("sam-market-api-toolkit")
        if re.search(r"\b(fundamental|fundamentals|revenue|cash flow|balance sheet|insider|institutional|estimate)\b", lowered):
            skills.extend(["financial-datasets-api", "sam-market-api-toolkit"])
        elif re.search(r"\b(spy|stock|stocks|market|markets|earnings|options|sec filing)\b", lowered):
            skills.append("sam-market-api-toolkit")
        return list(dict.fromkeys(skills))

    async def ask(self, query: str, context: HermesRequestContext) -> str:
        argv = self.build_argv(query, context)
        started = time.monotonic()
        logger.info("hermes_read_only_start user_id=%s", context.user_id)
        process = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=self.timeout_seconds)
        except asyncio.CancelledError:
            process.kill()
            await process.communicate()
            raise
        except asyncio.TimeoutError:
            process.kill()
            await process.communicate()
            logger.warning("hermes_read_only_timeout elapsed_ms=%s", int((time.monotonic() - started) * 1000))
            return "Hermes timed out. Please try again or use Discord text."
        if process.returncode != 0:
            logger.error(
                "hermes_read_only_failed returncode=%s elapsed_ms=%s stderr=%s",
                process.returncode,
                int((time.monotonic() - started) * 1000),
                stderr.decode(errors="ignore")[-500:],
            )
            return "Hermes could not complete that lookup. Please try again in Discord text."
        text = ANSI_RE.sub("", stdout.decode(errors="ignore")).strip()
        text = "\n".join(
            line for line in text.splitlines() if not line.strip().lower().startswith("session_id:")
        ).strip()
        if not text:
            return "Hermes returned no answer. Please try again in Discord text."
        logger.info(
            "hermes_read_only_done elapsed_ms=%s answer_chars=%s",
            int((time.monotonic() - started) * 1000),
            len(text),
        )
        return text[-4_000:]
