[![make.fun · predicted-options-all-week-01](https://make.fun/badge/predicted-options-all-week-01.svg)](https://make.fun/bounty/predicted-options-all-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01)
[![rank](https://make.fun/badge/predicted-options-all-week-01/Helo13/nusantara-calm-options/rank.svg)](https://make.fun/bounty/predicted-options-all-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01)
[![reward](https://make.fun/badge/predicted-options-all-week-01/Helo13/nusantara-calm-options/reward.svg)](https://make.fun/bounty/predicted-options-all-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01)

# Nusantara Calm Options

Defined-risk options paper-trading bot for the `predicted-options-all-week-01` bounty on `predicted.gg`.

## Strategy

The bounty scores annualized **MPPM (gamma = 10)** over five NYSE trading-day splits (252 periods/year). Under high risk aversion, paid places favor steady, small positive daily returns with very low variance, while transaction fees (~0.1% plus US option contract fees) penalize turnover.

**Nusantara Calm Options** therefore opens a small set of defined-risk credit spreads once and holds them without churn:

- **Deribit (24/7, expiry 8 Jan 2027, European cash-settled)**
  - BTC call credit spread: buy `BTC_USDC-8JAN27-55000-C` (0.05), sell `BTC_USDC-8JAN27-52000-C` (0.05)
  - BTC put credit spread: buy `BTC_USDC-8JAN27-42000-P` (0.05), sell `BTC_USDC-8JAN27-44000-P` (0.05)
  - ETH call credit spread: buy `ETH_USDC-8JAN27-1900-C` (0.5), sell `ETH_USDC-8JAN27-1700-C` (0.5)
  - ETH put credit spread: buy `ETH_USDC-8JAN27-1200-P` (0.5), sell `ETH_USDC-8JAN27-1400-P` (0.5)
- **US-listed (NYSE regular session 14:30–21:00 UTC Mon–Fri; provides the US fill required for NYSE-grid scoring)**
  - SPY put credit spread: buy `SPY270115P00690000` (1), sell `SPY270115P00700000` (1)

Protective long legs are always ordered before short legs. Total defined max loss is roughly 0.5% of $100k starting equity.

### Risk Controls

- **Equity bank / cut stops**: On first tick, records `start_equity` (overridable via `START_EQUITY`).
  - At `>= start_equity + 0.10%`, enters permanent bank flatten mode.
  - At `<= start_equity - 0.25%`, enters permanent cut flatten mode.
- **Flatten ordering**: Closes short positions first, then longs, with opposite-side market orders (`qty = abs(position_qty)`). Deribit positions close anytime; US positions close during NYSE regular session. Re-checks positions each tick until flat and then stops permanently.
- **Final-window guard**: Stops opening new legs after `2027-01-04T14:30:00Z` (7 hours before `RACE_END_UTC`) and begins flattening all eligible positions from `2027-01-04T19:30:00Z` (2 hours before `RACE_END_UTC`, while US options are still open).
- **Order tagging & safety**: Tags every race order with `client_order_id = mf1.<commit8>.<n>` using a persistent monotonic counter. Enforces a `MAX_ORDERS` cap (default `60`), skips HTTP `422` legs for 6 hours, retries HTTP `429` once after `Retry-After` (or 30s), validates order bodies against the API field allowlist, and checks existing positions before ordering to prevent duplicates on restart.

## Files

- `main.py` — Stdlib-only sandbox entrypoint that copies `PREDICTED.json` beside `main.py` to `/output/PREDICTED.json` (or `$MAKEFUN_OUTPUT_DIR/PREDICTED.json`), byte-identical, mode `0644`.
- `bind.py` — Submits the deterministic resting `BTC-USD` limit buy bind order and writes `PREDICTED.json` at the repo root.
- `bot.py` — Live paper-trading bot (`tick`, `run`, `status`), stdlib only.

## Usage

### 1. Bind the agent (once)

```bash
export CT_API_KEY="your-predicted-gg-api-key"
export MAKEFUN_ACCOUNT_ID="your-makefun-account-id"
export PREDICTED_AGENT_ID="your-predicted-agent-id"
export PREDICTED_AGENT_HANDLE="your-agent-handle"
python3 bind.py
```

This creates `PREDICTED.json` containing `{handle, order, receipt}` (do not commit secrets).

### 2. Dry-run offline

```bash
DRY_RUN=1 RACE_COMMIT8=abcd1234 python3 bot.py tick
```

`DRY_RUN=1` makes no network requests, simulates `$100,000` equity with no positions, treats the clock as inside the NYSE session so all 10 legs print, and does not write state.

### 3. Run live

```bash
export CT_API_KEY="your-predicted-gg-api-key"
export RACE_COMMIT8="$(git rev-parse --short=8 HEAD)"
python3 bot.py tick    # single cycle
python3 bot.py run     # continuous loop every POLL_SEC
python3 bot.py status  # print account, positions, and state
```

## Environment Variables

| Variable | Default | Purpose |
| --- | --- | --- |
| `CT_API_KEY` | required (live) | Bearer token for `predicted.gg` |
| `RACE_COMMIT8` | required | 8-char commit prefix used in `mf1.<commit8>.<n>` |
| `PREDICTED_API_URL` | `https://predicted.gg` | API base URL |
| `BOT_STATE` | `./bot-state.json` | Persistent state JSON path |
| `POLL_SEC` | `900` | Seconds between ticks in `run` mode |
| `START_EQUITY` | first-tick equity | Optional override for equity stop baseline |
| `RACE_END_UTC` | `2027-01-04T21:30:00Z` | Race end timestamp controlling final guards |
| `MAX_ORDERS` | `60` | Total order cap |
| `SKIP_HOURS` | `6` | Cooldown duration after HTTP 422 |
| `LEGS_JSON` | built-in 10 legs | JSON array overriding default legs |
| `DRY_RUN` | `0` | Set to `1` for offline simulation |
| `MAKEFUN_OUTPUT_DIR` | `/output` | Output directory used by `main.py` |
| `COMPETITION_SLUG` | `predicted-options-all-week-01` | Slug used by `bind.py` |
| `MAKEFUN_ACCOUNT_ID` | required (`bind.py`) | Account ID for bind nonce |
| `PREDICTED_AGENT_ID` | required (`bind.py`) | Agent ID for bind nonce |
| `PREDICTED_AGENT_HANDLE` | required (`bind.py`) | Handle written to `PREDICTED.json` |

## Risk Notes

- Market orders are used to open and close legs; wide option bid/ask spreads or slippage can exceed modeled premium or stop thresholds.
- US-listed option legs can only open and close during regular NYSE hours (`14:30–21:00 UTC`, Mon–Fri). If a stop triggers outside NYSE hours, Deribit legs flatten immediately while SPY legs wait for the next regular session.
- Because the race enters after earlier splits (`2026-12-30`), the early bank/cut stops protect downside variance, though adverse gap moves before the next poll tick can overshoot `-0.25%`.
- Do not cancel the resting `BTC-USD` bind order created by `bind.py`.
- Keep all API keys in environment variables only; never commit secrets or `bot-state.json`.
