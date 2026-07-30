from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import aiohttp

logger = logging.getLogger(__name__)
ET = ZoneInfo("America/New_York")


def _read_env_value(name: str) -> str:
    value = os.getenv(name, "").strip()
    if value:
        return value
    for path in (Path.home() / ".hermes/keys.env", Path.home() / "Desktop/keys/.env"):
        if not path.exists():
            continue
        for line in path.read_text(errors="ignore").splitlines():
            if line.lstrip().startswith("#") or "=" not in line:
                continue
            key, raw = line.split("=", 1)
            if key.strip() == name:
                return raw.strip().strip('"').strip("'")
    return ""


async def get_x_timeline_briefing(account: str = "zerohedge", limit: int = 8) -> str:
    """Fetch a read-only X user timeline and return compact source material for speech."""
    account = re.sub(r"[^A-Za-z0-9_]", "", account.lstrip("@"))[:30] or "zerohedge"
    limit = max(1, min(int(limit), 15))
    try:
        process = await asyncio.create_subprocess_exec(
            "x-cli",
            "-j",
            "user",
            "timeline",
            account,
            "--max",
            str(limit),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=20)
    except (OSError, asyncio.TimeoutError) as exc:
        logger.warning("x_timeline_failed account=%s error=%s", account, exc)
        return f"I could not retrieve @{account}'s X timeline right now."
    if process.returncode != 0:
        logger.warning(
            "x_timeline_failed account=%s returncode=%s stderr=%s",
            account,
            process.returncode,
            stderr.decode(errors="ignore")[-300:],
        )
        return f"I could not retrieve @{account}'s X timeline right now."
    try:
        posts = json.loads(stdout.decode(errors="ignore"))
    except json.JSONDecodeError:
        return f"I retrieved @{account}'s timeline but could not parse it."
    if not isinstance(posts, list) or not posts:
        return f"No recent posts were returned for @{account}."

    lines = [
        f"Latest {len(posts)} posts from @{account}. Summarize the main developments, rank market relevance, "
        "and distinguish the account's framing from independently confirmed facts."
    ]
    for post in posts:
        if not isinstance(post, dict):
            continue
        text = re.sub(r"\s+", " ", str(post.get("text") or "")).strip()
        if not text:
            continue
        metrics = post.get("public_metrics") or {}
        created = str(post.get("created_at") or "time unavailable")
        likes = metrics.get("like_count", 0)
        reposts = metrics.get("retweet_count", 0)
        lines.append(f"- {created} | likes {likes}, reposts {reposts} | {text[:700]}")
    return "\n".join(lines)[:10_000]


def _compact_usd(value: object) -> str:
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return "unavailable"
    absolute = abs(amount)
    if absolute >= 1_000_000_000:
        return f"${amount / 1_000_000_000:.2f}B"
    if absolute >= 1_000_000:
        return f"${amount / 1_000_000:.2f}M"
    if absolute >= 1_000:
        return f"${amount / 1_000:.1f}K"
    if absolute >= 1:
        return f"${amount:,.4f}"
    return f"${amount:.8f}"


async def get_dexscreener_coin(query: str, chain: str = "") -> str:
    """Resolve and summarize a Dexscreener coin on Robinhood Chain or Solana."""
    query = re.sub(r"\s+", " ", str(query or "")).strip()[:160]
    if not query:
        return "Provide a coin name, ticker, or token contract."
    normalized_chain = re.sub(r"[^a-z0-9]", "", str(chain or "").lower())
    chain_aliases = {
        "robinhood": "robinhood",
        "robinhoodchain": "robinhood",
        "rhc": "robinhood",
        "sol": "solana",
        "solana": "solana",
    }
    chain_id = chain_aliases.get(normalized_chain, "")
    if normalized_chain and not chain_id:
        return "Dexscreener voice lookup currently supports Robinhood Chain or Solana."
    if chain_id == "robinhood" and query.lower().lstrip("$") == "tendies":
        query = "0x45242320DBB855EeA8Fd36804C6487E10E97FCF9"

    is_evm_address = bool(re.fullmatch(r"0x[a-fA-F0-9]{40}", query))
    is_solana_address = bool(re.fullmatch(r"[1-9A-HJ-NP-Za-km-z]{32,44}", query))
    if not chain_id and is_evm_address:
        chain_id = "robinhood"
    elif not chain_id and is_solana_address:
        chain_id = "solana"

    if (is_evm_address or is_solana_address) and chain_id:
        url = f"https://api.dexscreener.com/token-pairs/v1/{chain_id}/{query}"
    else:
        url = "https://api.dexscreener.com/latest/dex/search"

    timeout = aiohttp.ClientTimeout(total=12)
    try:
        async with aiohttp.ClientSession(
            timeout=timeout,
            headers={"User-Agent": "Hermes-VC-Buddy/1.0"},
        ) as client:
            params = None if "/token-pairs/" in url else {"q": query}
            async with client.get(url, params=params) as response:
                response.raise_for_status()
                payload = await response.json()
    except Exception as exc:
        logger.warning("dexscreener_lookup_failed chain=%s query_chars=%s error=%s", chain_id, len(query), exc)
        return "The Dexscreener request failed."

    pairs = payload if isinstance(payload, list) else payload.get("pairs") or []
    pairs = [pair for pair in pairs if isinstance(pair, dict)]
    if chain_id:
        pairs = [pair for pair in pairs if str(pair.get("chainId") or "").lower() == chain_id]
    else:
        supported = {"robinhood", "solana"}
        pairs = [pair for pair in pairs if str(pair.get("chainId") or "").lower() in supported]
    if not pairs:
        target = f" on {chain_id}" if chain_id else " on Robinhood Chain or Solana"
        return f"Dexscreener returned no matching pairs for {query}{target}. Try the exact token contract."

    groups: dict[tuple[str, str], list[dict]] = defaultdict(list)
    query_lower = query.lower()
    for pair in pairs:
        base = pair.get("baseToken") or {}
        quote = pair.get("quoteToken") or {}
        target = base
        if query_lower in {str(quote.get("address") or "").lower(), str(quote.get("symbol") or "").lower()}:
            target = quote
        address = str(target.get("address") or "").strip()
        pair_chain = str(pair.get("chainId") or "").lower()
        if address and pair_chain:
            groups[(pair_chain, address)].append(pair)
    if not groups:
        return f"Dexscreener found pairs for {query}, but none had a usable token contract."

    def liquidity(pair: dict) -> float:
        try:
            return float((pair.get("liquidity") or {}).get("usd") or 0)
        except (TypeError, ValueError):
            return 0.0

    def volume_24h(pair: dict) -> float:
        try:
            return float((pair.get("volume") or {}).get("h24") or 0)
        except (TypeError, ValueError):
            return 0.0

    ranked = sorted(
        groups.items(),
        key=lambda item: (sum(volume_24h(pair) for pair in item[1]), sum(liquidity(pair) for pair in item[1])),
        reverse=True,
    )[:3]
    lines = [f"Dexscreener matches for {query}; use the deepest pool as the primary reference."]
    for index, ((pair_chain, token_address), token_pairs) in enumerate(ranked, 1):
        primary = max(token_pairs, key=liquidity)
        base = primary.get("baseToken") or {}
        quote = primary.get("quoteToken") or {}
        target = base if str(base.get("address") or "").lower() == token_address.lower() else quote
        symbol = str(target.get("symbol") or "unknown")
        name = str(target.get("name") or symbol)
        price = _compact_usd(primary.get("priceUsd"))
        market_cap = _compact_usd(primary.get("marketCap"))
        fdv = _compact_usd(primary.get("fdv"))
        total_liquidity = sum(liquidity(pair) for pair in token_pairs)
        total_volume = sum(volume_24h(pair) for pair in token_pairs)
        price_change = (primary.get("priceChange") or {}).get("h24")
        txns = (primary.get("txns") or {}).get("h24") or {}
        lines.append(
            f"{index}. {name} ({symbol}) on {pair_chain}; contract {token_address}; price {price}; "
            f"market cap {market_cap}; FDV {fdv}; aggregate liquidity {_compact_usd(total_liquidity)}; "
            f"24-hour volume {_compact_usd(total_volume)}; 24-hour change {price_change if price_change is not None else 'unavailable'}%; "
            f"buys {txns.get('buys', 'unavailable')}, sells {txns.get('sells', 'unavailable')}; "
            f"deepest pair {primary.get('pairAddress')}; {primary.get('url')}"
        )
    return "\n".join(lines)[:9_000]


async def get_dexscreener_top_coins(chain: str = "robinhood", limit: int = 5) -> str:
    """Rank currently discoverable Dexscreener chain tokens by reported market cap.

    Dexscreener's public API has no complete chain-wide leaderboard endpoint, so
    candidates come from its latest token profiles and top boosts, then all
    candidate pairs are fetched in one documented tokens/v1 request.
    """
    normalized_chain = re.sub(r"[^a-z0-9]", "", str(chain or "").lower())
    chain_id = {
        "robinhood": "robinhood",
        "robinhoodchain": "robinhood",
        "rhc": "robinhood",
        "sol": "solana",
        "solana": "solana",
    }.get(normalized_chain, "")
    if not chain_id:
        return "Dexscreener leaderboard lookup currently supports Robinhood Chain or Solana."
    limit = max(1, min(int(limit), 10))
    timeout = aiohttp.ClientTimeout(total=15)
    headers = {"User-Agent": "Hermes-VC-Buddy/1.0"}
    try:
        async with aiohttp.ClientSession(timeout=timeout, headers=headers) as client:
            async def fetch_list(url: str) -> list[dict]:
                async with client.get(url) as response:
                    response.raise_for_status()
                    payload = await response.json()
                return [row for row in payload if isinstance(row, dict)] if isinstance(payload, list) else []

            profiles, boosts = await asyncio.gather(
                fetch_list("https://api.dexscreener.com/token-profiles/latest/v1"),
                fetch_list("https://api.dexscreener.com/token-boosts/top/v1"),
            )
            addresses = []
            for row in [*profiles, *boosts]:
                if str(row.get("chainId") or "").lower() != chain_id:
                    continue
                address = str(row.get("tokenAddress") or "").strip()
                if address and address not in addresses:
                    addresses.append(address)
            if chain_id == "robinhood":
                canonical = "0x45242320DBB855EeA8Fd36804C6487E10E97FCF9"
                if canonical not in addresses:
                    addresses.append(canonical)
            addresses = addresses[:30]
            if not addresses:
                return f"Dexscreener returned no current token-profile candidates for {chain_id}."
            tokens_url = f"https://api.dexscreener.com/tokens/v1/{chain_id}/{','.join(addresses)}"
            async with client.get(tokens_url) as response:
                response.raise_for_status()
                payload = await response.json()
    except Exception as exc:
        logger.warning("dexscreener_leaderboard_failed chain=%s error=%s", chain_id, exc)
        return "The Dexscreener leaderboard request failed."

    pairs = [row for row in payload if isinstance(row, dict)] if isinstance(payload, list) else []
    candidates = {address.lower() for address in addresses}
    groups: dict[str, list[dict]] = defaultdict(list)
    for pair in pairs:
        base = pair.get("baseToken") or {}
        quote = pair.get("quoteToken") or {}
        for token in (base, quote):
            address = str(token.get("address") or "").lower()
            if address in candidates:
                groups[address].append(pair)
                break

    def number(value: object) -> float:
        try:
            return float(value or 0)
        except (TypeError, ValueError):
            return 0.0

    rows = []
    for address, token_pairs in groups.items():
        primary = max(token_pairs, key=lambda pair: number((pair.get("liquidity") or {}).get("usd")))
        base = primary.get("baseToken") or {}
        quote = primary.get("quoteToken") or {}
        token = base if str(base.get("address") or "").lower() == address else quote
        market_cap = max(number(pair.get("marketCap")) for pair in token_pairs)
        fdv = max(number(pair.get("fdv")) for pair in token_pairs)
        liquidity = sum(number((pair.get("liquidity") or {}).get("usd")) for pair in token_pairs)
        volume = sum(number((pair.get("volume") or {}).get("h24")) for pair in token_pairs)
        if market_cap <= 0 and fdv <= 0:
            continue
        rows.append(
            {
                "address": address,
                "symbol": str(token.get("symbol") or "unknown"),
                "name": str(token.get("name") or token.get("symbol") or "unknown"),
                "market_cap": market_cap,
                "fdv": fdv,
                "liquidity": liquidity,
                "volume": volume,
                "price": primary.get("priceUsd"),
            }
        )
    rows.sort(key=lambda row: (row["market_cap"], row["fdv"], row["liquidity"]), reverse=True)
    rows = rows[:limit]
    if not rows:
        return f"Dexscreener returned candidates for {chain_id}, but none had usable market-cap data."

    lines = [
        f"Top {len(rows)} currently discoverable {chain_id} tokens by Dexscreener-reported market cap. "
        "This candidate set comes from Dexscreener latest profiles and top boosts, not a complete chain-wide listing."
    ]
    for index, row in enumerate(rows, 1):
        lines.append(
            f"{index}. {row['name']} ({row['symbol']}): market cap {_compact_usd(row['market_cap'])}; "
            f"price {_compact_usd(row['price'])}; liquidity {_compact_usd(row['liquidity'])}; "
            f"24-hour volume {_compact_usd(row['volume'])}; contract {row['address']}."
        )
    return "\n".join(lines)[:9_000]


def _market_timestamp(value: object) -> datetime | None:
    """Normalize provider epoch timestamps expressed in seconds through nanoseconds."""
    try:
        raw = float(value)
    except (TypeError, ValueError):
        return None
    if raw <= 0:
        return None
    if raw > 1e17:
        raw /= 1_000_000_000
    elif raw > 1e14:
        raw /= 1_000_000
    elif raw > 1e11:
        raw /= 1_000
    try:
        return datetime.fromtimestamp(raw, ET)
    except (OverflowError, OSError, ValueError):
        return None


def _build_spy_0dte_gex_card(
    rows: list[dict],
    *,
    spot: float,
    low: int,
    high: int,
    spot_source: str,
) -> str:
    """Build a plan-aware GEX card from Advanced or Starter snapshot shapes."""
    strikes: dict[float, dict[str, float]] = defaultdict(
        lambda: {"call": 0.0, "put": 0.0, "net": 0.0, "call_oi": 0.0, "put_oi": 0.0}
    )
    usable = 0
    quote_or_trade_times: list[datetime] = []
    snapshot_times: list[datetime] = []
    quote_rows = 0
    trade_rows = 0
    for row in rows:
        details = row.get("details") or {}
        greeks = row.get("greeks") or {}
        quote = row.get("last_quote") or {}
        trade = row.get("last_trade") or {}
        underlying = row.get("underlying_asset") or {}
        day = row.get("day") or {}
        if quote:
            quote_rows += 1
        if trade:
            trade_rows += 1
        for value in (quote.get("last_updated"), quote.get("sip_timestamp"), trade.get("sip_timestamp")):
            parsed = _market_timestamp(value)
            if parsed is not None:
                quote_or_trade_times.append(parsed)
        for value in (underlying.get("last_updated"), day.get("last_updated")):
            parsed = _market_timestamp(value)
            if parsed is not None:
                snapshot_times.append(parsed)
        try:
            strike = float(details.get("strike_price"))
            gamma = float(greeks.get("gamma"))
            oi = int(row.get("open_interest"))
        except (TypeError, ValueError):
            continue
        contract_type = details.get("contract_type")
        if gamma <= 0 or oi < 0 or contract_type not in {"call", "put"}:
            continue
        sign = 1.0 if contract_type == "call" else -1.0
        gex = sign * gamma * oi * 100 * spot * spot * 0.01
        bucket = strikes[strike]
        bucket[contract_type] += gex
        bucket["net"] += gex
        bucket[f"{contract_type}_oi"] += oi
        usable += 1

    if usable == 0:
        return (
            f"SPY is {spot:.2f}, but Massive returned no usable gamma values for today's expired or closed "
            f"zero-DTE chain. Run the scan during market hours. The sampled strike window was {low} to {high}."
        )

    ordered = sorted(strikes.items())
    net = sum(bucket["net"] for _, bucket in ordered)
    call_wall, call_data = max(ordered, key=lambda item: item[1]["call"])
    put_wall, put_data = min(ordered, key=lambda item: item[1]["put"])
    positive = sorted(ordered, key=lambda item: item[1]["net"], reverse=True)[:2]
    negative = sorted(ordered, key=lambda item: item[1]["net"])[:2]
    regime = "positive and more pinning" if net > 0 else "negative and more movement-amplifying"

    def money(value: float) -> str:
        return f"${value / 1_000_000:,.1f} million"

    if quote_or_trade_times and quote_rows and trade_rows:
        freshness = max(quote_or_trade_times).strftime("%I:%M:%S %p ET")
        recency = f"Latest option quote or trade timestamp {freshness}."
        coverage = "Quote and trade fields are present, but this remains a sampled read-only map."
    else:
        freshness = max(snapshot_times).strftime("%I:%M:%S %p ET") if snapshot_times else "unavailable"
        recency = (
            f"Latest available snapshot-field timestamp {freshness}; treat the options chain as up to "
            "15 minutes delayed."
        )
        coverage = (
            "Option quote and trade fields are unavailable, so this is a Starter-compatible map only; "
            "it does not include contract tape, bid-ask spreads, or a live premium read."
        )

    pos_text = ", ".join(f"{strike:g} at {money(data['net'])}" for strike, data in positive)
    neg_text = ", ".join(f"{strike:g} at {money(data['net'])}" for strike, data in negative)
    return (
        f"SPY zero-DTE sampled GEX map. Spot {spot:.2f} from {spot_source}. {recency} "
        f"Across {usable} usable contracts from strikes {low} to {high}, net sampled GEX is {money(net)}, "
        f"which is {regime}. The largest call wall is {call_wall:g} at {money(call_data['call'])}; "
        f"the largest put wall is {put_wall:g} at {money(put_data['put'])}. "
        f"Strongest positive strikes: {pos_text}. Strongest negative strikes: {neg_text}. {coverage} "
        "This is not total-chain GEX or a true repriced gamma flip; OI is daily and the data does not "
        "reveal trade aggressor side. Verify live option prices in the broker before acting."
    )


async def get_spy_0dte_gex_scan() -> str:
    """Return a Starter-compatible sampled SPY 0DTE GEX map from Massive snapshots."""
    api_key = _read_env_value("MASSIVE_API_KEY")
    if not api_key:
        return "The Massive API key is unavailable, so I cannot run the SPY zero-DTE GEX scan."

    now = datetime.now(ET)
    expiration = now.date().isoformat()
    base_url = "https://api.massive.com/v3/snapshot/options/SPY"
    timeout = aiohttp.ClientTimeout(total=20)

    async def fetch(client: aiohttp.ClientSession, params: dict[str, object]) -> dict:
        query = {**params, "apiKey": api_key}
        async with client.get(base_url, params=query) as response:
            response.raise_for_status()
            return await response.json()

    try:
        async with aiohttp.ClientSession(
            timeout=timeout,
            headers={"User-Agent": "Hermes-VC-Buddy/1.0"},
        ) as client:
            first = await fetch(client, {"expiration_date": expiration, "limit": 1})
            first_rows = first.get("results") or []
            if not first_rows:
                return f"Massive returned no SPY options expiring today, {expiration}; a zero-DTE scan is unavailable."
            massive_spot = float((first_rows[0].get("underlying_asset") or {}).get("price") or 0)
            if massive_spot <= 0:
                return "Massive returned the SPY chain without a usable underlying price."
            spot = massive_spot
            spot_source = "the Massive options snapshot"
            financial_datasets_key = _read_env_value("FINANCIAL_DATASETS_KEY")
            if financial_datasets_key:
                try:
                    async with client.get(
                        "https://api.financialdatasets.ai/prices/snapshot",
                        params={"ticker": "SPY"},
                        headers={"X-API-KEY": financial_datasets_key},
                    ) as response:
                        response.raise_for_status()
                        equity_payload = await response.json()
                    equity_snapshot = equity_payload.get("snapshot") or {}
                    current_spot = float(equity_snapshot.get("price") or 0)
                    if current_spot > 0:
                        spot = current_spot
                        spot_source = "the Financial Datasets equity snapshot"
                except Exception as exc:
                    logger.warning("spy_equity_spot_lookup_failed error=%s", exc)
            low = math.floor(spot - 15)
            high = math.ceil(spot + 15)
            payload = await fetch(
                client,
                {
                    "expiration_date": expiration,
                    "strike_price.gte": low,
                    "strike_price.lte": high,
                    "limit": 250,
                },
            )
            rows = list(payload.get("results") or [])
            next_url = payload.get("next_url")
            while next_url and len(rows) < 1000:
                separator = "&" if "?" in next_url else "?"
                url = next_url if "apiKey=" in next_url else f"{next_url}{separator}apiKey={api_key}"
                async with client.get(url) as response:
                    response.raise_for_status()
                    page = await response.json()
                rows.extend(page.get("results") or [])
                next_url = page.get("next_url")
    except Exception as exc:
        logger.warning("spy_gex_lookup_failed error=%s", exc)
        return "The Massive SPY options request failed, so I cannot provide a live GEX scan right now."

    return _build_spy_0dte_gex_card(
        rows,
        spot=spot,
        low=low,
        high=high,
        spot_source=spot_source,
    )
