# 🛂 Stock Passport Watchdog

**Proof before you act.** A watchdog for agents and people who hold (or are
about to act on) Coinbase tokenized stocks on Base. For every position it
stamps a portable, **proof-carrying passport**: keldrin's verified Asset
Check + market context, judged by *your* policy, with the evidence attached
and a SHA-256 fingerprint — so a decision can be re-checked or diffed later,
not just remembered.

Built for [Build with keldrin — Builder Campaign 01](https://usekeldrin.co/build),
combining three of the campaign's suggested directions: *no-act-without-proof
agents*, *proof-carrying positions / portfolio passports*, and *financial
watchdogs*.

> Facts with evidence, not investment advice. The strongest verdict is
> `NO_BLOCKER_FOUND` — it never means a trade is "safe". `unknown` is treated
> as unknown, never as a pass and never as zero.

## What it does

For each position (`TICKER` or `TICKER:QTY`) it calls keldrin's free API:

- `GET /v1/assets/{token}/check` — the ten documented Asset Checks
  (identity, issuance, NAV feed, NAV freshness, market session, DEX price,
  NAV/DEX gap, liquidity, corporate action, multiplier), each with result,
  reason code, timestamp and evidence;
- `GET /v1/assets/{token}/market-context` — official Chainlink NAV with its
  round id, staleness verdict, live DEX price at a pinned block, main-pool
  2% buy depth, and the market session;

then applies **your policy** on top:

| Policy | Default | Effect |
| --- | --- | --- |
| `--max-gap-pct` | `2.0` | `PAUSE` if \|DEX vs NAV\| exceeds it |
| `--min-depth-usd` | `1000` | `PAUSE` if main-pool 2% depth is below it |

Verdicts (most severe wins):

- **`PAUSE`** — a check failed, keldrin says `verification_failed`, the NAV is
  unexpectedly stale, or your gap/depth limit was breached. Exit code `3`,
  so an agent or cron job can gate on it.
- **`REVIEW`** — a check is `review`/`unknown`, the gap or depth is unknown,
  or the DEX price rests on a single uncorroborated pool.
- **`NO_BLOCKER_FOUND`** — none of the above. Still not advice.

Every passport records the proof anchors behind the numbers (NAV round id +
feed, DEX pool + block, `checked_at`, coverage level) and an
`evidence_sha256` fingerprint over policy + positions + evidence.
`--diff OLD.json NEW.json` shows exactly what changed between two stamps:
verdict flips, NAV/DEX/gap/depth moves, and per-check result changes.

## Run it (zero dependencies, no key, no account, no wallet)

CLI — Python 3 standard library only:

```bash
python3 passport.py NVDA AAPL:10 MSFT:2
python3 passport.py --watchlist examples/watchlist.txt --out passport.json
python3 passport.py NVDA --max-gap-pct 1.0 --min-depth-usd 5000
python3 passport.py --diff yesterday.json today.json
python3 tests/test_passport.py   # offline unit tests, no network
```

Web demo — open `index.html` (or the hosted copy): same policy engine in the
browser, downloadable passport JSON.

Every keldrin call is tagged as the campaign requires:
`x-keldrin-client: stock-passport-watchdog` (CLI header; `?client=` in the
browser demo). The core API is free with no key; the paid snapshot/report
routes are not used.

## Real example (live, 2026-12-31, US market closed)

```
[REVIEW] NVDAc  (keldrin status: review_required)
  NAV $136.2625 · DEX $135.7349 · gap -0.387% · 2% depth $290,378
  check identity: pass (identity_verified)
  check issuance: pass (issued)
  check nav_feed: pass (nav_feed_verified)
  check nav_freshness: pass (nav_held_market_closed)
  check market_session: review (market_closed)
  check dex_price: pass (dex_price_verified)
  check nav_dex_gap: pass (gap_within_threshold)
  check liquidity: info (liquidity_measured)
  check corporate_action: pass (no_corporate_action_soon)
  check multiplier: info (multiplier_reported)
  -> check 'market_session' needs review (market_closed)

[REVIEW] MSFTc x2  (keldrin status: review_required)
  NAV $460.9762 · DEX $460.4471 · gap -0.115% · 2% depth $24,932 · value@NAV $921.95
  ...
  check dex_price: pass (dex_price_one_pool)
  check corporate_action: review (corporate_action_announced_undated)
```

Full machine-readable stamp: [`examples/passport-live.json`](examples/passport-live.json).
Tightening the policy proves the gate: `--max-gap-pct 0.1` flips NVDAc to
`PAUSE` (gap −0.395%) and the CLI exits `3`.

## Why this shape

- **Agents need a gate, not a vibe.** One command, three verdicts, an exit
  code — an agent can refuse to act on `PAUSE` and explain itself from the
  passport's reasons.
- **Decisions should carry their proof.** The passport keeps every check's
  evidence plus NAV round / DEX block anchors, fingerprinted, so "why did we
  pause on Tuesday?" is answerable and re-verifiable.
- **Watchdogs need diffs.** `--diff` turns repeated stamps into a change
  feed: verdict flips and check changes, not raw JSON noise.
- **Conservative by construction.** Missing context, unknown gap/depth, or an
  unparseable check list can only ever produce `REVIEW`/`PAUSE`, never a pass.
  (One real bug this caught in testing: `unexpectedly_stale` contains the
  substring `expected` — staleness is now matched as whole states only.)

## Files

- `passport.py` — CLI + policy engine (stdlib only)
- `index.html` — single-file web demo (same engine, live API)
- `tests/test_passport.py` — 10 offline unit tests
- `examples/watchlist.txt`, `examples/passport-live.json` — sample input/output

## Limits

- Covers the tokenized stocks keldrin tracks (Coinbase-issued on Base today);
  tickers must resolve to exactly one verified token, contract addresses work too.
- NAV is a total-return reference, not a live equity price; outside US hours
  `REVIEW` (market closed) is the expected, honest answer.
- Not an oracle, not execution, not advice. Your policy, your decision.

MIT licensed. Powered by [keldrin](https://usekeldrin.co) — not affiliated
with Base, Coinbase, Chainlink or Bankr.
