# poly-edge — Polymarket Arbitrage, Spread & CLOB Imbalance Scanner (CLI + MCP)

Zero-dependency Python CLI, **stdio MCP server**, Agent Skill (`SKILL.md`), and **100% client-side Live Browser Dashboard** for scanning **Polymarket** prediction markets in real time.

- **Live Browser Dashboard (no login, no backend):** https://bgdnkor.github.io/poly-edge/
- **Zero dependencies:** Python 3.10+ standard library only (`0` pip installs, `0` API keys, `0` KYC).
- **MCP-ready:** Plugs directly into Claude Desktop, Cursor, Windsurf, or OpenClaw via `python3 poly_edge.py mcp`.

## Features

1. **Multi-Outcome (`negRisk`) Arbitrage Scanner (`arb`)** — Scans mutually exclusive multi-outcome events where `sum(Yes)` deviates from `$1.00` (detects underpriced baskets `sum < 1.00` and overround `sum > 1.00`).
2. **Live CLOB Execution-Depth Verifier (`verify`)** — Walks real `clob.polymarket.com/book` asks/bids across all legs in parallel to separate **EXECUTABLE** arbitrage (VWAP at 100/500/1,000 shares, bottleneck leg, peak net profit) from **PHANTOM_ILLIQUID** mid-price illusions.
3. **Wide-Spread Market-Making Scanner (`spreads`)** — Finds active, liquid markets with wide bid-ask spreads (`>= 2¢`) for limit-order strategies.
4. **Live Market Scanner (`scan`)** — Ranks active Polymarket markets by 24h volume with keyword search, 24h price change, spread, and CLOB token IDs.
5. **CLOB Orderbook Imbalance (`book`)** — Fetches live bids/asks from `clob.polymarket.com`, computes top-N USD depth and buy/sell pressure imbalance.
6. **Hyperliquid Funding-Rate Arbitrage (`hl`)** — Scans live `api.hyperliquid.xyz/info` (`metaAndAssetCtxs`) perpetuals for extreme annualized funding rates, open interest, and 24h volume.

## Quick Start

```bash
git clone https://github.com/bgdnkor/poly-edge.git
cd poly-edge

# Scan multi-outcome arbitrage signals
python3 poly_edge.py arb --min-edge 0.5 --min-vol 5000

# Verify real CLOB orderbook execution depth (VWAP, bottleneck leg, peak net profit)
python3 poly_edge.py verify presidential-election-winner-2028 --sizes 100,500,1000

# Scan wide spreads on liquid markets
python3 poly_edge.py spreads --min-spread 0.02 --min-vol 10000

# Search top active markets
python3 poly_edge.py scan --search "Bitcoin" --limit 10

# Inspect live CLOB orderbook imbalance
python3 poly_edge.py book <YES_TOKEN_ID>

# Scan extreme Hyperliquid funding-rate arbitrage
python3 poly_edge.py hl --min-oi 100000 --limit 15
```

## MCP Server Configuration (Claude Desktop / Cursor)

```json
{
  "mcpServers": {
    "poly-edge": {
      "command": "python3",
      "args": ["/path/to/poly-edge/poly_edge.py", "mcp"]
    }
  }
}
```

### Available MCP Tools
- `poly_scan_markets` — Top active markets by 24h volume with optional keyword search
- `poly_scan_arbitrage` — Mutually exclusive `negRisk` events where `sum(Yes) != 1.00`
- `poly_scan_spreads` — High-volume markets with wide bid-ask spreads
- `poly_orderbook` — Live CLOB bid/ask depth and buy/sell pressure imbalance
- `poly_verify_execution` — Live multi-leg CLOB orderbook VWAP & fillability verifier (`EXECUTABLE` vs `PHANTOM_ILLIQUID`)
- `poly_top_whales` / `poly_whale_trades` — Top Polymarket whales by PnL/Volume and recent trades
- `poly_hyperliquid_funding` — Live Hyperliquid perpetual funding-rate arbitrage scanner (`APR%`, `OI`, direction)

## Pro Automation Pack ($29 USDC — Base / Solana, No KYC)

Need 24/7 automated alerts and execution-ready tooling? The **Poly-Edge Pro Automation Pack** includes:
- `arb_alert_daemon.py` — 24/7 polling daemon with Discord/Telegram/Slack webhook alerts & cooldown deduplication
- `clob_imbalance_scanner.py` — Multi-market CLOB orderbook imbalance & USDC slippage simulator
- `snapshot_recorder.py` — SQLite/CSV historical odds & spread recorder for backtesting

Instant self-custody unlock on Base or Solana USDC via the live dashboard: https://bgdnkor.github.io/poly-edge/#pro

## License

MIT
