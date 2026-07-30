from __future__ import annotations

import json
import asyncio
import re
import sqlite3
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Awaitable, Callable

import aiohttp


@dataclass(frozen=True)
class AutomationProposal:
    proposal_id: str
    kind: str
    guild_id: int
    user_id: int
    payload: dict
    status: str


@dataclass(frozen=True)
class ActiveAutomation:
    automation_id: str
    kind: str
    guild_id: int
    user_id: int
    payload: dict


class AutomationStore:
    """Durable approval boundary for reminders and one-shot price alerts."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path).expanduser()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        return connection

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat(timespec="seconds")

    def _initialize(self) -> None:
        with self._lock, self._connect() as connection:
            connection.executescript(
                """
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS automation_proposals (
                    proposal_id TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    guild_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    payload TEXT NOT NULL,
                    status TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS automations (
                    automation_id TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    guild_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    payload TEXT NOT NULL,
                    status TEXT NOT NULL,
                    triggered_at TEXT,
                    last_error TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_automations_status_kind
                    ON automations(status, kind);
                """
            )

    def create_proposal(self, *, kind: str, guild_id: int, user_id: int, payload: dict) -> AutomationProposal:
        if kind not in {"reminder", "price_alert"}:
            raise ValueError("Unsupported automation kind")
        proposal_id = uuid.uuid4().hex[:10]
        now = self._now()
        normalized = json.loads(json.dumps(payload))
        with self._lock, self._connect() as connection:
            connection.execute(
                "INSERT INTO automation_proposals VALUES(?,?,?,?,?,?,?,?)",
                (proposal_id, now, now, kind, guild_id, user_id, json.dumps(normalized), "pending"),
            )
        return AutomationProposal(proposal_id, kind, guild_id, user_id, normalized, "pending")

    def get_proposal(self, proposal_id: str) -> AutomationProposal | None:
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM automation_proposals WHERE proposal_id=?", (proposal_id,)
            ).fetchone()
        if row is None:
            return None
        return AutomationProposal(
            row["proposal_id"], row["kind"], row["guild_id"], row["user_id"], json.loads(row["payload"]), row["status"]
        )

    def approve(self, proposal_id: str, *, user_id: int) -> ActiveAutomation:
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM automation_proposals WHERE proposal_id=?", (proposal_id,)
            ).fetchone()
            if row is None:
                raise ValueError("Unknown proposal")
            if int(row["user_id"]) != int(user_id):
                raise PermissionError("Proposal belongs to another user")
            if row["status"] != "pending":
                raise ValueError(f"Proposal is already {row['status']}")
            automation_id = f"{row['kind'][:1]}-{uuid.uuid4().hex[:10]}"
            now = self._now()
            connection.execute(
                "UPDATE automation_proposals SET status='approved',updated_at=? WHERE proposal_id=?",
                (now, proposal_id),
            )
            connection.execute(
                "INSERT INTO automations(automation_id,created_at,updated_at,kind,guild_id,user_id,payload,status) VALUES(?,?,?,?,?,?,?,'active')",
                (automation_id, now, now, row["kind"], row["guild_id"], row["user_id"], row["payload"]),
            )
        return ActiveAutomation(automation_id, row["kind"], row["guild_id"], row["user_id"], json.loads(row["payload"]))

    def deny(self, proposal_id: str, *, user_id: int) -> None:
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT user_id,status FROM automation_proposals WHERE proposal_id=?", (proposal_id,)
            ).fetchone()
            if row is None:
                raise ValueError("Unknown proposal")
            if int(row["user_id"]) != int(user_id):
                raise PermissionError("Proposal belongs to another user")
            if row["status"] != "pending":
                raise ValueError(f"Proposal is already {row['status']}")
            connection.execute(
                "UPDATE automation_proposals SET status='denied',updated_at=? WHERE proposal_id=?",
                (self._now(), proposal_id),
            )

    def active(self, kind: str | None = None) -> list[ActiveAutomation]:
        sql = "SELECT * FROM automations WHERE status='active'"
        params: tuple = ()
        if kind:
            sql += " AND kind=?"
            params = (kind,)
        sql += " ORDER BY created_at"
        with self._lock, self._connect() as connection:
            rows = connection.execute(sql, params).fetchall()
        return [
            ActiveAutomation(row["automation_id"], row["kind"], row["guild_id"], row["user_id"], json.loads(row["payload"]))
            for row in rows
        ]

    def due_reminders(self, now: datetime | None = None) -> list[ActiveAutomation]:
        now = now or datetime.now(timezone.utc)
        due = []
        for item in self.active("reminder"):
            try:
                when = datetime.fromisoformat(str(item.payload["due_at"]).replace("Z", "+00:00"))
                if when.tzinfo is None:
                    continue
                if when.astimezone(timezone.utc) <= now.astimezone(timezone.utc):
                    due.append(item)
            except (KeyError, TypeError, ValueError):
                continue
        return due

    def mark_triggered(self, automation_id: str) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                "UPDATE automations SET status='triggered',triggered_at=?,updated_at=?,last_error='' WHERE automation_id=?",
                (self._now(), self._now(), automation_id),
            )

    def set_error(self, automation_id: str, error: str) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                "UPDATE automations SET last_error=?,updated_at=? WHERE automation_id=?",
                (re.sub(r"\s+", " ", error).strip()[:500], self._now(), automation_id),
            )


def parse_aware_datetime(value: str) -> datetime:
    parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("Time must include a timezone offset")
    return parsed


async def get_crypto_spot_usd(symbol: str) -> float:
    symbol = re.sub(r"[^A-Za-z0-9]", "", symbol).upper()[:12]
    if not symbol:
        raise ValueError("Missing cryptocurrency symbol")
    timeout = aiohttp.ClientTimeout(total=8)
    async with aiohttp.ClientSession(timeout=timeout) as client:
        async with client.get(f"https://api.coinbase.com/v2/prices/{symbol}-USD/spot") as response:
            response.raise_for_status()
            payload = await response.json()
    return float(payload["data"]["amount"])


DeliveryCallback = Callable[[ActiveAutomation, str], Awaitable[bool]]


class AutomationRunner:
    """Lightweight one-shot reminder and crypto threshold watchdog."""

    def __init__(self, store: AutomationStore, deliver: DeliveryCallback, *, poll_seconds: float = 10) -> None:
        self.store = store
        self.deliver = deliver
        self.poll_seconds = max(1.0, float(poll_seconds))
        self._closed = False

    async def run(self) -> None:
        while not self._closed:
            await self.tick()
            await asyncio.sleep(self.poll_seconds)

    def close(self) -> None:
        self._closed = True

    async def tick(self) -> None:
        for reminder in self.store.due_reminders():
            message = f"Reminder: {reminder.payload.get('message', 'Your scheduled event is due now.')}"
            await self._deliver_once(reminder, message)

        alerts = self.store.active("price_alert")
        by_symbol: dict[str, list[ActiveAutomation]] = {}
        for alert in alerts:
            symbol = str(alert.payload.get("symbol") or "").upper()
            if symbol:
                by_symbol.setdefault(symbol, []).append(alert)
        for symbol, symbol_alerts in by_symbol.items():
            try:
                price = await get_crypto_spot_usd(symbol)
            except Exception as exc:
                for alert in symbol_alerts:
                    self.store.set_error(alert.automation_id, str(exc))
                continue
            for alert in symbol_alerts:
                try:
                    threshold = float(alert.payload["threshold_usd"])
                    direction = str(alert.payload["direction"])
                except (KeyError, TypeError, ValueError):
                    self.store.set_error(alert.automation_id, "Invalid alert payload")
                    continue
                crossed = price >= threshold if direction == "above" else price <= threshold
                if crossed:
                    message = (
                        f"Price alert: {symbol} is ${price:,.2f}, which is {direction} your "
                        f"${threshold:,.2f} threshold. Source: Coinbase spot."
                    )
                    await self._deliver_once(alert, message)

    async def _deliver_once(self, automation: ActiveAutomation, message: str) -> None:
        try:
            delivered = await self.deliver(automation, message)
        except Exception as exc:
            self.store.set_error(automation.automation_id, str(exc))
            return
        if delivered:
            self.store.mark_triggered(automation.automation_id)
        else:
            self.store.set_error(automation.automation_id, "Delivery returned false")
