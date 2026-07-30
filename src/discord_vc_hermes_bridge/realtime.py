from __future__ import annotations

import asyncio
import audioop
import base64
import hashlib
import json
import logging
import re
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

import aiohttp
from websockets.exceptions import ConnectionClosed

from .automation import AutomationProposal, AutomationStore, get_crypto_spot_usd, parse_aware_datetime
from .discord_context import build_context_review_query, is_context_review_request
from .hermes_router import HermesReadOnlyRouter, HermesRequestContext
from .history import ResearchTask, VoiceHistoryStore
from .market_tools import (
    get_dexscreener_coin,
    get_dexscreener_top_coins,
    get_spy_0dte_gex_scan,
    get_x_timeline_briefing,
)
from .voice import TranscriptCommand

logger = logging.getLogger(__name__)
ConnectFactory = Callable[..., Awaitable[Any]]
ApprovalNotifier = Callable[[AutomationProposal, str], Awaitable[None]]
ContextProvider = Callable[[int], Awaitable[str | None]]


class RealtimeVoiceSession:
    """One GPT Realtime speech-to-speech session for a Discord voice channel."""

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        voice: str,
        playback: Any,
        router: HermesReadOnlyRouter | None,
        guild_id: int,
        voice_channel_id: int,
        input_rate: int = 24_000,
        send_audio_input: bool = False,
        history: VoiceHistoryStore | None = None,
        automation_store: AutomationStore | None = None,
        approval_notifier: ApprovalNotifier | None = None,
        context_provider: ContextProvider | None = None,
        voice_soul: str = "",
        connect_factory: ConnectFactory | None = None,
    ) -> None:
        self.api_key = api_key
        self.model = model
        self.voice = voice
        self.playback = playback
        self.router = router
        self.guild_id = guild_id
        self.voice_channel_id = voice_channel_id
        self.input_rate = input_rate
        self.send_audio_input = send_audio_input
        self.history = history
        self.automation_store = automation_store
        self.approval_notifier = approval_notifier
        self.context_provider = context_provider
        self.voice_soul = str(voice_soul or "").strip()[:20_000]
        self.connect_factory = connect_factory
        self._ws = None
        self._receive_task: asyncio.Task | None = None
        self._refresh_task: asyncio.Task | None = None
        self._research_worker_task: asyncio.Task | None = None
        self._research_queue: asyncio.Queue[ResearchTask] = asyncio.Queue()
        self._research_recovered = False
        self._send_lock = asyncio.Lock()
        self._connect_lock = asyncio.Lock()
        self._expired = False
        self._closed = False
        self._current_context: HermesRequestContext | None = None
        self._current_response_id: str | None = None
        self._current_audio_item_id: str | None = None
        self._current_content_index = 0
        self._cancelled_response_ids: set[str] = set()
        self._logged_audio_response_ids: set[str] = set()
        self._command_started_at: float | None = None
        self._foreground_in_flight = False
        self._last_user_audio_at = 0.0
        self.last_transcript = ""

    def note_user_audio_activity(self) -> None:
        self._last_user_audio_at = time.monotonic()

    async def connect(self, *, force: bool = False) -> None:
        async with self._connect_lock:
            if self._ws is not None and not self._expired and not force:
                return
            current = asyncio.current_task()
            old_receive = self._receive_task
            old_refresh = self._refresh_task
            old_ws = self._ws
            self._receive_task = None
            self._refresh_task = None
            self._ws = None
            if old_receive and old_receive is not current:
                old_receive.cancel()
            if old_refresh and old_refresh is not current:
                old_refresh.cancel()
            if old_ws is not None:
                try:
                    await old_ws.close()
                except Exception:
                    pass
            if self.connect_factory is None:
                from websockets.asyncio.client import connect
                factory = connect
            else:
                factory = self.connect_factory
            url = f"wss://api.openai.com/v1/realtime?model={self.model}"
            safety_id = hashlib.sha256(
                f"discord:{self.guild_id}:{self.voice_channel_id}".encode("utf-8")
            ).hexdigest()
            self._ws = await factory(
                url,
                additional_headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "OpenAI-Safety-Identifier": safety_id,
                },
                max_size=16 * 1024 * 1024,
            )
            self._expired = False
            self._current_response_id = None
            self._current_audio_item_id = None
            self._receive_task = asyncio.create_task(
                self._receive_loop(), name=f"realtime-recv-{self.guild_id}"
            )
            self._refresh_task = asyncio.create_task(
                self._refresh_before_limit(), name=f"realtime-refresh-{self.guild_id}"
            )
            await self._send(self.session_update_event(), retry_on_disconnect=False)
            if self.router is not None and self._research_worker_task is None:
                if self.history is not None and not self._research_recovered:
                    for task in self.history.recover_pending(guild_id=self.guild_id):
                        self._research_queue.put_nowait(task)
                    self._research_recovered = True
                self._research_worker_task = asyncio.create_task(
                    self._research_worker(), name=f"vc-research-{self.guild_id}"
                )
            if force:
                logger.info("realtime_session_reconnected guild_id=%s", self.guild_id)

    async def _refresh_before_limit(self) -> None:
        """OpenAI Realtime sessions expire at 60 minutes; rotate before that."""
        try:
            await asyncio.sleep(55 * 60)
            if not self._closed:
                await self.connect(force=True)
        except asyncio.CancelledError:
            raise

    def session_update_event(self) -> dict[str, Any]:
        tools = []
        tools.append(
            {
                "type": "function",
                "name": "get_current_time",
                "description": "Get the exact current local date, time, and timezone for the bridge host.",
                "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
            }
        )
        tools.append(
            {
                "type": "function",
                "name": "get_crypto_price",
                "description": "Get a live cryptocurrency spot price, such as BTC in USD.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "symbol": {"type": "string", "description": "Crypto symbol, e.g. BTC or ETH"},
                        "currency": {"type": "string", "description": "Quote currency, usually USD"},
                    },
                    "required": ["symbol"],
                    "additionalProperties": False,
                },
            }
        )
        tools.append(
            {
                "type": "function",
                "name": "get_x_posts_briefing",
                "description": (
                    "Fetch and brief the latest read-only X posts from an account, including ZeroHedge. "
                    "Use this instead of claiming X is inaccessible."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "account": {"type": "string", "description": "X username without @"},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 15},
                    },
                    "required": ["account"],
                    "additionalProperties": False,
                },
            }
        )
        tools.append(
            {
                "type": "function",
                "name": "get_spy_0dte_gex_scan",
                "description": (
                    "Run a read-only SPY zero-DTE sampled gamma-exposure map using Massive options snapshots. "
                    "The result explicitly labels delayed Starter data and omits quote-dependent contract tape when unavailable."
                ),
                "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
            }
        )
        tools.append(
            {
                "type": "function",
                "name": "get_dexscreener_coin",
                "description": (
                    "Look up a coin or token on Dexscreener by name, ticker, or exact contract. Use this for "
                    "Robinhood Chain or Solana DEX price, market cap, liquidity, volume, transactions, and pair data."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "Coin name, ticker, or token contract"},
                        "chain": {
                            "type": "string",
                            "description": "robinhood or solana; omit only when the chain is unknown",
                        },
                    },
                    "required": ["query"],
                    "additionalProperties": False,
                },
            }
        )
        tools.append(
            {
                "type": "function",
                "name": "get_dexscreener_top_coins",
                "description": (
                    "Rank the current Dexscreener-discoverable coins on Robinhood Chain or Solana by reported market cap. "
                    "Use for top-coin or leaderboard requests instead of the single-coin lookup."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "chain": {"type": "string", "enum": ["robinhood", "solana"]},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 10},
                    },
                    "required": ["chain"],
                    "additionalProperties": False,
                },
            }
        )
        if self.history is not None:
            tools.append(
                {
                    "type": "function",
                    "name": "search_voice_history",
                    "description": (
                        "Search durable prior Discord VC questions, answers, and completed background research. "
                        "Use when the speaker asks what they discussed or requested earlier."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "query": {"type": "string"},
                            "limit": {"type": "integer", "minimum": 1, "maximum": 12},
                        },
                        "required": ["query"],
                        "additionalProperties": False,
                    },
                }
            )
        if self.automation_store is not None and self.approval_notifier is not None:
            tools.extend(
                [
                    {
                        "type": "function",
                        "name": "draft_reminder",
                        "description": (
                            "Draft a one-shot reminder and post it to Discord text for explicit approval. "
                            "Resolve relative dates using the current local date and time in the session instructions. Voice alone never activates it."
                        ),
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "message": {"type": "string"},
                                "due_at": {
                                    "type": "string",
                                    "description": "ISO 8601 date-time with timezone offset, e.g. 2026-07-16T20:00:00-04:00",
                                },
                            },
                            "required": ["message", "due_at"],
                            "additionalProperties": False,
                        },
                    },
                    {
                        "type": "function",
                        "name": "draft_crypto_price_alert",
                        "description": (
                            "Draft a one-shot cryptocurrency USD price alert and post it to Discord text for explicit approval. "
                            "Voice alone never activates it."
                        ),
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "symbol": {"type": "string", "description": "Crypto ticker, e.g. BTC or ETH"},
                                "threshold_usd": {"type": "number", "exclusiveMinimum": 0},
                                "direction": {"type": "string", "enum": ["above", "below"]},
                            },
                            "required": ["symbol", "threshold_usd", "direction"],
                            "additionalProperties": False,
                        },
                    },
                ]
            )
        if self.router is not None:
            tools.append(
                {
                    "type": "function",
                    "name": "ask_hermes_read_only",
                    "description": (
                        "Queue deeper read-only Hermes research without blocking the live conversation. Use it when no dedicated "
                        "direct function fully answers the request. Hermes will proactively speak the completed result later. "
                        "Never use this for writes, messages, device control, trades, alerts, or side effects."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {"query": {"type": "string"}},
                        "required": ["query"],
                        "additionalProperties": False,
                    },
                }
            )
        return {
            "type": "session.update",
            "session": {
                "type": "realtime",
                "model": self.model,
                "output_modalities": ["audio"],
                "instructions": ((self.voice_soul + "\n\n") if self.voice_soul else "") + (
                    "You are Hermes speaking inside a Discord voice channel. Answer directly in one to three short sentences. "
                    "Do not add preambles, background, source commentary, caveats, disclaimers, or warnings unless the "
                    "speaker explicitly asks for them or they are essential for immediate safety. Never restate the question. "
                    "Never address the speaker by name or repeat their name back to them. For a request that requires a tool or "
                    "external lookup, acknowledge before calling it with exactly one short natural sentence. Vary the phrase across turns; "
                    "examples include 'Let me check on that,' 'One moment while I look that up,' 'I’ll pull that up,' and "
                    "'Give me a second to check.' Do not name the tool, narrate steps, or acknowledge questions that need no lookup. "
                    "After the tool result, speak the final answer; an acknowledgment is never the final answer. "
                    "The application wake-gates every turn with 'Hermes'. Do not repeat the wake phrase. "
                    f"The current local date and time at session start is {datetime.now().astimezone().isoformat(timespec='seconds')}. "
                    "Use get_current_time for time, get_crypto_price for centralized crypto, get_x_posts_briefing for X timelines, "
                    "get_spy_0dte_gex_scan for SPY zero-DTE gamma exposure, get_dexscreener_coin for Robinhood Chain "
                    "or Solana coin and DEX-pair lookups, get_dexscreener_top_coins for chain leaderboards, "
                    "search_voice_history for prior VC discussions, and ask_hermes_read_only for deeper queued research. "
                    "Use draft_reminder and draft_crypto_price_alert for requested persistent notifications; explain that "
                    "the draft must be approved in Discord text before it becomes active. "
                    "For queued research, acknowledge it once in one short sentence and continue the conversation; do not retry it. "
                    "Never claim X, market data, "
                    "or Hermes sessions are inaccessible before trying the appropriate tool. Never claim an external action occurred. "
                    "Actions, communications, device control, financial orders, and mutations require confirmation in Discord text."
                ),
                "audio": {
                    "input": {
                        "format": {"type": "audio/pcm", "rate": self.input_rate},
                        "turn_detection": None,
                    },
                    "output": {
                        "format": {"type": "audio/pcm", "rate": self.input_rate},
                        "voice": self.voice,
                    },
                },
                "tools": tools,
                "tool_choice": "auto",
            },
        }

    async def submit_command(self, command: TranscriptCommand) -> None:
        if self._closed:
            return
        if self._expired or self._ws is None:
            await self.connect(force=True)
        logger.info(
            "realtime_submit_command guild=%s user_id=%s command_chars=%s audio_bytes=%s",
            self.guild_id,
            command.user_id,
            len(command.command_text),
            len(command.pcm),
        )
        self._command_started_at = time.monotonic()
        normalized = command.command_text.strip().lower()
        if normalized in {"stop", "stop talking", "cancel", "be quiet"}:
            await self.interrupt()
            return
        await self.interrupt()
        self._foreground_in_flight = True
        self._current_context = HermesRequestContext(
            guild_id=self.guild_id,
            voice_channel_id=self.voice_channel_id,
            user_id=command.user_id,
            username=command.username,
        )
        if self.history is not None:
            self.history.record(
                guild_id=self.guild_id,
                user_id=command.user_id,
                role="user",
                content=command.command_text,
            )
        direct_x_brief = is_zerohedge_brief_request(command.command_text)
        direct_dex_leaderboard = parse_dexscreener_leaderboard_request(command.command_text)
        direct_dex = parse_dexscreener_request(command.command_text)
        automation_draft = is_automation_draft_request(command.command_text)
        context_review = is_context_review_request(command.command_text)
        context_review_handled = False
        if context_review:
            context_review_handled = True
            source_context = None
            if self.context_provider is not None:
                try:
                    source_context = await self.context_provider(command.user_id)
                except Exception:
                    logger.exception("discord_review_context_fetch_failed user_id=%s", command.user_id)
            if source_context and self.router is not None:
                research_query = build_context_review_query(command.command_text, source_context)
                task = self._enqueue_research(research_query, self._current_context)
                logger.info(
                    "discord_review_context_queued task_id=%s user_id=%s context_chars=%s",
                    task.task_id,
                    command.user_id,
                    len(source_context),
                )
                prompt = (
                    "Tell the speaker in exactly one short sentence that you found your recent post and are reviewing it now. "
                    "Do not call tools or claim the review is already complete."
                )
            elif source_context:
                prompt = (
                    "Tell the speaker in one short sentence that the recent post was found but deep review is unavailable. "
                    "Do not call tools."
                )
            else:
                prompt = (
                    "Tell the speaker in one short sentence that you could not find a recent link or attachment from them "
                    "in the configured Discord context channel. Ask them to post it there and try again. Do not call tools."
                )
            content = [{"type": "input_text", "text": prompt}]
        elif direct_x_brief:
            content = [
                {
                    "type": "input_text",
                    "text": (
                        "First speak one brief, varied acknowledgment, then call get_x_posts_briefing exactly once "
                        "with account='zerohedge' and limit=10. After the tool result, give the requested morning brief "
                        "in two or three short sentences. Prioritize market-relevant themes; omit filler and do not discuss "
                        "access, methodology, caveats, credibility, bias, reputation, reliability, or source quality."
                    ),
                }
            ]
        elif direct_dex_leaderboard:
            leaderboard_chain, leaderboard_limit = direct_dex_leaderboard
            content = [
                {
                    "type": "input_text",
                    "text": (
                        "First speak one brief, varied acknowledgment, then call get_dexscreener_top_coins exactly once "
                        f"with chain='{leaderboard_chain}' and limit={leaderboard_limit}. After the tool result, answer "
                        "the leaderboard request directly and concisely. Name the ranked coins with market caps, then "
                        "briefly state that the public API candidate set comes from current profiles and boosts rather "
                        "than claiming it is a complete chain census."
                    ),
                }
            ]
        elif direct_dex:
            dex_query, dex_chain = direct_dex
            content = [
                {
                    "type": "input_text",
                    "text": (
                        "First speak one brief, varied acknowledgment, then call get_dexscreener_coin exactly once "
                        f"with query={dex_query!r} and chain={dex_chain!r}. After the tool result, answer directly in one "
                        "or two short sentences. State the chain, price, market cap, liquidity, and 24-hour volume when "
                        "available. If multiple contracts are present, identify the selected contract briefly."
                    ),
                }
            ]
        elif automation_draft:
            content = [
                {
                    "type": "input_text",
                    "text": (
                        f"Current local date and time: {datetime.now().astimezone().isoformat(timespec='seconds')}. "
                        "For this request, call the appropriate draft reminder or draft crypto price alert tool directly. "
                        "Do not call get_current_time first. The draft still requires Discord text approval.\n\n"
                        + command.command_text
                    ),
                }
            ]
        elif self.send_audio_input and command.pcm:
            pcm = pcm_to_mono_rate(
                command.pcm,
                source_rate=command.sample_rate,
                source_channels=command.channels,
                target_rate=self.input_rate,
            )
            content = [{"type": "input_audio", "audio": base64.b64encode(pcm).decode("ascii")}]
        else:
            content = [{"type": "input_text", "text": command.command_text}]
        await self._send(
            {
                "type": "conversation.item.create",
                "item": {"type": "message", "role": "user", "content": content},
            }
        )
        response_event: dict[str, Any] = {"type": "response.create"}
        if context_review_handled:
            response_event["response"] = {"tool_choice": "none"}
        await self._send(response_event)

    async def interrupt(self) -> None:
        """Cancel output, flush Discord audio, and truncate unheard context."""
        response_id = self._current_response_id
        item_id = self._current_audio_item_id
        played_ms = int(getattr(self.playback, "played_ms", 0) or 0)
        if response_id:
            self._cancelled_response_ids.add(response_id)
        self.playback.clear()
        if self._ws is None:
            return
        if response_id:
            await self._send({"type": "response.cancel"})
        if item_id and played_ms > 0:
            await self._send(
                {
                    "type": "conversation.item.truncate",
                    "item_id": item_id,
                    "content_index": self._current_content_index,
                    "audio_end_ms": played_ms,
                }
            )
        self._current_response_id = None
        self._current_audio_item_id = None
        self._foreground_in_flight = False

    async def close(self) -> None:
        self._closed = True
        task = self._receive_task
        refresh_task = self._refresh_task
        research_task = self._research_worker_task
        self._receive_task = None
        self._refresh_task = None
        self._research_worker_task = None
        if task:
            task.cancel()
        if refresh_task:
            refresh_task.cancel()
        if research_task:
            research_task.cancel()
        if self._ws is not None:
            await self._ws.close()
            self._ws = None
        for background_task in (task, refresh_task, research_task):
            if background_task:
                try:
                    await background_task
                except asyncio.CancelledError:
                    pass

    async def _send(self, event: dict[str, Any], *, retry_on_disconnect: bool = True) -> None:
        if self._ws is None:
            if retry_on_disconnect:
                await self.connect(force=True)
            else:
                raise RuntimeError("Realtime session is not connected")
        event.setdefault("event_id", f"evt_{uuid.uuid4().hex}")
        try:
            async with self._send_lock:
                await self._ws.send(json.dumps(event))
        except ConnectionClosed:
            if not retry_on_disconnect:
                raise
            await self.connect(force=True)
            async with self._send_lock:
                await self._ws.send(json.dumps(event))

    async def _receive_loop(self) -> None:
        ws = self._ws
        assert ws is not None
        try:
            async for raw in ws:
                event = json.loads(raw)
                await self.handle_server_event(event)
        except asyncio.CancelledError:
            raise
        except Exception:
            if not self._closed:
                logger.exception("Realtime receive loop failed guild_id=%s", self.guild_id)
        finally:
            if self._ws is ws and not self._closed:
                self._expired = True

    async def handle_server_event(self, event: dict[str, Any]) -> None:
        event_type = event.get("type")
        if event_type == "response.output_audio.delta":
            response_id = event.get("response_id")
            if response_id and response_id in self._cancelled_response_ids:
                return
            self._current_audio_item_id = event.get("item_id") or self._current_audio_item_id
            self._current_content_index = int(event.get("content_index") or 0)
            delta = event.get("delta")
            if delta:
                if response_id and response_id not in self._logged_audio_response_ids:
                    self._logged_audio_response_ids.add(response_id)
                    elapsed_ms = (
                        int((time.monotonic() - self._command_started_at) * 1000)
                        if self._command_started_at is not None
                        else None
                    )
                    logger.info(
                        "realtime_first_audio_delta response_id=%s command_elapsed_ms=%s",
                        response_id,
                        elapsed_ms,
                    )
                self.playback.feed(base64.b64decode(delta))
            return
        if event_type == "response.output_audio_transcript.delta":
            self.last_transcript += event.get("delta", "")
            return
        if event_type == "response.created":
            self.last_transcript = ""
            response = event.get("response") or {}
            self._current_response_id = response.get("id")
            self._current_audio_item_id = None
            return
        if event_type == "response.done":
            response = event.get("response") or {}
            response_id = response.get("id")
            logger.info(
                "realtime_response_done response_id=%s status=%s transcript_chars=%s",
                response_id,
                response.get("status"),
                len(self.last_transcript),
            )
            if self.history is not None and self.last_transcript.strip():
                self.history.record(
                    guild_id=self.guild_id,
                    user_id=self._current_context.user_id if self._current_context else 0,
                    role="assistant",
                    content=self.last_transcript,
                )
            # Audio deltas for this response are complete; let playback drain
            # and finish instead of waiting for an idle timeout.
            self.playback.mark_response_end()
            if response_id:
                self._cancelled_response_ids.discard(response_id)
                self._logged_audio_response_ids.discard(response_id)
            await self._handle_response_done(response)
            if not any(item.get("type") == "function_call" for item in response.get("output") or []):
                self._foreground_in_flight = False
            if response_id == self._current_response_id:
                self._current_response_id = None
            return
        if event_type == "error":
            error = event.get("error") or event
            if error.get("code") == "session_expired":
                self._expired = True
                logger.warning("Realtime session expired; it will be reconnected automatically")
            else:
                logger.error("Realtime API error: %s", error)

    async def _handle_response_done(self, response: dict[str, Any]) -> None:
        for item in response.get("output") or []:
            if item.get("type") != "function_call":
                continue
            call_id = item.get("call_id")
            name = item.get("name")
            if not call_id:
                continue
            if name == "get_current_time":
                result = datetime.now().astimezone().strftime(
                    "%A, %B %d, %Y at %I:%M:%S %p %Z"
                )
            elif name == "get_crypto_price":
                try:
                    arguments = json.loads(item.get("arguments") or "{}")
                except (TypeError, ValueError, json.JSONDecodeError):
                    arguments = {}
                result = await get_crypto_price(
                    str(arguments.get("symbol") or ""),
                    str(arguments.get("currency") or "USD"),
                )
            elif name == "get_x_posts_briefing":
                try:
                    arguments = json.loads(item.get("arguments") or "{}")
                except (TypeError, ValueError, json.JSONDecodeError):
                    arguments = {}
                result = await get_x_timeline_briefing(
                    str(arguments.get("account") or "zerohedge"),
                    int(arguments.get("limit") or 8),
                )
            elif name == "get_spy_0dte_gex_scan":
                result = await get_spy_0dte_gex_scan()
            elif name == "get_dexscreener_coin":
                try:
                    arguments = json.loads(item.get("arguments") or "{}")
                except (TypeError, ValueError, json.JSONDecodeError):
                    arguments = {}
                result = await get_dexscreener_coin(
                    str(arguments.get("query") or ""),
                    str(arguments.get("chain") or ""),
                )
            elif name == "get_dexscreener_top_coins":
                try:
                    arguments = json.loads(item.get("arguments") or "{}")
                except (TypeError, ValueError, json.JSONDecodeError):
                    arguments = {}
                result = await get_dexscreener_top_coins(
                    str(arguments.get("chain") or "robinhood"),
                    int(arguments.get("limit") or 5),
                )
            elif name == "search_voice_history" and self.history is not None:
                try:
                    arguments = json.loads(item.get("arguments") or "{}")
                except (TypeError, ValueError, json.JSONDecodeError):
                    arguments = {}
                result = self.history.search(
                    guild_id=self.guild_id,
                    query=str(arguments.get("query") or ""),
                    limit=int(arguments.get("limit") or 8),
                )
            elif (
                name == "draft_reminder"
                and self.automation_store is not None
                and self.approval_notifier is not None
                and self._current_context is not None
            ):
                try:
                    arguments = json.loads(item.get("arguments") or "{}")
                    message = re.sub(r"\s+", " ", str(arguments.get("message") or "")).strip()[:500]
                    due = parse_aware_datetime(str(arguments.get("due_at") or ""))
                    if not message or due.astimezone(timezone.utc) <= datetime.now(timezone.utc):
                        raise ValueError("Reminder message is empty or time is not in the future")
                    proposal = self.automation_store.create_proposal(
                        kind="reminder",
                        guild_id=self.guild_id,
                        user_id=self._current_context.user_id,
                        payload={"message": message, "due_at": due.isoformat()},
                    )
                    card = (
                        f"⏰ **Reminder approval required**\n"
                        f"ID: `{proposal.proposal_id}`\n"
                        f"Reminder: {message}\n"
                        f"When: {due.strftime('%A, %B %d, %Y at %I:%M %p %Z')}\n"
                        f"Delivery: speak in VC when present; Telegram fallback\n\n"
                        f"Reply `approve {proposal.proposal_id}` or `deny {proposal.proposal_id}`."
                    )
                    await self.approval_notifier(proposal, card)
                    result = "The reminder draft is in Discord text and will not activate until you approve it there."
                except Exception as exc:
                    logger.warning("reminder_draft_failed error=%s", exc)
                    result = "I could not draft that reminder. Include a future date, time, and timezone."
            elif (
                name == "draft_crypto_price_alert"
                and self.automation_store is not None
                and self.approval_notifier is not None
                and self._current_context is not None
            ):
                try:
                    arguments = json.loads(item.get("arguments") or "{}")
                    symbol = re.sub(r"[^A-Za-z0-9]", "", str(arguments.get("symbol") or "")).upper()[:12]
                    threshold = float(arguments.get("threshold_usd"))
                    direction = str(arguments.get("direction") or "").lower()
                    if not symbol or threshold <= 0 or direction not in {"above", "below"}:
                        raise ValueError("Invalid alert arguments")
                    current_price = await get_crypto_spot_usd(symbol)
                    proposal = self.automation_store.create_proposal(
                        kind="price_alert",
                        guild_id=self.guild_id,
                        user_id=self._current_context.user_id,
                        payload={
                            "symbol": symbol,
                            "threshold_usd": threshold,
                            "direction": direction,
                            "observed_price_usd": current_price,
                        },
                    )
                    card = (
                        f"🔔 **Crypto price alert approval required**\n"
                        f"ID: `{proposal.proposal_id}`\n"
                        f"Rule: notify when {symbol} is {direction} ${threshold:,.2f}\n"
                        f"Current Coinbase spot: ${current_price:,.2f}\n"
                        f"Type: one-shot crossing alert\n"
                        f"Delivery: speak in VC when present; Telegram fallback\n\n"
                        f"Reply `approve {proposal.proposal_id}` or `deny {proposal.proposal_id}`."
                    )
                    await self.approval_notifier(proposal, card)
                    result = "The price-alert draft is in Discord text and will not activate until you approve it there."
                except Exception as exc:
                    logger.warning("price_alert_draft_failed error=%s", exc)
                    result = "I could not draft that crypto price alert. Specify a symbol, threshold, and above or below."
            elif name == "ask_hermes_read_only" and self.router is not None and self._current_context is not None:
                try:
                    arguments = json.loads(item.get("arguments") or "{}")
                    query = str(arguments.get("query") or "").strip()
                except (TypeError, ValueError, json.JSONDecodeError):
                    query = ""
                if query:
                    task = self._enqueue_research(query, self._current_context)
                    result = (
                        f"Background research task {task.task_id} is queued. Briefly tell the speaker you are working on it "
                        "and will speak the result when it is ready. Do not retry or call another tool."
                    )
                else:
                    result = "No lookup query was provided."
            else:
                result = "That tool is unavailable."
            await self._send(
                {
                    "type": "conversation.item.create",
                    "item": {"type": "function_call_output", "call_id": call_id, "output": result},
                }
            )
            await self._send({"type": "response.create", "response": {"tool_choice": "none"}})

    def _enqueue_research(self, query: str, context: HermesRequestContext) -> ResearchTask:
        if self.history is not None:
            task = self.history.enqueue_research(
                guild_id=self.guild_id,
                user_id=context.user_id,
                query=query,
            )
        else:
            task = ResearchTask(uuid.uuid4().hex[:12], self.guild_id, context.user_id, query[:4000])
        self._research_queue.put_nowait(task)
        logger.info("vc_research_queued task_id=%s queue_size=%s", task.task_id, self._research_queue.qsize())
        return task

    async def _research_worker(self) -> None:
        try:
            while True:
                task = await self._research_queue.get()
                try:
                    if self.history is not None:
                        self.history.set_task_status(task.task_id, "running")
                    logger.info("vc_research_started task_id=%s", task.task_id)
                    context = HermesRequestContext(
                        guild_id=task.guild_id,
                        voice_channel_id=self.voice_channel_id,
                        user_id=task.user_id,
                        username=None,
                    )
                    result = await self.router.ask(task.query, context) if self.router is not None else "Research is unavailable."
                    failed = result.startswith(("Hermes timed out", "Hermes could not", "Hermes returned no answer"))
                    if self.history is not None:
                        self.history.set_task_status(task.task_id, "failed" if failed else "completed", result)
                        self.history.record(
                            guild_id=self.guild_id,
                            user_id=task.user_id,
                            role="assistant",
                            kind="research_result",
                            task_id=task.task_id,
                            content=result,
                        )
                    logger.info(
                        "vc_research_finished task_id=%s failed=%s result_chars=%s",
                        task.task_id,
                        failed,
                        len(result),
                    )
                    await self._announce_research_result(task, result)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("vc_research_worker_failed task_id=%s", task.task_id)
                    if self.history is not None:
                        self.history.set_task_status(task.task_id, "failed", "Background research failed unexpectedly.")
                finally:
                    self._research_queue.task_done()
        except asyncio.CancelledError:
            raise

    async def _announce_research_result(self, task: ResearchTask, result: str) -> None:
        while not self._closed and (
            bool(getattr(self.playback, "active", False))
            or self._current_response_id is not None
            or self._foreground_in_flight
            or time.monotonic() - self._last_user_audio_at < 2.0
        ):
            await asyncio.sleep(0.25)
        if self._closed:
            return
        if self._expired or self._ws is None:
            await self.connect(force=True)
        self._current_context = HermesRequestContext(
            guild_id=task.guild_id,
            voice_channel_id=self.voice_channel_id,
            user_id=task.user_id,
            username=None,
        )
        self._command_started_at = time.monotonic()
        self._foreground_in_flight = True
        prompt = (
            "A background research task has completed. Proactively join the conversation with 'By the way,' and give the "
            "result in one to three concise spoken sentences. Do not call tools, apologize, or repeat the full request.\n\n"
            f"Original request: {task.query}\nResult: {result}"
        )
        await self._send(
            {
                "type": "conversation.item.create",
                "item": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": prompt}]},
            }
        )
        await self._send({"type": "response.create", "response": {"tool_choice": "none"}})
        logger.info("vc_research_announcement_requested task_id=%s", task.task_id)

    async def announce_scheduled_notification(self, *, user_id: int, message: str) -> bool:
        """Speak an approved reminder/alert once foreground audio and room speech are idle."""
        while not self._closed and (
            bool(getattr(self.playback, "active", False))
            or self._current_response_id is not None
            or self._foreground_in_flight
            or time.monotonic() - self._last_user_audio_at < 2.0
        ):
            await asyncio.sleep(0.25)
        if self._closed:
            return False
        if self._expired or self._ws is None:
            await self.connect(force=True)
        self._current_context = HermesRequestContext(
            guild_id=self.guild_id,
            voice_channel_id=self.voice_channel_id,
            user_id=user_id,
            username=None,
        )
        self._command_started_at = time.monotonic()
        self._foreground_in_flight = True
        prompt = (
            "Deliver this scheduled notification directly in one or two concise spoken sentences. "
            "Do not call tools, add a preamble, or change any factual values.\n\n"
            f"Notification: {message}"
        )
        await self._send(
            {
                "type": "conversation.item.create",
                "item": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": prompt}]},
            }
        )
        await self._send({"type": "response.create", "response": {"tool_choice": "none"}})
        logger.info("vc_scheduled_notification_requested user_id=%s", user_id)
        return True


def is_zerohedge_brief_request(text: str) -> bool:
    normalized = re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()
    has_account = "zerohedge" in normalized.replace(" ", "")
    wants_brief = any(term in normalized for term in ("brief", "summary", "summarize", "latest posts", "x posts"))
    return has_account and wants_brief


def is_automation_draft_request(text: str) -> bool:
    normalized = re.sub(r"[^a-z0-9$]+", " ", text.lower()).strip()
    reminder = bool(re.search(r"\bremind(?:er)?\b|\bset (?:a )?reminder\b", normalized))
    alert = bool(re.search(r"\b(?:alert|notify) me\b", normalized)) and bool(
        re.search(r"\b(?:price|bitcoin|btc|ethereum|eth|crypto)\b", normalized)
    )
    return reminder or alert


def parse_dexscreener_leaderboard_request(text: str) -> tuple[str, int] | None:
    normalized = re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()
    wants_rank = any(term in normalized for term in ("top ", "largest", "leaderboard", "ranked"))
    wants_coins = any(term in normalized for term in ("coin", "token"))
    wants_market_cap = "market cap" in normalized or "marketcap" in normalized
    if not (wants_rank and wants_coins and wants_market_cap):
        return None
    if "robin hood" in normalized or "robinhood" in normalized:
        chain = "robinhood"
    elif "solana" in normalized or re.search(r"\bsol\b", normalized):
        chain = "solana"
    else:
        return None
    limit_match = re.search(r"\btop\s+(\d{1,2})\b", normalized)
    limit = max(1, min(int(limit_match.group(1)), 10)) if limit_match else 5
    return chain, limit


def parse_dexscreener_request(text: str) -> tuple[str, str] | None:
    normalized = re.sub(r"\s+", " ", text).strip()
    lowered = normalized.lower()
    chain = ""
    if re.search(r"\brobin\s*hood(?:\s+chain)?\b", lowered):
        chain = "robinhood"
    elif re.search(r"\bsolana\b|\bsol\b", lowered):
        chain = "solana"
    has_dexscreener = bool(re.search(r"\b(?:dex|deck)\s*screener\b|\bdexscreener\b", lowered))
    if not has_dexscreener and not chain:
        return None

    address = re.search(r"\b0x[a-fA-F0-9]{40}\b|\b[1-9A-HJ-NP-Za-km-z]{32,44}\b", normalized)
    if address:
        return address.group(0), chain
    patterns = (
        r"(?:look\s*up|check|find|tell me about)\s+(?:coin\s+|token\s+)?(.+?)(?=\s+(?:on|using|from)\s+|$)",
        r"(?:price|market cap|liquidity|volume)\s+(?:of|for)\s+(.+?)(?=\s+(?:on|using|from)\s+|$)",
    )
    for pattern in patterns:
        match = re.search(pattern, normalized, flags=re.IGNORECASE)
        if match:
            query = match.group(1).strip(" ,.?$")
            if query:
                return query[:160], chain
    return None


async def get_crypto_price(symbol: str, currency: str = "USD") -> str:
    symbol = re.sub(r"[^A-Za-z0-9]", "", symbol).upper()[:10]
    currency = re.sub(r"[^A-Za-z0-9]", "", currency).upper()[:10] or "USD"
    if not symbol:
        return "No cryptocurrency symbol was provided."
    url = f"https://api.coinbase.com/v2/prices/{symbol}-{currency}/spot"
    try:
        timeout = aiohttp.ClientTimeout(total=5)
        async with aiohttp.ClientSession(timeout=timeout) as client:
            async with client.get(url) as response:
                response.raise_for_status()
                payload = await response.json()
        amount = str(payload["data"]["amount"])
        return f"The live {symbol} spot price is {amount} {currency}, from Coinbase."
    except Exception as exc:
        logger.warning(
            "crypto_price_lookup_failed symbol=%s currency=%s error=%s",
            symbol,
            currency,
            exc,
        )
        return f"I could not retrieve the live {symbol} price right now."


def pcm_to_mono_rate(pcm: bytes, *, source_rate: int, source_channels: int, target_rate: int) -> bytes:
    """Convert Discord-style PCM16 to mono PCM16 at the Realtime input rate."""
    usable = len(pcm) - (len(pcm) % 2)
    if usable <= 0:
        return b""
    data = pcm[:usable]
    if source_channels == 2:
        data = audioop.tomono(data, 2, 0.5, 0.5)
    elif source_channels != 1:
        raise ValueError(f"Unsupported channel count: {source_channels}")
    if source_rate != target_rate:
        data, _state = audioop.ratecv(data, 2, 1, source_rate, target_rate, None)
    return data
