from datetime import datetime
from zoneinfo import ZoneInfo

from discord_vc_hermes_bridge.market_tools import _build_spy_0dte_gex_card, _market_timestamp


def _row(strike, contract_type, gamma, oi, *, quote=None, trade=None, timestamp=1_784_000_000_000_000_000):
    return {
        "details": {"strike_price": strike, "contract_type": contract_type},
        "greeks": {"gamma": gamma},
        "open_interest": oi,
        "underlying_asset": {"last_updated": timestamp},
        "day": {"last_updated": timestamp},
        **({"last_quote": quote} if quote is not None else {}),
        **({"last_trade": trade} if trade is not None else {}),
    }


def test_market_timestamp_accepts_seconds_milliseconds_microseconds_and_nanoseconds():
    expected = datetime.fromtimestamp(1_784_000_000, ZoneInfo("America/New_York"))
    assert _market_timestamp(1_784_000_000) == expected
    assert _market_timestamp(1_784_000_000_000) == expected
    assert _market_timestamp(1_784_000_000_000_000) == expected
    assert _market_timestamp(1_784_000_000_000_000_000) == expected


def test_starter_shape_builds_delayed_map_without_quote_or_trade_fields():
    rows = [
        _row(699, "put", 0.02, 100),
        _row(700, "call", 0.03, 200),
    ]

    card = _build_spy_0dte_gex_card(
        rows,
        spot=700.0,
        low=685,
        high=715,
        spot_source="the Financial Datasets equity snapshot",
    )

    assert "Starter-compatible map only" in card
    assert "up to 15 minutes delayed" in card
    assert "does not include contract tape, bid-ask spreads, or a live premium read" in card
    assert "Spot 700.00 from the Financial Datasets equity snapshot" in card
    assert "largest call wall is 700" in card
    assert "largest put wall is 699" in card
    assert "Verify live option prices in the broker before acting" in card


def test_advanced_shape_reports_quote_trade_timestamp_without_delayed_label():
    timestamp = 1_784_000_000_000_000_000
    rows = [
        _row(699, "put", 0.02, 100, quote={"last_updated": timestamp}, trade={"sip_timestamp": timestamp}),
        _row(700, "call", 0.03, 200, quote={"last_updated": timestamp}, trade={"sip_timestamp": timestamp}),
    ]

    card = _build_spy_0dte_gex_card(
        rows,
        spot=700.0,
        low=685,
        high=715,
        spot_source="the Financial Datasets equity snapshot",
    )

    assert "Latest option quote or trade timestamp" in card
    assert "Quote and trade fields are present" in card
    assert "up to 15 minutes delayed" not in card


def test_empty_gamma_fails_closed_without_substituting_another_expiry():
    card = _build_spy_0dte_gex_card(
        [_row(700, "call", None, 200)],
        spot=700.0,
        low=685,
        high=715,
        spot_source="the Massive options snapshot",
    )

    assert "no usable gamma values" in card
    assert "zero-DTE chain" in card