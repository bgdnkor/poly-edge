#!/usr/bin/env python3
"""poly-edge — Zero-dependency Polymarket Arbitrage, Spread & CLOB Imbalance CLI + MCP Server.

Uses public read-only Polymarket Gamma & CLOB APIs (0 API keys, 0 KYC, Python 3.10+ stdlib only).
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Any

__version__ = "1.2.0"

GAMMA_BASE = "https://gamma-api.polymarket.com"
CLOB_BASE = "https://clob.polymarket.com"
DATA_API_BASE = "https://data-api.polymarket.com/v2"
HYPERLIQUID_INFO_URL = "https://api.hyperliquid.xyz/info"
USER_AGENT = f"poly-edge/{__version__}"
_EVM_ADDR_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")


def _http_get_json(url: str, timeout: int = 15) -> Any:
    if not url.startswith("https://"):
        raise ValueError("Only https:// URLs are allowed")
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # nosec B310 - HTTPS API only
        return json.loads(resp.read().decode("utf-8"))


def _http_post_json(url: str, payload: dict[str, Any], timeout: int = 15) -> Any:
    if not url.startswith("https://"):
        raise ValueError("Only https:// URLs are allowed")
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"User-Agent": USER_AGENT, "Accept": "application/json", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # nosec B310 - HTTPS API only
        return json.loads(resp.read().decode("utf-8"))


def _parse_json_list(val: Any) -> list[Any]:
    if isinstance(val, list):
        return val
    if isinstance(val, str) and val.strip():
        try:
            parsed = json.loads(val)
            return parsed if isinstance(parsed, list) else []
        except json.JSONDecodeError:
            return []
    return []


def _to_float(val: Any, default: float = 0.0) -> float:
    try:
        return float(val) if val is not None and val != "" else default
    except (TypeError, ValueError):
        return default


def fetch_events(limit: int = 30, order: str = "volume24hr") -> list[dict[str, Any]]:
    params = urllib.parse.urlencode(
        {
            "active": "true",
            "closed": "false",
            "limit": str(max(1, min(limit, 50))),
            "order": order,
            "ascending": "false",
        }
    )
    data = _http_get_json(f"{GAMMA_BASE}/events?{params}")
    return data if isinstance(data, list) else []


def fetch_orderbook(token_id: str) -> dict[str, Any]:
    tid = urllib.parse.quote(token_id.strip(), safe="")
    data = _http_get_json(f"{CLOB_BASE}/book?token_id={tid}")
    return data if isinstance(data, dict) else {}


def fetch_event_by_slug(slug: str) -> dict[str, Any] | None:
    s = urllib.parse.quote(slug.strip(), safe="")
    data = _http_get_json(f"{GAMMA_BASE}/events?slug={s}")
    if isinstance(data, list) and data:
        return data[0]
    return None


def simulate_leg_fill(levels: list[tuple[float, float]], target_shares: float) -> dict[str, Any]:
    """Walk sorted orderbook levels [(price, size_shares), ...] to fill target_shares."""
    if target_shares <= 0:
        return {"filled_shares": 0.0, "total_usdc": 0.0, "vwap": 0.0, "exhausted": False, "levels_used": 0}
    remaining = float(target_shares)
    total_usdc = 0.0
    levels_used = 0
    for price, size in levels:
        if price <= 0 or size <= 0:
            continue
        take = min(remaining, size)
        total_usdc += take * price
        remaining -= take
        levels_used += 1
        if remaining <= 1e-9:
            remaining = 0.0
            break
    filled = float(target_shares) - remaining
    vwap = (total_usdc / filled) if filled > 0 else 0.0
    return {
        "filled_shares": round(filled, 4),
        "total_usdc": round(total_usdc, 4),
        "vwap": round(vwap, 6),
        "exhausted": remaining > 1e-6,
        "levels_used": levels_used,
    }


def verify_negrisk_execution(
    event: dict[str, Any],
    sizes: tuple[int, ...] = (100, 500, 1000),
    books_by_token: dict[str, dict[str, Any]] | None = None,
    max_workers: int = 8,
) -> dict[str, Any]:
    """Verify real CLOB orderbook executability for a negRisk multi-outcome basket.

    For BUY_ALL_YES (underpriced basket): walks `asks` on every active YES leg (payout = $1.00/share).
    For SELL_ALL_YES (overround mint-and-sell): walks `bids` on every active YES leg (mint cost = $1.00/share).
    """
    raw_markets = event.get("markets") or []
    active_legs = [m for m in raw_markets if m.get("active") and not m.get("closed")]
    legs_meta: list[dict[str, Any]] = []
    for m in active_legs:
        prices = _parse_json_list(m.get("outcomePrices"))
        tokens = _parse_json_list(m.get("clobTokenIds"))
        if not prices or not tokens:
            continue
        legs_meta.append(
            {
                "question": m.get("groupItemTitle") or m.get("question") or "",
                "yes_price": _to_float(prices[0]),
                "token_id": str(tokens[0]),
            }
        )

    if len(legs_meta) < 2:
        raise ValueError("Event has fewer than 2 active legs with CLOB token IDs")

    books: dict[str, dict[str, Any]] = {}
    if books_by_token is not None:
        books = books_by_token
    else:
        tids = [leg["token_id"] for leg in legs_meta]
        with ThreadPoolExecutor(max_workers=min(max_workers, max(1, len(tids)))) as pool:
            for tid, bk in zip(tids, pool.map(fetch_orderbook, tids)):
                books[tid] = bk

    parsed_legs: list[dict[str, Any]] = []
    mid_sum = 0.0
    best_ask_sum = 0.0
    best_bid_sum = 0.0
    missing_asks = 0
    missing_bids = 0

    for leg in legs_meta:
        bk = books.get(leg["token_id"]) or {}
        asks = sorted(
            [(_to_float(a.get("price")), _to_float(a.get("size"))) for a in (bk.get("asks") or [])],
            key=lambda x: x[0],
        )
        bids = sorted(
            [(_to_float(b.get("price")), _to_float(b.get("size"))) for b in (bk.get("bids") or [])],
            key=lambda x: x[0],
            reverse=True,
        )
        b_ask = asks[0][0] if asks else 0.0
        b_bid = bids[0][0] if bids else 0.0
        if b_ask <= 0:
            missing_asks += 1
        if b_bid <= 0:
            missing_bids += 1
        mid_sum += leg["yes_price"]
        best_ask_sum += b_ask
        best_bid_sum += b_bid
        parsed_legs.append(
            {
                "question": leg["question"],
                "token_id": leg["token_id"],
                "yes_price": leg["yes_price"],
                "best_ask": b_ask,
                "best_bid": b_bid,
                "asks": asks,
                "bids": bids,
                "ask_shares_total": sum(s for _, s in asks),
                "bid_shares_total": sum(s for _, s in bids),
            }
        )

    buy_edge_top = (1.0 - best_ask_sum) * 100.0 if missing_asks == 0 else -100.0
    sell_edge_top = (best_bid_sum - 1.0) * 100.0 if missing_bids == 0 else -100.0

    if buy_edge_top > 0 and buy_edge_top >= sell_edge_top:
        direction = "BUY_ALL_YES"
        side_key = "asks"
        total_key = "ask_shares_total"
    elif sell_edge_top > 0:
        direction = "SELL_ALL_YES"
        side_key = "bids"
        total_key = "bid_shares_total"
    else:
        direction = "BUY_ALL_YES" if mid_sum < 1.0 else "SELL_ALL_YES"
        side_key = "asks" if direction == "BUY_ALL_YES" else "bids"
        total_key = "ask_shares_total" if direction == "BUY_ALL_YES" else "bid_shares_total"

    def _eval_size(sh: float) -> dict[str, Any]:
        vwap_sum = 0.0
        exhausted = False
        bottleneck = ""
        min_avail = float("inf")
        for leg in parsed_legs:
            avail = leg[total_key]
            if avail < min_avail:
                min_avail = avail
                bottleneck = leg["question"]
            sim = simulate_leg_fill(leg[side_key], sh)
            if sim["exhausted"] or sim["filled_shares"] <= 0:
                exhausted = True
            vwap_sum += sim["vwap"]
        if direction == "BUY_ALL_YES":
            net_edge_pct = (1.0 - vwap_sum) * 100.0
            profit_usdc = (1.0 - vwap_sum) * sh
        else:
            net_edge_pct = (vwap_sum - 1.0) * 100.0
            profit_usdc = (vwap_sum - 1.0) * sh
        return {
            "shares": int(sh),
            "basket_vwap": round(vwap_sum, 4),
            "net_edge_pct": round(net_edge_pct, 2),
            "net_profit_usdc": round(profit_usdc, 2) if not exhausted else 0.0,
            "fillable": (not exhausted) and (net_edge_pct > 0),
            "exhausted": exhausted,
            "bottleneck_leg": bottleneck[:48],
            "bottleneck_shares": round(min_avail, 2) if min_avail != float("inf") else 0.0,
        }

    size_results = [_eval_size(float(sz)) for sz in sizes]

    # 1) Binary search breakeven shares (where average VWAP still has positive edge)
    # 2) Golden-section search on [1, breakeven] for true peak profit (marginal cost == $1.00)
    cap_shares = min((leg[total_key] for leg in parsed_legs), default=0.0)
    breakeven_shares = 0.0
    optimal_shares = 0.0
    max_profit_usdc = 0.0
    has_top_edge = (buy_edge_top > 0 and direction == "BUY_ALL_YES") or (sell_edge_top > 0 and direction == "SELL_ALL_YES")
    if has_top_edge and cap_shares >= 1.0:
        lo, hi = 1.0, min(cap_shares, 250000.0)
        for _ in range(20):
            mid_sh = (lo + hi) / 2.0
            ev_m = _eval_size(mid_sh)
            if ev_m["fillable"] and ev_m["net_edge_pct"] > 0:
                breakeven_shares = mid_sh
                lo = mid_sh
            else:
                hi = mid_sh
        if breakeven_shares >= 1.0:
            a, b = 1.0, breakeven_shares
            phi = 0.6180339887498949
            c = b - phi * (b - a)
            d = a + phi * (b - a)
            fc = _eval_size(c)["net_profit_usdc"]
            fd = _eval_size(d)["net_profit_usdc"]
            for _ in range(22):
                if fc < fd:
                    a = c
                    c = d
                    fc = fd
                    d = a + phi * (b - a)
                    fd = _eval_size(d)["net_profit_usdc"]
                else:
                    b = d
                    d = c
                    fd = fc
                    c = b - phi * (b - a)
                    fc = _eval_size(c)["net_profit_usdc"]
            best_sh = (a + b) / 2.0
            best_ev = _eval_size(best_sh)
            optimal_shares = best_sh
            max_profit_usdc = best_ev["net_profit_usdc"]

    mid_edge_pct = (1.0 - mid_sum) * 100.0
    verdict = "EXECUTABLE" if optimal_shares >= 10.0 and max_profit_usdc >= 1.0 else "PHANTOM_ILLIQUID"

    return {
        "slug": event.get("slug", ""),
        "title": event.get("title", ""),
        "url": f"https://polymarket.com/event/{event.get('slug', '')}",
        "legs": len(parsed_legs),
        "direction": direction,
        "verdict": verdict,
        "mid_sum": round(mid_sum, 4),
        "mid_edge_pct": round(mid_edge_pct, 2),
        "best_ask_sum": round(best_ask_sum, 4) if missing_asks == 0 else None,
        "best_bid_sum": round(best_bid_sum, 4) if missing_bids == 0 else None,
        "top_of_book_edge_pct": round(buy_edge_top if direction == "BUY_ALL_YES" else sell_edge_top, 2),
        "optimal_shares": round(optimal_shares, 1),
        "breakeven_shares": round(breakeven_shares, 1),
        "max_profit_usdc": round(max_profit_usdc, 2),
        "sizes": size_results,
    }


def analyze_negrisk_arb(events: list[dict[str, Any]], min_edge_pct: float = 0.5, min_vol: float = 5000.0) -> list[dict[str, Any]]:
    """Find mutually exclusive (negRisk) multi-outcome events where sum(Yes) deviates from 1.00."""
    results: list[dict[str, Any]] = []
    for ev in events:
        if not ev.get("negRisk"):
            continue
        vol24 = _to_float(ev.get("volume24hr"))
        if vol24 < min_vol:
            continue
        raw_markets = ev.get("markets") or []
        active_legs = [m for m in raw_markets if m.get("active") and not m.get("closed")]
        if len(active_legs) < 3:
            continue

        yes_sum = 0.0
        ask_sum = 0.0
        has_asks = True
        legs_summary: list[dict[str, Any]] = []
        for m in active_legs:
            prices = _parse_json_list(m.get("outcomePrices"))
            if not prices:
                continue
            yes_p = _to_float(prices[0])
            best_ask = _to_float(m.get("bestAsk"), yes_p)
            if best_ask <= 0:
                has_asks = False
            yes_sum += yes_p
            ask_sum += best_ask
            legs_summary.append(
                {
                    "question": m.get("groupItemTitle") or m.get("question") or "",
                    "yes_price": round(yes_p, 4),
                    "best_ask": round(best_ask, 4),
                    "spread": round(_to_float(m.get("spread")), 4),
                }
            )

        if len(legs_summary) < 3:
            continue

        edge_pct = (1.0 - yes_sum) * 100.0
        if abs(edge_pct) < min_edge_pct:
            continue

        signal = "UNDERPRICED_BASKET" if yes_sum < 1.0 else "OVERROUND_SHORT"
        legs_summary.sort(key=lambda x: x["yes_price"], reverse=True)
        results.append(
            {
                "event_id": str(ev.get("id", "")),
                "slug": ev.get("slug", ""),
                "url": f"https://polymarket.com/event/{ev.get('slug', '')}",
                "title": ev.get("title", ""),
                "legs": len(legs_summary),
                "sum_yes": round(yes_sum, 4),
                "sum_ask": round(ask_sum, 4) if has_asks else None,
                "edge_pct": round(edge_pct, 2),
                "abs_edge_pct": round(abs(edge_pct), 2),
                "signal": signal,
                "volume_24h": round(vol24, 2),
                "liquidity": round(_to_float(ev.get("liquidity")), 2),
                "top_legs": legs_summary[:5],
            }
        )

    results.sort(key=lambda r: (r["abs_edge_pct"], r["volume_24h"]), reverse=True)
    return results


def analyze_wide_spreads(
    events: list[dict[str, Any]],
    min_spread: float = 0.02,
    min_vol: float = 10000.0,
    min_price: float = 0.05,
    max_price: float = 0.95,
) -> list[dict[str, Any]]:
    """Find active, liquid markets with wide bid-ask spreads suitable for limit-order / MM strategies."""
    opps: list[dict[str, Any]] = []
    for ev in events:
        slug = ev.get("slug", "")
        for m in ev.get("markets") or []:
            if not m.get("active") or m.get("closed"):
                continue
            vol24 = _to_float(m.get("volume24hr"))
            if vol24 < min_vol:
                continue
            prices = _parse_json_list(m.get("outcomePrices"))
            if not prices:
                continue
            yes_p = _to_float(prices[0])
            if not (min_price <= yes_p <= max_price):
                continue
            best_bid = _to_float(m.get("bestBid"))
            best_ask = _to_float(m.get("bestAsk"))
            spread = _to_float(m.get("spread"), max(0.0, best_ask - best_bid))
            if spread < min_spread:
                continue
            tokens = _parse_json_list(m.get("clobTokenIds"))
            opps.append(
                {
                    "question": m.get("question") or ev.get("title") or "",
                    "slug": slug,
                    "url": f"https://polymarket.com/event/{slug}",
                    "yes_price": round(yes_p, 4),
                    "best_bid": round(best_bid, 4),
                    "best_ask": round(best_ask, 4),
                    "spread": round(spread, 4),
                    "spread_bps": int(round(spread * 10000)),
                    "volume_24h": round(vol24, 2),
                    "liquidity": round(_to_float(m.get("liquidity")), 2),
                    "change_24h": round(_to_float(m.get("oneDayPriceChange")), 4),
                    "yes_token_id": str(tokens[0]) if tokens else "",
                }
            )
    opps.sort(key=lambda x: (x["spread"], x["volume_24h"]), reverse=True)
    return opps


def analyze_top_markets(
    events: list[dict[str, Any]],
    search: str = "",
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Extract top active binary/event markets with optional substring search."""
    q = search.strip().lower()
    rows: list[dict[str, Any]] = []
    for ev in events:
        title = str(ev.get("title") or "")
        slug = str(ev.get("slug") or "")
        for m in ev.get("markets") or []:
            if not m.get("active") or m.get("closed"):
                continue
            question = str(m.get("question") or title)
            if q and q not in question.lower() and q not in title.lower():
                continue
            prices = _parse_json_list(m.get("outcomePrices"))
            if not prices:
                continue
            yes_p = _to_float(prices[0])
            tokens = _parse_json_list(m.get("clobTokenIds"))
            rows.append(
                {
                    "question": question,
                    "event_title": title,
                    "url": f"https://polymarket.com/event/{slug}",
                    "yes_price": round(yes_p, 4),
                    "no_price": round(_to_float(prices[1], max(0.0, 1.0 - yes_p)), 4) if len(prices) > 1 else round(max(0.0, 1.0 - yes_p), 4),
                    "spread": round(_to_float(m.get("spread")), 4),
                    "volume_24h": round(_to_float(m.get("volume24hr")), 2),
                    "liquidity": round(_to_float(m.get("liquidity")), 2),
                    "change_24h": round(_to_float(m.get("oneDayPriceChange")), 4),
                    "yes_token_id": str(tokens[0]) if tokens else "",
                }
            )
    rows.sort(key=lambda r: r["volume_24h"], reverse=True)
    return rows[: max(1, limit)]


def analyze_orderbook(book: dict[str, Any], top_n: int = 5) -> dict[str, Any]:
    """Compute bid/ask depth, mid price, spread, and orderbook imbalance from CLOB book."""
    bids = book.get("bids") or []
    asks = book.get("asks") or []

    parsed_bids = sorted(
        [( _to_float(b.get("price")), _to_float(b.get("size")) ) for b in bids],
        key=lambda x: x[0],
        reverse=True,
    )
    parsed_asks = sorted(
        [( _to_float(a.get("price")), _to_float(a.get("size")) ) for a in asks],
        key=lambda x: x[0],
    )

    best_bid = parsed_bids[0][0] if parsed_bids else 0.0
    best_ask = parsed_asks[0][0] if parsed_asks else 0.0
    mid = (best_bid + best_ask) / 2.0 if (best_bid > 0 and best_ask > 0) else (best_bid or best_ask)
    spread = max(0.0, best_ask - best_bid) if (best_bid > 0 and best_ask > 0) else 0.0

    bid_depth_usdc = sum(p * s for p, s in parsed_bids[:top_n])
    ask_depth_usdc = sum(p * s for p, s in parsed_asks[:top_n])
    total_depth = bid_depth_usdc + ask_depth_usdc
    imbalance = (bid_depth_usdc - ask_depth_usdc) / total_depth if total_depth > 0 else 0.0

    return {
        "best_bid": round(best_bid, 4),
        "best_ask": round(best_ask, 4),
        "mid_price": round(mid, 4),
        "spread": round(spread, 4),
        "top_n": top_n,
        "bid_depth_usdc": round(bid_depth_usdc, 2),
        "ask_depth_usdc": round(ask_depth_usdc, 2),
        "imbalance": round(imbalance, 4),
        "pressure": "BUY_PRESSURE" if imbalance > 0.2 else ("SELL_PRESSURE" if imbalance < -0.2 else "BALANCED"),
        "bid_levels": len(parsed_bids),
        "ask_levels": len(parsed_asks),
    }


def fetch_top_whales(period: str = "WEEK", order_by: str = "PNL", limit: int = 10) -> list[dict[str, Any]]:
    """Fetch top Polymarket traders by PnL or Volume from public Data API v2."""
    valid_periods = {"DAY", "WEEK", "MONTH", "ALL"}
    valid_orders = {"PNL", "VOL"}
    p = period.upper() if period.upper() in valid_periods else "WEEK"
    o = order_by.upper() if order_by.upper() in valid_orders else "PNL"
    lim = max(1, min(int(limit), 25))
    params = urllib.parse.urlencode({"timePeriod": p, "orderBy": o, "limit": str(lim)})
    raw = _http_get_json(f"{DATA_API_BASE}/leaderboard?{params}")
    items = raw.get("data", []) if isinstance(raw, dict) else []
    out: list[dict[str, Any]] = []
    for row in items:
        addr = str(row.get("user_id") or "").strip()
        if not addr:
            continue
        out.append(
            {
                "rank": int(row.get("rank") or len(out) + 1),
                "address": addr,
                "name": str(row.get("user_name") or addr[:10]),
                "x_username": str(row.get("x_username") or ""),
                "pnl_usdc": round(_to_float(row.get("pnl")), 2),
                "volume_usdc": round(_to_float(row.get("volume")), 2),
                "verified": bool(row.get("verified")),
            }
        )
    return out


def fetch_whale_trades(user_address: str, limit: int = 8) -> list[dict[str, Any]]:
    """Fetch recent live Polymarket trades for a wallet address via Data API v2."""
    addr = user_address.strip()
    if not _EVM_ADDR_RE.match(addr):
        raise ValueError("Invalid Polymarket wallet address (expected 0x + 40 hex chars)")
    lim = max(1, min(int(limit), 25))
    params = urllib.parse.urlencode({"user": addr, "limit": str(lim)})
    raw = _http_get_json(f"{DATA_API_BASE}/trades?{params}")
    items = raw.get("data", []) if isinstance(raw, dict) else []
    out: list[dict[str, Any]] = []
    for row in items:
        size = _to_float(row.get("size"))
        price = _to_float(row.get("price"))
        out.append(
            {
                "side": str(row.get("side") or "BUY").upper(),
                "outcome": str(row.get("outcome") or ""),
                "title": str(row.get("title") or row.get("slug") or "Unknown"),
                "event_slug": str(row.get("event_slug") or row.get("slug") or ""),
                "shares": round(size, 2),
                "price": round(price, 4),
                "notional_usdc": round(size * price, 2),
                "timestamp": int(row.get("timestamp") or 0),
                "trader_name": str(row.get("name") or row.get("pseudonym") or addr[:10]),
            }
        )
    return out


def fetch_smart_money_signals(
    top_whales: int = 10,
    trades_per_whale: int = 8,
    min_notional: float = 1500.0,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """Aggregate high-conviction BUY signals across top weekly PnL Polymarket whales."""
    whales = fetch_top_whales(period="WEEK", order_by="PNL", limit=max(3, min(int(top_whales), 15)))
    if not whales:
        return []

    def _pull(w: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        try:
            return w, fetch_whale_trades(w["address"], limit=trades_per_whale)
        except Exception:
            return w, []

    buckets: dict[tuple[str, str], dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=6) as pool:
        for whale, trades in pool.map(_pull, whales):
            for t in trades:
                if t.get("side") != "BUY":
                    continue
                notional = _to_float(t.get("notional_usdc"))
                if notional < 250.0:
                    continue
                title = str(t.get("title") or "Unknown").strip()
                outcome = str(t.get("outcome") or "YES").strip()
                key = (title, outcome)
                b = buckets.setdefault(
                    key,
                    {
                        "title": title,
                        "outcome": outcome,
                        "event_slug": str(t.get("event_slug") or ""),
                        "total_usdc": 0.0,
                        "weighted_price": 0.0,
                        "whales": set(),
                        "whale_names": [],
                        "latest_ts": 0,
                    },
                )
                b["total_usdc"] += notional
                b["weighted_price"] += notional * _to_float(t.get("price"))
                addr = whale["address"]
                if addr not in b["whales"]:
                    b["whales"].add(addr)
                    b["whale_names"].append(whale["name"])
                ts = int(t.get("timestamp") or 0)
                if ts > b["latest_ts"]:
                    b["latest_ts"] = ts

    signals: list[dict[str, Any]] = []
    for b in buckets.values():
        w_cnt = len(b["whales"])
        total = round(b["total_usdc"], 2)
        if w_cnt < 2 and total < float(min_notional):
            continue
        avg_p = round(b["weighted_price"] / max(b["total_usdc"], 1e-9), 4)
        slug = b["event_slug"]
        signals.append(
            {
                "title": b["title"],
                "outcome": b["outcome"],
                "whale_count": w_cnt,
                "whale_names": b["whale_names"][:3],
                "total_usdc": total,
                "avg_price": avg_p,
                "latest_ts": b["latest_ts"],
                "url": f"https://polymarket.com/event/{slug}" if slug else "https://polymarket.com",
            }
        )

    signals.sort(key=lambda s: (s["whale_count"], s["total_usdc"]), reverse=True)
    return signals[: max(1, min(int(limit), 20))]


# ---------------------------------------------------------------------------
# Minimal Zero-Dependency Stdio MCP Server (JSON-RPC 2.0)
# ---------------------------------------------------------------------------

MCP_TOOLS = [
    {
        "name": "poly_scan_markets",
        "description": "Scan top active Polymarket markets by 24h volume with optional keyword filter.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "search": {"type": "string", "description": "Optional keyword filter (e.g., 'Fed', 'Bitcoin', 'NBA')"},
                "limit": {"type": "integer", "default": 15, "minimum": 1, "maximum": 50},
            },
        },
    },
    {
        "name": "poly_scan_arbitrage",
        "description": "Scan Polymarket mutually-exclusive (negRisk) multi-outcome events where sum(Yes) deviates from $1.00.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "min_edge_pct": {"type": "number", "default": 0.5, "description": "Minimum |1 - sum(Yes)| * 100 edge"},
                "min_vol": {"type": "number", "default": 5000.0, "description": "Minimum 24h event volume in USD"},
                "limit": {"type": "integer", "default": 30, "minimum": 10, "maximum": 50},
            },
        },
    },
    {
        "name": "poly_scan_spreads",
        "description": "Find active liquid Polymarket markets with wide bid-ask spreads for market-making or limit orders.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "min_spread": {"type": "number", "default": 0.02, "description": "Minimum bid-ask spread (e.g. 0.02 = 2 cents)"},
                "min_vol": {"type": "number", "default": 10000.0, "description": "Minimum 24h market volume in USD"},
            },
        },
    },
    {
        "name": "poly_orderbook",
        "description": "Fetch live Polymarket CLOB order book for a token_id and compute depth & buy/sell imbalance.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "token_id": {"type": "string", "description": "CLOB token ID (yes_token_id from poly_scan_markets)"},
                "top_n": {"type": "integer", "default": 5, "minimum": 1, "maximum": 25},
            },
            "required": ["token_id"],
        },
    },
    {
        "name": "poly_verify_execution",
        "description": "Verify whether a Polymarket negRisk arbitrage event is truly executable on live CLOB orderbooks (VWAP at $100/$500/$1000, bottleneck leg, max fillable profit).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "slug": {"type": "string", "description": "Polymarket event slug (from poly_scan_arbitrage)"},
                "sizes": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "default": [100, 500, 1000],
                    "description": "Basket sizes in shares ($1 payout each) to simulate VWAP",
                },
            },
            "required": ["slug"],
        },
    },
    {
        "name": "poly_top_whales",
        "description": "Fetch top Polymarket traders (whales) ranked by PnL or Volume.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "period": {"type": "string", "enum": ["DAY", "WEEK", "MONTH", "ALL"], "default": "WEEK"},
                "order_by": {"type": "string", "enum": ["PNL", "VOL"], "default": "PNL"},
                "limit": {"type": "integer", "default": 10, "minimum": 1, "maximum": 25},
            },
        },
    },
    {
        "name": "poly_whale_trades",
        "description": "Fetch recent live Polymarket trades for a whale wallet address.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "address": {"type": "string", "description": "EVM wallet address (0x...)"},
                "limit": {"type": "integer", "default": 8, "minimum": 1, "maximum": 25},
            },
            "required": ["address"],
        },
    },
    {
        "name": "poly_hyperliquid_funding",
        "description": "Scan live Hyperliquid perpetuals for extreme funding-rate arbitrage (annualized APR, OI, volume).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "min_oi_usd": {"type": "number", "default": 100000.0, "description": "Minimum open interest in USD"},
                "limit": {"type": "integer", "default": 15, "minimum": 1, "maximum": 50},
            },
        },
    },
]


def fetch_hyperliquid_funding(min_oi_usd: float = 100000.0, limit: int = 15) -> list[dict[str, Any]]:
    """Fetch and rank live Hyperliquid perp funding-rate arbitrage opportunities."""
    raw = _http_post_json(HYPERLIQUID_INFO_URL, {"type": "metaAndAssetCtxs"})
    if not isinstance(raw, list) or len(raw) < 2:
        return []
    universe = raw[0].get("universe", []) if isinstance(raw[0], dict) else []
    ctxs = raw[1] if isinstance(raw[1], list) else []
    rows: list[dict[str, Any]] = []
    for meta, ctx in zip(universe, ctxs):
        if meta.get("isDelisted"):
            continue
        mark_px = _to_float(ctx.get("markPx"))
        oi_coins = _to_float(ctx.get("openInterest"))
        oi_usd = oi_coins * mark_px
        if oi_usd < min_oi_usd:
            continue
        funding_hr = _to_float(ctx.get("funding"))
        apr_pct = funding_hr * 24.0 * 365.0 * 100.0
        rows.append(
            {
                "coin": str(meta.get("name", "")),
                "funding_hr_pct": round(funding_hr * 100.0, 4),
                "apr_pct": round(apr_pct, 2),
                "abs_apr_pct": round(abs(apr_pct), 2),
                "oi_usd": round(oi_usd, 2),
                "mark_px": mark_px,
                "volume_24h": round(_to_float(ctx.get("dayNtlVlm")), 2),
                "direction": "LONG_PAYS_SHORT" if funding_hr >= 0 else "SHORT_PAYS_LONG",
            }
        )
    rows.sort(key=lambda x: x["abs_apr_pct"], reverse=True)
    return rows[: max(1, limit)]


def handle_mcp_request(req: dict[str, Any]) -> dict[str, Any] | None:
    method = req.get("method")
    req_id = req.get("id")
    if method == "notifications/initialized":
        return None
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "poly-edge", "version": __version__},
            },
        }
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": MCP_TOOLS}}
    if method == "tools/call":
        params = req.get("params") or {}
        name = params.get("name", "")
        args = params.get("arguments") or {}
        try:
            if name == "poly_scan_markets":
                evs = fetch_events(limit=30)
                res = analyze_top_markets(evs, search=str(args.get("search", "")), limit=int(args.get("limit", 15)))
            elif name == "poly_scan_arbitrage":
                evs = fetch_events(limit=int(args.get("limit", 30)))
                res = analyze_negrisk_arb(
                    evs,
                    min_edge_pct=float(args.get("min_edge_pct", 0.5)),
                    min_vol=float(args.get("min_vol", 5000.0)),
                )
            elif name == "poly_scan_spreads":
                evs = fetch_events(limit=30)
                res = analyze_wide_spreads(
                    evs,
                    min_spread=float(args.get("min_spread", 0.02)),
                    min_vol=float(args.get("min_vol", 10000.0)),
                )
            elif name == "poly_orderbook":
                tid = str(args.get("token_id", "")).strip()
                if not tid:
                    raise ValueError("token_id is required")
                book = fetch_orderbook(tid)
                res = analyze_orderbook(book, top_n=int(args.get("top_n", 5)))
            elif name == "poly_verify_execution":
                slug = str(args.get("slug", "")).strip()
                if not slug:
                    raise ValueError("slug is required")
                ev = fetch_event_by_slug(slug)
                if not ev:
                    raise ValueError(f"Event not found: {slug}")
                raw_sizes = args.get("sizes") or [100, 500, 1000]
                sz_tuple = tuple(max(1, int(x)) for x in raw_sizes)
                res = verify_negrisk_execution(ev, sizes=sz_tuple)
            elif name == "poly_top_whales":
                res = fetch_top_whales(
                    period=str(args.get("period", "WEEK")),
                    order_by=str(args.get("order_by", "PNL")),
                    limit=int(args.get("limit", 10)),
                )
            elif name == "poly_whale_trades":
                res = fetch_whale_trades(
                    user_address=str(args.get("address", "")),
                    limit=int(args.get("limit", 8)),
                )
            elif name == "poly_hyperliquid_funding":
                res = fetch_hyperliquid_funding(
                    min_oi_usd=float(args.get("min_oi_usd", 100000.0)),
                    limit=int(args.get("limit", 15)),
                )
            else:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Unknown tool: {name}"},
                }
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": json.dumps(res, indent=2)}]},
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"isError": True, "content": [{"type": "text", "text": f"Error: {exc}"}]},
            }
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def run_mcp_stdio() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        resp = handle_mcp_request(req)
        if resp is not None:
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="poly-edge",
        description="Zero-dependency Polymarket Arbitrage, Spread & CLOB Imbalance CLI + MCP Server",
    )
    parser.add_argument("--version", action="version", version=f"poly-edge {__version__}")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_scan = sub.add_parser("scan", help="Scan top active markets by 24h volume")
    p_scan.add_argument("--search", default="", help="Keyword filter")
    p_scan.add_argument("--limit", type=int, default=15, help="Max results")
    p_scan.add_argument("--json", action="store_true", help="Output JSON")

    p_arb = sub.add_parser("arb", help="Scan multi-outcome negRisk events for sum(Yes) != 1.00 arbitrage")
    p_arb.add_argument("--min-edge", type=float, default=0.5, help="Minimum |1 - sum(Yes)| * 100 edge")
    p_arb.add_argument("--min-vol", type=float, default=5000.0, help="Minimum 24h event volume in USD")
    p_arb.add_argument("--limit", type=int, default=30, help="Events to fetch (max 50)")
    p_arb.add_argument("--json", action="store_true", help="Output JSON")

    p_sp = sub.add_parser("spreads", help="Find liquid markets with wide bid-ask spreads")
    p_sp.add_argument("--min-spread", type=float, default=0.02, help="Min spread in USD (default 0.02)")
    p_sp.add_argument("--min-vol", type=float, default=10000.0, help="Min 24h market volume")
    p_sp.add_argument("--json", action="store_true", help="Output JSON")

    p_book = sub.add_parser("book", help="Inspect live CLOB orderbook depth & imbalance for a token_id")
    p_book.add_argument("token_id", help="Polymarket CLOB token ID")
    p_book.add_argument("--top-n", type=int, default=5, help="Orderbook levels for depth calc")
    p_book.add_argument("--json", action="store_true", help="Output JSON")

    p_ver = sub.add_parser("verify", help="Verify real CLOB orderbook execution depth & VWAP for a negRisk event slug")
    p_ver.add_argument("slug", help="Polymarket event slug (from `poly-edge arb`)")
    p_ver.add_argument("--sizes", default="100,500,1000", help="Comma-separated basket sizes in shares (default 100,500,1000)")
    p_ver.add_argument("--json", action="store_true", help="Output JSON")

    p_whales = sub.add_parser("whales", help="Show top Polymarket whales by PnL or Volume")
    p_whales.add_argument("--period", default="WEEK", choices=["DAY", "WEEK", "MONTH", "ALL"])
    p_whales.add_argument("--order-by", default="PNL", choices=["PNL", "VOL"])
    p_whales.add_argument("--limit", type=int, default=10)
    p_whales.add_argument("--json", action="store_true", help="Output JSON")

    p_whale = sub.add_parser("whale", help="Inspect live positions for a Polymarket whale address")
    p_whale.add_argument("address", help="Wallet address (0x...)")
    p_whale.add_argument("--limit", type=int, default=8)
    p_whale.add_argument("--json", action="store_true", help="Output JSON")

    p_hl = sub.add_parser("hl", help="Scan live Hyperliquid perpetuals for extreme funding-rate arbitrage")
    p_hl.add_argument("--min-oi", type=float, default=100000.0, help="Minimum open interest in USD")
    p_hl.add_argument("--limit", type=int, default=15, help="Max results")
    p_hl.add_argument("--json", action="store_true", help="Output JSON")

    sub.add_parser("mcp", help="Run as stdio MCP server (Claude Desktop / Cursor / OpenClaw)")

    args = parser.parse_args(argv)
    if args.cmd == "mcp":
        run_mcp_stdio()
        return 0

    try:
        if args.cmd == "scan":
            rows = analyze_top_markets(fetch_events(limit=30), search=args.search, limit=args.limit)
            if args.json:
                print(json.dumps(rows, indent=2))
            else:
                print(f"{'YES':>6} {'SPRD':>6} {'VOL24H':>11}  MARKET")
                for r in rows:
                    print(f"{r['yes_price']:6.3f} {r['spread']:6.3f} ${r['volume_24h']:10,.0f}  {r['question'][:68]}")
        elif args.cmd == "arb":
            rows = analyze_negrisk_arb(fetch_events(limit=args.limit), min_edge_pct=args.min_edge, min_vol=args.min_vol)
            if args.json:
                print(json.dumps(rows, indent=2))
            else:
                print(f"{'LEGS':>4} {'SUM_Y':>6} {'EDGE%':>7} {'SIGNAL':<19} {'VOL24H':>11}  EVENT")
                for r in rows:
                    print(
                        f"{r['legs']:4d} {r['sum_yes']:6.4f} {r['edge_pct']:+6.2f}% "
                        f"{r['signal']:<19} ${r['volume_24h']:10,.0f}  {r['title'][:52]}"
                    )
        elif args.cmd == "spreads":
            rows = analyze_wide_spreads(fetch_events(limit=30), min_spread=args.min_spread, min_vol=args.min_vol)
            if args.json:
                print(json.dumps(rows, indent=2))
            else:
                print(f"{'YES':>6} {'BID':>6} {'ASK':>6} {'SPRD':>6} {'VOL24H':>11}  MARKET")
                for r in rows[:20]:
                    print(
                        f"{r['yes_price']:6.3f} {r['best_bid']:6.3f} {r['best_ask']:6.3f} "
                        f"{r['spread']:6.3f} ${r['volume_24h']:10,.0f}  {r['question'][:55]}"
                    )
        elif args.cmd == "book":
            res = analyze_orderbook(fetch_orderbook(args.token_id), top_n=args.top_n)
            if args.json:
                print(json.dumps(res, indent=2))
            else:
                print(
                    f"Mid: {res['mid_price']:.4f} | Bid/Ask: {res['best_bid']:.4f}/{res['best_ask']:.4f} "
                    f"(spread {res['spread']:.4f}) | Depth(top {res['top_n']}): "
                    f"${res['bid_depth_usdc']:,.2f} bid vs ${res['ask_depth_usdc']:,.2f} ask | "
                    f"Imbalance: {res['imbalance']:+.3f} ({res['pressure']})"
                )
        elif args.cmd == "verify":
            ev = fetch_event_by_slug(args.slug)
            if not ev:
                print(f"Event not found: {args.slug}", file=sys.stderr)
                return 1
            sizes = tuple(max(1, int(x.strip())) for x in args.sizes.split(",") if x.strip())
            res = verify_negrisk_execution(ev, sizes=sizes or (100, 500, 1000))
            if args.json:
                print(json.dumps(res, indent=2))
            else:
                print(f"Event: {res['title']} ({res['legs']} legs) | Verdict: {res['verdict']} ({res['direction']})")
                print(
                    f"Mid sum: {res['mid_sum']:.4f} ({res['mid_edge_pct']:+.2f}%) | "
                    f"Top-of-book Ask/Bid sum: {res['best_ask_sum']}/{res['best_bid_sum']} "
                    f"(real top edge: {res['top_of_book_edge_pct']:+.2f}%)"
                )
                print(
                    f"Optimal fill: {res['optimal_shares']:,.1f} shares (~${res['max_profit_usdc']:,.2f} peak net profit; "
                    f"breakeven: {res['breakeven_shares']:,.1f} sh)"
                )
                print(f"{'SHARES':>8} {'VWAP':>8} {'NET_EDGE':>9} {'PROFIT':>10} {'STATUS':<11} BOTTLENECK")
                for s in res["sizes"]:
                    st = "FILLABLE" if s["fillable"] else ("EXHAUSTED" if s["exhausted"] else "NO_EDGE")
                    print(
                        f"{s['shares']:8d} {s['basket_vwap']:8.4f} {s['net_edge_pct']:+8.2f}% "
                        f"${s['net_profit_usdc']:9.2f} {st:<11} {s['bottleneck_leg']} ({s['bottleneck_shares']:.0f} sh)"
                    )
        elif args.cmd == "whales":
            rows = fetch_top_whales(period=args.period, order_by=args.order_by, limit=args.limit)
            if args.json:
                print(json.dumps(rows, indent=2))
            else:
                print(f"{'#':>2} {'TRADER':<20} {'PNL_USDC':>14} {'VOL_USDC':>14}  ADDRESS")
                for r in rows:
                    print(f"{r['rank']:2d} {r['name'][:20]:<20} ${r['pnl_usdc']:13,.2f} ${r['volume_usdc']:13,.2f}  {r['address']}")
        elif args.cmd == "whale":
            rows = fetch_whale_trades(args.address, limit=args.limit)
            if args.json:
                print(json.dumps(rows, indent=2))
            else:
                print(f"{'SIDE':<4} {'NOTIONAL':>10} {'PRICE':>6} {'OUTCOME':<10}  MARKET")
                for r in rows:
                    print(f"{r['side']:<4} ${r['notional_usdc']:9,.2f} {r['price']:6.3f} {r['outcome'][:10]:<10}  {r['title'][:54]}")
        elif args.cmd == "hl":
            rows = fetch_hyperliquid_funding(min_oi_usd=args.min_oi, limit=args.limit)
            if args.json:
                print(json.dumps(rows, indent=2))
            else:
                print(f"{'COIN':<8} {'HR%':>8} {'APR%':>10} {'OI_USD':>14} {'DIRECTION':<16}")
                for r in rows:
                    print(f"{r['coin']:<8} {r['funding_hr_pct']:+7.4f}% {r['apr_pct']:+9.1f}% ${r['oi_usd']:13,.0f} {r['direction']:<16}")
    except (urllib.error.URLError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
