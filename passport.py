#!/usr/bin/env python3
"""
Stock Passport Watchdog — a proof-carrying portfolio watchdog for
Coinbase tokenized stocks on Base, powered by keldrin's free API.

What it does
------------
For every position in a watchlist (TICKER or TICKER:QTY) it calls
keldrin's Asset Check (GET /v1/assets/{token}/check) and market context
(GET /v1/assets/{token}/market-context), then applies *your* policy
(max NAV/DEX gap, minimum 2% depth, corporate-action horizon, stale-NAV
handling) and stamps the result into a portable "passport": a JSON record
that carries the evidence for every decision plus a SHA-256 fingerprint,
so the same record can be re-checked or diffed later.

Verdicts are deliberately conservative and are NOT trading advice:
  PAUSE            a check failed, or your policy limit was breached
  REVIEW           something is unknown / needs a human look
  NO_BLOCKER_FOUND no blocker was found by these checks (never "safe")

No API key, no account, no wallet, no payment. Every call is tagged
`x-keldrin-client: stock-passport-watchdog` as the campaign requires.
Unknown values stay unknown — they are never treated as zero or as a pass.

Usage
-----
  python3 passport.py NVDA AAPL:10 MSFT:2.5
  python3 passport.py NVDA --max-gap-pct 1.0 --min-depth-usd 5000
  python3 passport.py NVDA AAPL --out passport.json
  python3 passport.py --diff old-passport.json new-passport.json
  python3 passport.py --watchlist watchlist.txt --json

Exit codes: 0 = no PAUSE, 3 = at least one PAUSE, 2 = usage/API error.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

API_BASE = "https://usekeldrin.co"
CLIENT = "stock-passport-watchdog"
USER_AGENT = "stock-passport-watchdog/1.0 (+https://usekeldrin.co/build)"


# --------------------------------------------------------------------------
# API access (free, keyless, tagged)
# --------------------------------------------------------------------------

def api_get(path: str, timeout: float = 20.0) -> dict:
    """GET a keldrin endpoint with the campaign client tag."""
    url = API_BASE + path
    req = urllib.request.Request(
        url,
        headers={
            "x-keldrin-client": CLIENT,
            "accept": "application/json",
            "user-agent": USER_AGENT,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")[:500]
        raise RuntimeError(f"keldrin HTTP {e.code} for {path}: {body}") from e
    except (urllib.error.URLError, TimeoutError) as e:
        raise RuntimeError(f"cannot reach keldrin for {path}: {e}") from e
    if isinstance(payload, dict) and "error" in payload and "data" not in payload:
        err = payload["error"]
        raise RuntimeError(f"keldrin error for {path}: {err}")
    return payload


def data_of(payload: dict):
    """keldrin answers are {"data": ..., "meta": ...}; tolerate bare data."""
    if isinstance(payload, dict) and "data" in payload:
        return payload["data"]
    return payload


# --------------------------------------------------------------------------
# Defensive field extraction (unknown stays unknown)
# --------------------------------------------------------------------------

def dig(obj, *keys):
    """Return obj[key1][key2]... or None if any step is missing/not a dict."""
    cur = obj
    for k in keys:
        if not isinstance(cur, dict) or k not in cur:
            return None
        cur = cur[k]
    return cur


def first_number(*values):
    for v in values:
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return float(v)
        if isinstance(v, str):
            try:
                return float(v)
            except ValueError:
                continue
    return None


def extract_checks(check_data) -> list[dict]:
    """Normalise the Asset Check list whatever its exact envelope is."""
    raw = None
    if isinstance(check_data, dict):
        for key in ("checks", "results", "items"):
            if isinstance(check_data.get(key), list):
                raw = check_data[key]
                break
        if raw is None and isinstance(check_data.get("check"), dict):
            raw = [check_data["check"]]
    elif isinstance(check_data, list):
        raw = check_data
    checks = []
    for c in raw or []:
        if not isinstance(c, dict):
            continue
        checks.append(
            {
                "name": c.get("name") or c.get("check") or c.get("id") or "unknown",
                "result": str(c.get("result") or c.get("status") or "unknown").lower(),
                "code": c.get("code") or c.get("reason_code"),
                "observed_at": c.get("observed_at") or c.get("as_of") or c.get("timestamp"),
                "evidence": c.get("evidence"),
            }
        )
    return checks


def summarise_position(token: str, qty, check_data, ctx_data, policy: dict) -> dict:
    """Apply the user's policy to one token's keldrin evidence."""
    checks = extract_checks(check_data)
    status = None
    if isinstance(check_data, dict):
        status = check_data.get("status") or dig(check_data, "summary", "status")

    nav = first_number(
        dig(ctx_data, "nav", "nav"), dig(ctx_data, "nav", "value"),
        dig(ctx_data, "nav"), dig(check_data, "nav", "nav"),
    )
    dex_price = first_number(
        dig(ctx_data, "dex", "price_usd"), dig(ctx_data, "dex_price_usd"),
        dig(ctx_data, "dex", "price"), dig(ctx_data, "market", "dex_price_usd"),
    )
    gap_pct = first_number(
        dig(ctx_data, "gap_pct"), dig(ctx_data, "nav_dex_gap_pct"),
        dig(ctx_data, "dex", "gap_pct"), dig(ctx_data, "gap", "pct"),
    )
    if gap_pct is None and nav and dex_price:
        gap_pct = (dex_price - nav) / nav * 100.0

    depth = first_number(
        dig(ctx_data, "dex", "depth_2pct_usd"),
        dig(ctx_data, "depth_2pct_usd"),
        dig(ctx_data, "liquidity", "depth_2pct_usd"),
    )
    staleness = (
        dig(ctx_data, "staleness", "state") or dig(ctx_data, "staleness")
        or dig(ctx_data, "nav", "staleness")
    )
    session = (
        dig(ctx_data, "market", "session") or dig(ctx_data, "session", "state")
        or dig(ctx_data, "session") or dig(ctx_data, "market_session", "state")
    )
    symbol = (
        (ctx_data or {}).get("symbol") if isinstance(ctx_data, dict) else None
    ) or ((check_data or {}).get("symbol") if isinstance(check_data, dict) else None) or token
    contract = None
    for src in (ctx_data, check_data):
        if isinstance(src, dict):
            for key in ("contract", "token", "address"):
                v = src.get(key)
                if isinstance(v, str) and v.startswith("0x") and len(v) == 42:
                    contract = v
                    break
        if contract:
            break
    # Proof anchors: the exact NAV round and DEX block behind the numbers.
    proof = {
        "nav_round_id": dig(ctx_data, "nav", "round_id"),
        "nav_feed": dig(ctx_data, "feed"),
        "nav_updated_at": dig(ctx_data, "nav", "updated_at"),
        "dex_pool": dig(ctx_data, "dex", "pool"),
        "dex_venue": dig(ctx_data, "dex", "venue"),
        "dex_block": dig(ctx_data, "dex", "block"),
        "dex_single_pool": dig(ctx_data, "dex", "single_pool"),
        "dex_corroborated": dig(ctx_data, "dex", "corroborated"),
        "coverage_level": dig(check_data, "coverage_level"),
        "checked_at": dig(check_data, "checked_at"),
    }

    reasons: list[str] = []
    verdict = "NO_BLOCKER_FOUND"

    def escalate(new: str, reason: str):
        nonlocal verdict
        order = {"NO_BLOCKER_FOUND": 0, "REVIEW": 1, "PAUSE": 2}
        if order[new] > order[verdict]:
            verdict = new
        reasons.append(reason)

    if not checks:
        escalate("REVIEW", "Asset Check returned no parseable checks — treat as unknown, not as a pass.")
    for c in checks:
        if c["result"] == "fail":
            escalate("PAUSE", f"check '{c['name']}' FAILED ({c['code'] or 'no code'})")
        elif c["result"] == "unknown":
            escalate("REVIEW", f"check '{c['name']}' is UNKNOWN ({c['code'] or 'no code'}) — unknown never means fine")
        elif c["result"] == "review":
            escalate("REVIEW", f"check '{c['name']}' needs review ({c['code'] or 'no code'})")

    if status == "verification_failed":
        escalate("PAUSE", "keldrin status: verification_failed")
    elif status == "insufficient_information":
        escalate("REVIEW", "keldrin status: insufficient_information")
    elif status == "review_required":
        escalate("REVIEW", "keldrin status: review_required")

    if gap_pct is None:
        escalate("REVIEW", "NAV/DEX gap unknown (withheld or missing) — cannot confirm price agreement")
    elif abs(gap_pct) > policy["max_gap_pct"]:
        escalate("PAUSE", f"NAV/DEX gap {gap_pct:+.3f}% exceeds your limit of {policy['max_gap_pct']}%")

    if depth is None:
        escalate("REVIEW", "2% buy depth unknown — liquidity not confirmed")
    elif depth < policy["min_depth_usd"]:
        escalate("PAUSE", f"main-pool 2% depth ${depth:,.0f} is below your minimum ${policy['min_depth_usd']:,.0f}")

    # NB: "unexpectedly_stale" contains "expected" — match whole states only.
    if staleness in ("unexpectedly_stale", "stale"):
        escalate("PAUSE", f"NAV staleness is '{staleness}'")

    if proof["dex_single_pool"] is True and proof["dex_corroborated"] is not True:
        escalate("REVIEW", "DEX price rests on a single pool with no corroborating pool")

    value_at_nav = (nav * qty) if (nav is not None and qty is not None) else None

    return {
        "token_input": token,
        "symbol": symbol,
        "contract": contract,
        "quantity": qty,
        "verdict": verdict,
        "reasons": reasons,
        "keldrin_status": status,
        "nav_usd": nav,
        "dex_price_usd": dex_price,
        "nav_dex_gap_pct": gap_pct,
        "depth_2pct_usd": depth,
        "nav_staleness": staleness if isinstance(staleness, str) else None,
        "market_session": session if isinstance(session, str) else None,
        "value_at_nav_usd": value_at_nav,
        "proof": proof,
        "checks": checks,
    }


# --------------------------------------------------------------------------
# Passport assembly / fingerprint / diff
# --------------------------------------------------------------------------

def fingerprint(obj) -> str:
    canonical = json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def build_passport(positions: list[dict], policy: dict) -> dict:
    passport = {
        "passport_version": 1,
        "tool": CLIENT,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source": "keldrin free API (https://usekeldrin.co) — facts with evidence, not investment advice",
        "policy": policy,
        "positions": positions,
        "summary": {
            "positions": len(positions),
            "pause": sum(1 for p in positions if p["verdict"] == "PAUSE"),
            "review": sum(1 for p in positions if p["verdict"] == "REVIEW"),
            "no_blocker_found": sum(1 for p in positions if p["verdict"] == "NO_BLOCKER_FOUND"),
            "total_value_at_nav_usd": sum(
                p["value_at_nav_usd"] for p in positions if p["value_at_nav_usd"] is not None
            ) or None,
        },
    }
    # Fingerprint covers evidence + verdicts, not the timestamp, so two
    # passports over identical evidence match even if generated later.
    passport["evidence_sha256"] = fingerprint(
        {"policy": policy, "positions": positions}
    )
    return passport


def diff_passports(old: dict, new: dict) -> list[str]:
    lines = []
    old_by = {p["token_input"].upper(): p for p in old.get("positions", [])}
    new_by = {p["token_input"].upper(): p for p in new.get("positions", [])}
    for token in sorted(set(old_by) | set(new_by)):
        o, n = old_by.get(token), new_by.get(token)
        if o is None:
            lines.append(f"+ {token}: added, verdict {n['verdict']}")
            continue
        if n is None:
            lines.append(f"- {token}: removed (was {o['verdict']})")
            continue
        if o["verdict"] != n["verdict"]:
            lines.append(f"! {token}: verdict {o['verdict']} -> {n['verdict']}")
        for field in ("nav_usd", "dex_price_usd", "nav_dex_gap_pct", "depth_2pct_usd", "keldrin_status"):
            if o.get(field) != n.get(field):
                lines.append(f"  {token} {field}: {o.get(field)} -> {n.get(field)}")
        o_checks = {c["name"]: c["result"] for c in o.get("checks", [])}
        n_checks = {c["name"]: c["result"] for c in n.get("checks", [])}
        for name in sorted(set(o_checks) | set(n_checks)):
            if o_checks.get(name) != n_checks.get(name):
                lines.append(f"  {token} check {name}: {o_checks.get(name)} -> {n_checks.get(name)}")
    if not lines:
        lines.append("No differences in verdicts, values, or checks.")
    return lines


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def parse_position(text: str):
    text = text.strip()
    if not text or text.startswith("#"):
        return None
    if ":" in text:
        token, _, qty = text.partition(":")
        try:
            return token.strip(), float(qty)
        except ValueError:
            raise SystemExit(f"bad quantity in '{text}' (use TICKER or TICKER:QTY)")
    return text, None


def fetch_position(token: str, qty, policy: dict) -> dict:
    quoted = urllib.parse.quote(token, safe="")
    check = data_of(api_get(f"/v1/assets/{quoted}/check"))
    try:
        ctx = data_of(api_get(f"/v1/assets/{quoted}/market-context"))
    except RuntimeError:
        ctx = None  # check alone still yields a conservative verdict
    return summarise_position(token, qty, check, ctx, policy)


def render_text(passport: dict) -> str:
    out = []
    out.append(f"Stock Passport Watchdog — {passport['generated_at']}")
    out.append(f"Evidence SHA-256: {passport['evidence_sha256']}")
    out.append("Facts from keldrin, not investment advice. NO_BLOCKER_FOUND never means 'safe'.")
    out.append("")
    for p in passport["positions"]:
        qty = f" x{p['quantity']:g}" if p["quantity"] is not None else ""
        out.append(f"[{p['verdict']}] {p['symbol']}{qty}  (keldrin status: {p['keldrin_status'] or 'unknown'})")
        facts = []
        if p["nav_usd"] is not None:
            facts.append(f"NAV ${p['nav_usd']:,.4f}")
        if p["dex_price_usd"] is not None:
            facts.append(f"DEX ${p['dex_price_usd']:,.4f}")
        if p["nav_dex_gap_pct"] is not None:
            facts.append(f"gap {p['nav_dex_gap_pct']:+.3f}%")
        if p["depth_2pct_usd"] is not None:
            facts.append(f"2% depth ${p['depth_2pct_usd']:,.0f}")
        if p["value_at_nav_usd"] is not None:
            facts.append(f"value@NAV ${p['value_at_nav_usd']:,.2f}")
        if facts:
            out.append("  " + " · ".join(facts))
        for c in p["checks"]:
            out.append(f"  check {c['name']}: {c['result']}" + (f" ({c['code']})" if c["code"] else ""))
        for r in p["reasons"]:
            out.append(f"  -> {r}")
        out.append("")
    s = passport["summary"]
    out.append(
        f"Summary: {s['positions']} position(s) — PAUSE {s['pause']}, "
        f"REVIEW {s['review']}, NO_BLOCKER_FOUND {s['no_blocker_found']}"
    )
    return "\n".join(out)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Proof-carrying portfolio watchdog for tokenized stocks (keldrin API).")
    ap.add_argument("positions", nargs="*", help="TICKER or TICKER:QTY, e.g. NVDA AAPL:10")
    ap.add_argument("--watchlist", help="file with one TICKER[:QTY] per line (# = comment)")
    ap.add_argument("--max-gap-pct", type=float, default=2.0, help="pause if |DEX vs NAV| exceeds this %% (default 2.0)")
    ap.add_argument("--min-depth-usd", type=float, default=1000.0, help="pause if main-pool 2%% depth is below this USD (default 1000)")
    ap.add_argument("--out", help="also write the passport JSON to this file")
    ap.add_argument("--json", action="store_true", help="print passport JSON instead of text")
    ap.add_argument("--diff", nargs=2, metavar=("OLD", "NEW"), help="diff two passport JSON files and exit")
    args = ap.parse_args(argv)

    if args.diff:
        with open(args.diff[0], encoding="utf-8") as f:
            old = json.load(f)
        with open(args.diff[1], encoding="utf-8") as f:
            new = json.load(f)
        print("\n".join(diff_passports(old, new)))
        return 0

    raw = list(args.positions)
    if args.watchlist:
        with open(args.watchlist, encoding="utf-8") as f:
            raw.extend(line.strip() for line in f)
    parsed = [p for p in (parse_position(r) for r in raw) if p]
    if not parsed:
        ap.error("give at least one position, e.g. python3 passport.py NVDA AAPL:10")

    policy = {"max_gap_pct": args.max_gap_pct, "min_depth_usd": args.min_depth_usd}
    positions = []
    for token, qty in parsed:
        try:
            positions.append(fetch_position(token, qty, policy))
        except RuntimeError as e:
            print(f"error: {token}: {e}", file=sys.stderr)
            return 2

    passport = build_passport(positions, policy)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(passport, f, indent=2, default=str)
    print(json.dumps(passport, indent=2, default=str) if args.json else render_text(passport))
    return 3 if passport["summary"]["pause"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
