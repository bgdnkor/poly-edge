---
name: poly-edge
description: Scan live Polymarket prediction markets for multi-outcome negRisk arbitrage (sum of Yes != $1.00), wide bid-ask spreads, and CLOB orderbook imbalance without API keys.
---

# poly-edge — Polymarket Arbitrage, Spread & CLOB Scanner

Use `poly_edge.py` when a user asks about live Polymarket odds, multi-outcome mispricing/arbitrage, bid-ask spreads, or orderbook depth/imbalance.

## Quick Commands

```bash
# 1. Scan multi-outcome (negRisk) events where sum(Yes) != 1.00
python3 poly_edge.py arb --min-edge 0.5 --min-vol 5000

# 2. Scan top markets by 24h volume (with optional keyword)
python3 poly_edge.py scan --search "Fed" --limit 15

# 3. Find liquid markets with wide bid-ask spreads (>= 2 cents)
python3 poly_edge.py spreads --min-spread 0.02 --min-vol 10000

# 4. Inspect live CLOB orderbook depth & buy/sell imbalance
python3 poly_edge.py book <YES_TOKEN_ID>

# 5. Start as a stdio MCP server (4 tools)
python3 poly_edge.py mcp
```

## Notes
- Read-only public Gamma & CLOB APIs (`0` API keys, `0` KYC, Python 3.10+ stdlib only).
- Does not execute trades or require private keys.
- Live browser dashboard: `https://bgdnkor.github.io/poly-edge/`
