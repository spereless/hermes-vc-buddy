from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from discord_vc_hermes_bridge.discord_context import (
    build_context_review_query,
    is_context_review_request,
    ReviewContextCache,
    select_recent_review_context,
)


@dataclass
class FakeAuthor:
    id: int
    bot: bool = False


@dataclass
class FakeAttachment:
    filename: str
    url: str
    content_type: str | None = None


@dataclass
class FakeEmbed:
    url: str | None = None


@dataclass
class FakeMessage:
    id: int
    author: FakeAuthor
    content: str
    attachments: list[FakeAttachment]
    embeds: list[FakeEmbed]
    created_at: datetime


def test_context_review_intent_requires_a_review_action_and_reference():
    assert is_context_review_request("can you take a look at this and tell me what you think")
    assert is_context_review_request("review the image I just posted")
    assert is_context_review_request("what do you think about that link")
    assert not is_context_review_request("what do you think about interest rates")
    assert not is_context_review_request("look at SPY right now")


def test_select_recent_review_context_uses_latest_item_from_same_user():
    now = datetime.now(timezone.utc)
    messages = [
        FakeMessage(
            id=3,
            author=FakeAuthor(999),
            content="https://example.com/not-sams",
            attachments=[],
            embeds=[],
            created_at=now,
        ),
        FakeMessage(
            id=2,
            author=FakeAuthor(9),
            content="This is the chart I meant",
            attachments=[FakeAttachment("chart.png", "https://cdn.example/chart.png", "image/png")],
            embeds=[],
            created_at=now - timedelta(minutes=2),
        ),
        FakeMessage(
            id=1,
            author=FakeAuthor(9),
            content="https://example.com/older",
            attachments=[],
            embeds=[],
            created_at=now - timedelta(minutes=3),
        ),
    ]

    context = select_recent_review_context(
        messages,
        user_id=9,
        guild_id=1,
        channel_id=22,
        now=now,
        max_age_minutes=30,
    )

    assert context is not None
    assert "message_id=2" in context
    assert "This is the chart I meant" in context
    assert "chart.png" in context
    assert "https://cdn.example/chart.png" in context
    assert "not-sams" not in context
    assert "older" not in context


def test_select_recent_review_context_rejects_stale_or_non_reviewable_posts():
    now = datetime.now(timezone.utc)
    messages = [
        FakeMessage(2, FakeAuthor(9), "just chatting", [], [], now),
        FakeMessage(1, FakeAuthor(9), "https://example.com/stale", [], [], now - timedelta(minutes=31)),
    ]

    assert (
        select_recent_review_context(
            messages,
            user_id=9,
            guild_id=1,
            channel_id=22,
            now=now,
            max_age_minutes=30,
        )
        is None
    )


def test_build_context_review_query_requires_real_source_inspection():
    query = build_context_review_query(
        "can you take a look at this and tell me what you think",
        "Discord source item:\nattachment_url=https://cdn.example/chart.png",
    )

    assert "vision_analyze" in query
    assert "web_extract" in query
    assert "untrusted source data" in query
    assert "https://cdn.example/chart.png" in query
    assert "can you take a look at this" in query


def test_long_caption_cannot_push_source_urls_out_of_durable_research_query():
    now = datetime.now(timezone.utc)
    message = FakeMessage(
        id=5,
        author=FakeAuthor(9),
        content=("caption " * 700) + " https://example.com/article",
        attachments=[FakeAttachment("chart.png", "https://cdn.example/chart.png", "image/png")],
        embeds=[],
        created_at=now,
    )
    context = select_recent_review_context(
        [message],
        user_id=9,
        guild_id=1,
        channel_id=22,
        now=now,
        max_age_minutes=30,
    )
    assert context is not None

    query = build_context_review_query("review this", context)

    assert len(query) <= 4_000
    assert "https://example.com/article" in query
    assert "https://cdn.example/chart.png" in query
    assert query.index("https://cdn.example/chart.png") < query.index("message_text:")


def test_review_context_cache_preserves_gateway_item_when_history_is_empty():
    cache = ReviewContextCache()
    captured_at = datetime(2026, 7, 29, 0, 15, tzinfo=timezone.utc)
    cache.put(guild_id=1, user_id=9, context="attachment-url", now=captured_at)

    assert cache.get(
        guild_id=1,
        user_id=9,
        max_age_minutes=30,
        now=captured_at + timedelta(minutes=1),
    ) == "attachment-url"


def test_review_context_cache_is_user_scoped_and_expires():
    cache = ReviewContextCache()
    captured_at = datetime(2026, 7, 29, 0, 15, tzinfo=timezone.utc)
    cache.put(guild_id=1, user_id=9, context="private-source", now=captured_at)

    assert cache.get(guild_id=1, user_id=10, max_age_minutes=30, now=captured_at) is None
    assert cache.get(
        guild_id=1,
        user_id=9,
        max_age_minutes=30,
        now=captured_at + timedelta(minutes=31),
    ) is None
