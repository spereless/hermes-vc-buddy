from __future__ import annotations

import asyncio
import base64
import json

import pytest

from discord_vc_hermes_bridge.automation import AutomationStore
from discord_vc_hermes_bridge.hermes_router import HermesRequestContext
from discord_vc_hermes_bridge.history import VoiceHistoryStore
from discord_vc_hermes_bridge.realtime import (
    RealtimeVoiceSession,
    is_automation_draft_request,
    is_zerohedge_brief_request,
    parse_dexscreener_leaderboard_request,
    parse_dexscreener_request,
    pcm_to_mono_rate,
)
from discord_vc_hermes_bridge.voice import TranscriptCommand


class FakePlayback:
    def __init__(self):
        self.chunks = []
        self.clears = 0
        self.response_ends = 0

    def feed(self, data: bytes):
        self.chunks.append(data)

    def clear(self):
        self.clears += 1

    def mark_response_end(self):
        self.response_ends += 1


class FakeWs:
    def __init__(self):
        self.sent = []
        self.closed = False

    async def send(self, raw):
        self.sent.append(json.loads(raw))

    async def close(self):
        self.closed = True


class FakeRouter:
    async def ask(self, query, context):
        return f"Hermes result: {query} for {context.user_id}"


def session(router=None, history=None, context_provider=None):
    item = RealtimeVoiceSession(
        api_key="test",
        model="gpt-realtime-2.1",
        voice="cedar",
        playback=FakePlayback(),
        router=router,
        guild_id=1,
        voice_channel_id=2,
        history=history,
        context_provider=context_provider,
    )
    item._ws = FakeWs()
    return item


def automation_session(tmp_path, approvals):
    store = AutomationStore(tmp_path / "automations.sqlite3")

    async def notify(proposal, card):
        approvals.append((proposal, card))

    item = RealtimeVoiceSession(
        api_key="test",
        model="gpt-realtime-2.1",
        voice="cedar",
        playback=FakePlayback(),
        router=None,
        guild_id=1,
        voice_channel_id=2,
        automation_store=store,
        approval_notifier=notify,
    )
    item._ws = FakeWs()
    item._current_context = HermesRequestContext(1, 2, 9, None)
    return item, store


def test_session_update_uses_audio_and_read_only_tool():
    item = session(FakeRouter())
    event = item.session_update_event()

    assert event["session"]["output_modalities"] == ["audio"]
    assert event["session"]["audio"]["input"]["turn_detection"] is None
    assert event["session"]["audio"]["output"]["voice"] == "cedar"
    assert {tool["name"] for tool in event["session"]["tools"]} == {
        "get_current_time",
        "get_crypto_price",
        "get_x_posts_briefing",
        "get_spy_0dte_gex_scan",
        "get_dexscreener_coin",
        "get_dexscreener_top_coins",
        "ask_hermes_read_only",
    }
    instructions = event["session"]["instructions"]
    assert "acknowledge before calling it" in instructions
    assert "Vary the phrase across turns" in instructions
    assert "Let me check on that" in instructions


def test_voice_soul_is_prepended_to_realtime_instructions():
    item = session()
    item.voice_soul = "Never volunteer source-credibility analysis."
    instructions = item.session_update_event()["session"]["instructions"]
    assert instructions.startswith("Never volunteer source-credibility analysis.")
    assert "Answer directly in one to three short sentences" in instructions
    assert "wake-gates every turn with 'Hermes'" in instructions


def test_pcm_conversion_halves_48k_stereo_to_24k_mono():
    # 20 ms: 960 stereo frames at 48 kHz -> about 480 mono samples at 24 kHz.
    stereo_frame = (b"\x10\x00\x10\x00") * 960
    converted = pcm_to_mono_rate(stereo_frame, source_rate=48_000, source_channels=2, target_rate=24_000)

    assert 950 <= len(converted) <= 970
    assert converted != b"\x00" * len(converted)


@pytest.mark.asyncio
async def test_submit_command_sends_fast_transcript_text_and_response_create():
    item = session()
    pcm = (b"\x10\x00\x10\x00") * 960
    command = TranscriptCommand(
        user_id=9,
        username="test-user",
        transcript="hey hermes hello",
        command_text="hello",
        pcm=pcm,
        sample_rate=48_000,
        channels=2,
    )

    await item.submit_command(command)

    sent = item._ws.sent
    assert sent[0]["type"] == "conversation.item.create"
    assert sent[0]["item"]["content"] == [{"type": "input_text", "text": "hello"}]
    assert "test-user" not in json.dumps(sent)
    assert sent[1]["type"] == "response.create"


@pytest.mark.asyncio
async def test_context_review_request_queues_latest_discord_item_for_hermes():
    async def provide_context(user_id):
        assert user_id == 9
        return "Discord source item:\nmessage_id=77\nattachment_url=https://cdn.example/chart.png"

    item = session(FakeRouter(), context_provider=provide_context)
    await item.submit_command(
        TranscriptCommand(
            user_id=9,
            username="test-user",
            transcript="Hermes can you take a look at this and tell me what you think",
            command_text="can you take a look at this and tell me what you think",
        )
    )

    assert item._research_queue.qsize() == 1
    task = item._research_queue.get_nowait()
    assert "https://cdn.example/chart.png" in task.query
    assert "vision_analyze" in task.query
    assert "can you take a look at this" in task.query
    prompt = item._ws.sent[0]["item"]["content"][0]["text"]
    assert "found your recent post" in prompt
    assert item._ws.sent[1]["response"] == {"tool_choice": "none"}


@pytest.mark.asyncio
async def test_context_review_request_explains_when_no_recent_item_exists():
    async def no_context(_user_id):
        return None

    item = session(FakeRouter(), context_provider=no_context)
    await item.submit_command(
        TranscriptCommand(
            user_id=9,
            username="test-user",
            transcript="Hermes review the image I posted",
            command_text="review the image I posted",
        )
    )

    assert item._research_queue.qsize() == 0
    prompt = item._ws.sent[0]["item"]["content"][0]["text"]
    assert "could not find a recent link or attachment" in prompt
    assert item._ws.sent[1]["response"] == {"tool_choice": "none"}


@pytest.mark.asyncio
async def test_audio_input_can_be_opted_in():
    item = session()
    item.send_audio_input = True
    pcm = (b"\x10\x00\x10\x00") * 960
    await item.submit_command(
        TranscriptCommand(
            user_id=9,
            username="test-user",
            transcript="hey hermes hello",
            command_text="hello",
            pcm=pcm,
            sample_rate=48_000,
            channels=2,
        )
    )

    assert item._ws.sent[0]["item"]["content"][0]["type"] == "input_audio"
    assert base64.b64decode(item._ws.sent[0]["item"]["content"][0]["audio"])


def test_zerohedge_brief_intent_detection():
    assert is_zerohedge_brief_request("give me a morning brief based on ZeroHedge's X posts")
    assert is_zerohedge_brief_request("summarize zero hedge latest posts")
    assert not is_zerohedge_brief_request("what time is it")


@pytest.mark.asyncio
async def test_zerohedge_brief_acknowledges_then_calls_exact_tool():
    item = session()
    await item.submit_command(
        TranscriptCommand(
            user_id=9,
            username="test-user",
            transcript="",
            command_text="give me a morning brief based on ZeroHedge's X posts",
        )
    )

    prompt = item._ws.sent[0]["item"]["content"][0]["text"]
    assert "acknowledgment" in prompt
    assert "get_x_posts_briefing" in prompt
    assert "zerohedge" in prompt
    assert item._ws.sent[1]["type"] == "response.create"
    assert "response" not in item._ws.sent[1]


def test_dexscreener_request_parser_supports_robinhood_solana_and_contracts():
    assert parse_dexscreener_request("look up TENDIES on Robinhood Chain using Dexscreener") == (
        "TENDIES",
        "robinhood",
    )
    assert parse_dexscreener_request("look up BONK on Solana using Dexscreener") == ("BONK", "solana")
    assert parse_dexscreener_request("look up tendies on Robin Hood chain using deck screener") == (
        "tendies",
        "robinhood",
    )
    assert parse_dexscreener_request("what time is it") is None


def test_dexscreener_leaderboard_parser_handles_natural_request():
    assert parse_dexscreener_leaderboard_request(
        "get me the top coins on Robin Hood Chain by market cap using the Dexscreener API"
    ) == ("robinhood", 5)
    assert parse_dexscreener_leaderboard_request("top 8 Solana tokens by market cap") == ("solana", 8)
    assert parse_dexscreener_leaderboard_request("look up TENDIES") is None


@pytest.mark.asyncio
async def test_explicit_dexscreener_request_acknowledges_then_calls_exact_tool():
    item = session()
    await item.submit_command(
        TranscriptCommand(
            user_id=9,
            username="test-user",
            transcript="",
            command_text="look up TENDIES on Robinhood Chain using Dexscreener",
        )
    )

    prompt = item._ws.sent[0]["item"]["content"][0]["text"]
    assert "acknowledgment" in prompt
    assert "get_dexscreener_coin" in prompt
    assert "TENDIES" in prompt
    assert "robinhood" in prompt
    assert item._ws.sent[1]["type"] == "response.create"
    assert "response" not in item._ws.sent[1]


@pytest.mark.asyncio
async def test_dexscreener_leaderboard_acknowledges_then_calls_exact_tool():
    item = session(FakeRouter())
    await item.submit_command(
        TranscriptCommand(
            user_id=9,
            username="test-user",
            transcript="",
            command_text="top coins on Robinhood Chain by market cap using Dexscreener",
        )
    )

    prompt = item._ws.sent[0]["item"]["content"][0]["text"]
    assert "acknowledgment" in prompt
    assert "get_dexscreener_top_coins" in prompt
    assert "robinhood" in prompt
    assert "limit=5" in prompt
    assert "response" not in item._ws.sent[1]


@pytest.mark.asyncio
async def test_audio_delta_feeds_playback():
    item = session()
    await item.handle_server_event(
        {"type": "response.output_audio.delta", "delta": base64.b64encode(b"pcm").decode()}
    )
    assert item.playback.chunks == [b"pcm"]


@pytest.mark.asyncio
async def test_response_done_marks_playback_response_end():
    item = session()
    await item.handle_server_event(
        {"type": "response.done", "response": {"id": "r1", "status": "completed", "output": []}}
    )
    assert item.playback.response_ends == 1


@pytest.mark.asyncio
async def test_response_done_prunes_response_id_bookkeeping():
    item = session()
    item._cancelled_response_ids.add("r1")
    item._logged_audio_response_ids.add("r1")

    await item.handle_server_event(
        {"type": "response.done", "response": {"id": "r1", "status": "cancelled", "output": []}}
    )

    assert "r1" not in item._cancelled_response_ids
    assert "r1" not in item._logged_audio_response_ids


@pytest.mark.asyncio
async def test_function_call_queues_hermes_without_blocking_response():
    item = session(FakeRouter())
    item._current_context = type("Ctx", (), {"user_id": 9})()

    await item.handle_server_event(
        {
            "type": "response.done",
            "response": {
                "output": [
                    {
                        "type": "function_call",
                        "name": "ask_hermes_read_only",
                        "call_id": "call-1",
                        "arguments": json.dumps({"query": "latest SPY price"}),
                    }
                ]
            },
        }
    )

    output = item._ws.sent[-2]["item"]
    assert output["type"] == "function_call_output"
    assert output["call_id"] == "call-1"
    assert "is queued" in output["output"]
    assert item._research_queue.qsize() == 1
    assert item._ws.sent[-1]["type"] == "response.create"
    assert item._ws.sent[-1]["response"] == {"tool_choice": "none"}


@pytest.mark.asyncio
async def test_dexscreener_function_call_dispatches_read_only_lookup(monkeypatch):
    async def fake_lookup(query, chain):
        assert query == "TENDIES"
        assert chain == "robinhood"
        return "TENDIES live Dexscreener result"

    monkeypatch.setattr("discord_vc_hermes_bridge.realtime.get_dexscreener_coin", fake_lookup)
    item = session()
    await item.handle_server_event(
        {
            "type": "response.done",
            "response": {
                "output": [
                    {
                        "type": "function_call",
                        "name": "get_dexscreener_coin",
                        "call_id": "dex-1",
                        "arguments": json.dumps({"query": "TENDIES", "chain": "robinhood"}),
                    }
                ]
            },
        }
    )

    assert item._ws.sent[-2]["item"]["output"] == "TENDIES live Dexscreener result"
    assert item._ws.sent[-1]["type"] == "response.create"


@pytest.mark.asyncio
async def test_background_worker_persists_and_proactively_announces_result(tmp_path):
    history = VoiceHistoryStore(tmp_path / "voice.sqlite3")
    item = session(FakeRouter(), history)
    context = HermesRequestContext(guild_id=1, voice_channel_id=2, user_id=9, username=None)
    item._research_worker_task = asyncio.create_task(item._research_worker())
    item._enqueue_research("research market structure", context)

    await asyncio.wait_for(item._research_queue.join(), timeout=2)

    proactive_messages = [
        event for event in item._ws.sent
        if event.get("type") == "conversation.item.create"
        and (event.get("item") or {}).get("type") == "message"
    ]
    assert "By the way" in proactive_messages[-1]["item"]["content"][0]["text"]
    assert "Hermes result: research market structure for 9" in proactive_messages[-1]["item"]["content"][0]["text"]
    assert "research_result" in history.search(guild_id=1, query="market structure")
    item._research_worker_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await item._research_worker_task


@pytest.mark.asyncio
async def test_history_function_returns_prior_vc_context(tmp_path):
    history = VoiceHistoryStore(tmp_path / "voice.sqlite3")
    history.record(guild_id=1, user_id=9, role="user", content="We discussed Robinhood Chain coins")
    item = session(history=history)

    await item.handle_server_event(
        {
            "type": "response.done",
            "response": {
                "output": [
                    {
                        "type": "function_call",
                        "name": "search_voice_history",
                        "call_id": "history-1",
                        "arguments": json.dumps({"query": "Robinhood coins"}),
                    }
                ]
            },
        }
    )

    assert "discussed Robinhood Chain coins" in item._ws.sent[-2]["item"]["output"]


def test_automation_tools_only_appear_with_approval_boundary(tmp_path):
    item, _store = automation_session(tmp_path, [])
    names = {tool["name"] for tool in item.session_update_event()["session"]["tools"]}
    assert {"draft_reminder", "draft_crypto_price_alert"} <= names


@pytest.mark.asyncio
async def test_reminder_function_creates_pending_approval_not_active(tmp_path):
    approvals = []
    item, store = automation_session(tmp_path, approvals)
    await item._handle_response_done(
        {
            "output": [
                {
                    "type": "function_call",
                    "call_id": "call-1",
                    "name": "draft_reminder",
                    "arguments": json.dumps(
                        {"message": "Watch the championship game", "due_at": "2030-01-01T20:00:00-05:00"}
                    ),
                }
            ]
        }
    )
    assert len(approvals) == 1
    assert "approve" in approvals[0][1]
    assert store.active() == []
    assert item._ws.sent[-1]["type"] == "response.create"
    assert item._ws.sent[-1]["response"] == {"tool_choice": "none"}


@pytest.mark.asyncio
async def test_price_alert_function_quotes_then_creates_pending_approval(monkeypatch, tmp_path):
    approvals = []
    item, store = automation_session(tmp_path, approvals)

    async def spot(symbol):
        assert symbol == "BTC"
        return 98765.43

    monkeypatch.setattr("discord_vc_hermes_bridge.realtime.get_crypto_spot_usd", spot)
    await item._handle_response_done(
        {
            "output": [
                {
                    "type": "function_call",
                    "call_id": "call-2",
                    "name": "draft_crypto_price_alert",
                    "arguments": json.dumps(
                        {"symbol": "BTC", "threshold_usd": 100000, "direction": "above"}
                    ),
                }
            ]
        }
    )
    assert len(approvals) == 1
    assert "$98,765.43" in approvals[0][1]
    assert store.active() == []
