from datetime import datetime, timedelta, timezone

import pytest

from discord_vc_hermes_bridge.automation import AutomationRunner, AutomationStore


def test_proposal_requires_owning_user_approval(tmp_path):
    store = AutomationStore(tmp_path / "automation.sqlite3")
    proposal = store.create_proposal(
        kind="reminder",
        guild_id=1,
        user_id=2,
        payload={"message": "Watch the game", "due_at": "2030-01-01T20:00:00-05:00"},
    )

    with pytest.raises(PermissionError):
        store.approve(proposal.proposal_id, user_id=3)

    active = store.approve(proposal.proposal_id, user_id=2)
    assert active.kind == "reminder"
    assert store.get_proposal(proposal.proposal_id).status == "approved"


def test_denied_proposal_never_becomes_active(tmp_path):
    store = AutomationStore(tmp_path / "automation.sqlite3")
    proposal = store.create_proposal(
        kind="price_alert",
        guild_id=1,
        user_id=2,
        payload={"symbol": "BTC", "threshold_usd": 100000, "direction": "above"},
    )
    store.deny(proposal.proposal_id, user_id=2)
    assert store.get_proposal(proposal.proposal_id).status == "denied"
    assert store.active() == []


@pytest.mark.asyncio
async def test_due_reminder_delivers_once(tmp_path):
    store = AutomationStore(tmp_path / "automation.sqlite3")
    due = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    proposal = store.create_proposal(
        kind="reminder", guild_id=1, user_id=2, payload={"message": "Speech starts", "due_at": due}
    )
    active = store.approve(proposal.proposal_id, user_id=2)
    deliveries = []

    async def deliver(item, message):
        deliveries.append((item.automation_id, message))
        return True

    runner = AutomationRunner(store, deliver, poll_seconds=1)
    await runner.tick()
    await runner.tick()

    assert deliveries == [(active.automation_id, "Reminder: Speech starts")]
    assert store.active() == []


@pytest.mark.asyncio
async def test_price_alert_triggers_on_crossing(monkeypatch, tmp_path):
    store = AutomationStore(tmp_path / "automation.sqlite3")
    proposal = store.create_proposal(
        kind="price_alert",
        guild_id=1,
        user_id=2,
        payload={"symbol": "BTC", "threshold_usd": 100000, "direction": "above"},
    )
    store.approve(proposal.proposal_id, user_id=2)
    deliveries = []

    async def spot(symbol):
        assert symbol == "BTC"
        return 100001.0

    async def deliver(_item, message):
        deliveries.append(message)
        return True

    monkeypatch.setattr("discord_vc_hermes_bridge.automation.get_crypto_spot_usd", spot)
    await AutomationRunner(store, deliver).tick()

    assert len(deliveries) == 1
    assert "BTC is $100,001.00" in deliveries[0]
    assert store.active() == []
