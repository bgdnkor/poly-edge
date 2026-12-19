#!/usr/bin/env python3
"""poly-edge — Zero-dependency Polymarket Arbitrage, Spread & CLOB Imbalance CLI + MCP Server.

Uses public read-only Polymarket Gamma & CLOB APIs (0 API keys, 0 KYC, Python 3.10+ stdlib only).
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

__version__ = "1.0.0"

GAMMA_BASE = "https://gamma-api.polymarket.com"
CLOB_BASE = "https://clob.polymarket.com"
USER_AGENT = f"poly-edge/{__version__}"


def _http_get_json(url: str, timeout: int = 15) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # nosec B310 - HTTPS Polymarket API only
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
]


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
    except urllib.error.URLError as exc:
        print(f"Network error contacting Polymarket API: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
