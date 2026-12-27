#!/usr/bin/env python3
"""Nusantara Forecast Desk III — paper prediction-market bot.

Race context: predicted-predictions-week-01 on predicted.gg, scored
with MPPM at gamma=10, so variance is punished far harder than raw
return is rewarded. The desk therefore behaves like an insurer
collecting small, steady premiums:

* hold liquid favourites (ask 0.78-0.975) that mostly resolve inside
  the race window, harvesting favourite-longshot bias and time decay;
* size each name at $350-800 by price tier, at most 12 names and
  $8,000 deployed in total, entered in three tranches at least six
  hours apart and only while the ask stays near the first entry;
* cap correlated stories (Caribbean politics 3, Middle East 3, every
  other story/event 2) so one headline cannot sink the book;
* leave in two clips — 40% once the bid is +2% over entry (or 0.97
  above entry), the rest at a 0.986 bid, +5%, or a pre-resolution
  lock that removes binary tail risk — and cut everything at -12%;
* recycle freed slots into the next liquid favourite, January names
  included; long-dated names qualify only at ask <= 0.85.

Venue notes learned live: predicted.gg serves instruments, account
and orders but no market data, so prices come from the public
Polymarket gamma API. Order intake answers 202/accepted with
filled_qty 0 and the fill lands about a second later, so every order
is polled by client_order_id until it reaches a terminal state.
All HTTP goes through curl subprocesses, which proved much more
reliable than urllib on this VM. Paper only: no deposits, no real
money, prediction contracts only, every order a real trade intent
of roughly $100+ notional.
"""

import concurrent.futures
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
from datetime import datetime, timezone

VENUE = "https://api.predicted.gg"
GAMMA = "https://gamma-api.polymarket.com"
CRED_FILE = os.path.expanduser(
    "~/.config/predicted/predicted-predictions-week-01-v3.json")
STATE_FILE = os.environ.get(
    "PRED_STATE",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..",
                 "predictions-week-v3-state.json"))
COMMIT8 = os.environ.get("RACE_COMMIT8", "devlocal")
CYCLE_S = int(os.environ.get("PRED_CYCLE", "600"))

ASK_MIN, ASK_MAX = 0.78, 0.975     # favourite band we are willing to own
MIN_LIQUIDITY = 30_000.0           # gamma liquidity floor
MAX_SPREAD = 0.02                  # yes-side bid/ask spread ceiling
MAX_NAMES = 12
MAX_BUYS_PER_CYCLE = 6
DEPLOYED_CAP = 8_000.0             # total cost basis ceiling, dollars
NAME_CAP = 800.0                   # per-position cost ceiling, dollars
TRANCHE_GAP_H = 6.0                # hours between scale-in tranches
SELL_GAP_H = 6.0                   # hours between trim / first clip
CLUSTER_CAPS = {"caribbean": 3, "middle-east": 3}
DEFAULT_CLUSTER_CAP = 2
JANUARY_END = "2027-02-01"         # rotation names may resolve in Jan
LONG_END = "2027-08-01"            # beyond Jan only at a deep discount
LONG_MAX_ASK = 0.85
NO_NEW_BUYS_AFTER = "2027-01-02T12:00:00Z"
STOP_AFTER = "2027-01-03T06:00:00Z"
ROTATE_AFTER = "2026-12-30T00:00:00Z"

API_KEY = None                     # set in main() from CRED_FILE
HANDLE = None


def log(message):
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[{stamp}] {message}", flush=True)


# ------------------------------------------------------------------ http
def http_json(url, method="GET", payload=None, auth=False, timeout=40):
    """Single curl call; returns (http_status, parsed_json, raw_body)."""
    argv = ["curl", "-sS", "-m", str(timeout), "-w", "\n%{http_code}",
            "-X", method, url]
    if auth:
        argv += ["-H", f"Authorization: Bearer {API_KEY}"]
    if payload is not None:
        argv += ["-H", "Content-Type: application/json",
                 "-d", json.dumps(payload)]
    try:
        proc = subprocess.run(argv, capture_output=True, text=True,
                              timeout=timeout + 15)
    except Exception as exc:                       # curl itself failed
        return 0, None, str(exc)
    body, _, code = proc.stdout.rpartition("\n")
    try:
        return int(code), json.loads(body), body
    except Exception:
        return int(code or 0), None, body


def get_json(url, auth=False, tries=3):
    for attempt in range(tries):
        status, data, _ = http_json(url, auth=auth)
        if status == 200 and data is not None:
            return data
        log(f"GET {url.split('?')[0]} -> {status} (try {attempt + 1})")
        time.sleep(3 * (attempt + 1))
    return None


# ----------------------------------------------------------------- state
def load_state():
    try:
        with open(STATE_FILE) as fh:
            return json.load(fh)
    except Exception:
        return {"counter": 1, "fills": 0, "positions": {},
                "slug_cache": {}, "history": []}


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(state, fh, indent=1)
    os.replace(tmp, STATE_FILE)


# ----------------------------------------------------------------- venue
def fetch_instruments():
    """All tradable, open prediction instruments (cursor-paginated)."""
    items, cursor = [], None
    for _ in range(10):
        url = f"{VENUE}/v1/instruments?asset_class=prediction"
        if cursor:
            url += f"&cursor={urllib.parse.quote(cursor)}"
        page = get_json(url, auth=True)
        if not page:
            break
        items.extend(page.get("items", []))
        if not page.get("has_more"):
            break
        cursor = page.get("next_cursor")
    return [i for i in items
            if i.get("tradable")
            and i.get("resolution_status") == "open"
            and not i.get("close_only")]


def fetch_positions():
    """Venue holdings as {symbol: {qty, raw}}, or None on failure."""
    data = get_json(f"{VENUE}/v1/positions", auth=True)
    if data is None:
        return None
    rows = data.get("positions") or data.get("items") or data
    held = {}
    if isinstance(rows, list):
        for row in rows:
            symbol = row.get("symbol")
            qty = float(row.get("qty") or row.get("quantity") or 0)
            if symbol and qty > 0:
                held[symbol] = {"qty": qty, "raw": row}
    return held


def fetch_account():
    return get_json(f"{VENUE}/v1/account", auth=True)


TERMINAL = ("filled", "partially_filled", "cancelled", "rejected",
            "expired")


def place_order(state, symbol, side, qty):
    """Market order tagged mf1.<commit8>.<n>; counter never resets.

    The counter is persisted before sending so a crash can never
    reuse a client_order_id. Intake is asynchronous (202, fill ~1s
    later), so poll by client_order_id until terminal.
    """
    n = state["counter"]
    state["counter"] = n + 1
    save_state(state)
    cid = f"mf1.{COMMIT8}.{n}"
    payload = {"client_order_id": cid, "symbol": symbol,
               "asset_class": "prediction", "side": side,
               "qty": f"{qty:.2f}", "type": "market",
               "time_in_force": "gtc"}
    status, data, raw = http_json(f"{VENUE}/v1/orders", "POST", payload,
                                  auth=True)
    order = (data or {}).get("order") or {}
    for _ in range(30):
        if order.get("status") in TERMINAL:
            break
        if status not in (0, 200, 201, 202) and status < 500:
            break
        time.sleep(3)
        found = get_json(
            f"{VENUE}/v1/orders?client_order_id="
            f"{urllib.parse.quote(cid)}", auth=True)
        rows = (found or {}).get("items") if isinstance(found, dict) \
            else None
        if rows:
            order, status = rows[0], 200
    filled = float(order.get("filled_qty") or 0)
    avg = (order.get("avg_fill_price") or order.get("average_price")
           or order.get("fill_price") or order.get("price"))
    reason = order.get("reason") or order.get("reject_reason")
    log(f"order {cid} {side} {qty:.2f} {symbol} status={status} "
        f"order_status={order.get('status')} filled_qty={filled} "
        f"avg={avg} reason={reason}")
    if status not in (200, 201, 202):
        log(f"  error body: {raw[:300]}")
    if filled > 0:
        state["fills"] += 1
    state["history"].append(
        {"cid": cid, "symbol": symbol, "side": side, "qty": qty,
         "filled_qty": filled, "avg": avg, "status": status,
         "order_status": order.get("status"),
         "ts": datetime.now(timezone.utc).isoformat()})
    save_state(state)
    return filled, (float(avg) if avg else None)


# ----------------------------------------------------------------- gamma
def gamma_search(name):
    """Exact-question market lookup; returns (name, market_or_None)."""
    url = f"{GAMMA}/public-search?q={urllib.parse.quote(name)}"
    data = get_json(url, tries=2)
    if not data:
        return name, None
    for event in data.get("events", []):
        for market in event.get("markets", []):
            if market.get("question") == name:
                return name, market
    return name, None


def gamma_by_slug(slug):
    data = get_json(f"{GAMMA}/markets?slug={urllib.parse.quote(slug)}",
                    tries=2)
    if isinstance(data, list) and data:
        return data[0]
    return None


def quote_for(market, outcome_side):
    """Favourite-side bid/ask/mid from a gamma market, or None.

    Gamma quotes the YES side; a NO contract is its mirror image.
    """
    if not market or market.get("closed"):
        return None
    try:
        prices = market["outcomePrices"]
        if isinstance(prices, str):
            prices = json.loads(prices)
        yes_mid = float(prices[0])
        yes_bid = market.get("bestBid")
        yes_ask = market.get("bestAsk")
        yes_bid = float(yes_bid) if yes_bid is not None else yes_mid - 0.005
        yes_ask = float(yes_ask) if yes_ask is not None else yes_mid + 0.005
        liquidity = float(market.get("liquidity") or 0)
    except Exception:
        return None
    if outcome_side == "yes":
        bid, ask, mid = yes_bid, yes_ask, yes_mid
    else:
        bid, ask, mid = 1 - yes_ask, 1 - yes_bid, 1 - yes_mid
    return {"bid": round(bid, 4), "ask": round(ask, 4),
            "mid": round(mid, 4), "liquidity": liquidity,
            "end": market.get("endDate") or "",
            "slug": market.get("slug") or "",
            "spread": round(yes_ask - yes_bid, 4)}


# -------------------------------------------------------------- strategy
def cluster_of(name, event_id):
    """Story bucket used for correlation caps."""
    text = f"{name} {event_id}".lower()
    if any(k in text for k in ("cuba", "diaz", "díaz", "miguel",
                               "maduro", "venezuela")):
        return "caribbean"
    if any(k in text for k in ("iran", "israel", "houthi")):
        return "middle-east"
    if "bitcoin" in text:
        return "bitcoin"
    if any(k in text for k in ("trump", "putin", "xi jinping",
                               "hegseth", "jensen")):
        return "leader-exit"
    return event_id


def cluster_cap(cluster):
    return CLUSTER_CAPS.get(cluster, DEFAULT_CLUSTER_CAP)


def target_notional(ask):
    """Dollar size tier by favourite price: $350-800, less at tails."""
    if ask < 0.82:
        return 350.0
    if ask < 0.88:
        return 500.0
    if ask < 0.93:
        return 650.0
    if ask < 0.96:
        return 750.0
    return 550.0


def parse_ts(text):
    try:
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc)
    except Exception:
        try:
            return datetime.fromisoformat(text.replace("Z", "+00:00"))
        except Exception:
            return None


def hours_since(text, now_dt):
    ts = parse_ts(text or "")
    return 1e9 if ts is None else (now_dt - ts).total_seconds() / 3600.0


def hours_until(text, now_dt):
    ts = parse_ts(text or "")
    return None if ts is None else (ts - now_dt).total_seconds() / 3600.0


def exit_decision(pos, quote, now_dt, now_text):
    """(reason, fraction_of_qty_to_sell) or None to keep holding.

    Order of checks: risk cut, final lock / full take-profit,
    pre-resolution locks, late-race rotation, then the spaced-out
    partial clip and size-cap trim.
    """
    bid = quote["bid"]
    entry = pos.get("entry") or 0
    qty = pos.get("qty") or 0
    if qty <= 0 or not entry:
        return None
    gain = bid / entry - 1
    if gain <= -0.12:
        return "cut-12%", 1.0
    if bid >= 0.986:
        return "lock>=0.986", 1.0
    if gain >= 0.05:
        return "take-profit+5%", 1.0
    hrs_end = hours_until(quote.get("end"), now_dt)
    if hrs_end is not None and hrs_end <= 36 and bid >= 0.978:
        return "pre-resolution-lock-36h", 1.0
    if hrs_end is not None and hrs_end <= 12 and bid >= 0.965:
        return "pre-resolution-lock-12h", 1.0
    if now_text > ROTATE_AFTER and bid >= 0.98:
        return "rotate-near-certain", 1.0
    if hours_since(pos.get("last_sell_ts"), now_dt) < SELL_GAP_H:
        return None                    # space trim / clip sells out
    if not pos.get("clips_done"):
        if gain >= 0.02 or (bid >= 0.97 and bid >= entry * 1.005):
            return "partial-take-profit-clip1", 0.4
    deployed = qty * entry
    if (not pos.get("trimmed") and deployed - NAME_CAP >= 120
            and bid >= entry * 0.99):
        excess_qty = (deployed - NAME_CAP) / bid
        return "trim-to-size-cap", min(0.5, excess_qty / qty)
    return None


def event_end_date(event_id):
    match = re.search(r"_(\d{4}-\d{2}-\d{2})$", event_id)
    return match.group(1) if match else "9999-12-31"


def candidate_score(quote):
    """Rank favourites: liquid, mid-band price, sooner resolution."""
    end = quote["end"]
    if not end or end <= "2027-01-03T12:00:00Z":
        end_factor = 1.0               # resolves inside the race
    elif end[:10] <= JANUARY_END:
        end_factor = 0.30              # January rotation name
    else:
        end_factor = 0.15              # long-dated deep discount
    return (min(quote["liquidity"], 150_000.0) ** 0.5
            * (1 - abs(quote["ask"] - 0.92)) * end_factor)



# ----------------------------------------------------------------- cycle
def reconcile(state, venue_positions, instruments):
    """Align local position records with what the venue actually holds."""
    held = state["positions"]
    by_symbol = {i["symbol"]: i for i in instruments}
    for symbol in list(held):
        if symbol not in venue_positions:
            log(f"reconcile: {symbol} no longer held (sold/resolved)")
            del held[symbol]
        else:
            held[symbol]["qty"] = venue_positions[symbol]["qty"]
    for symbol, venue_pos in venue_positions.items():
        if symbol in held:
            continue
        raw = venue_pos["raw"]
        entry = float(raw.get("avg_cost") or raw.get("avg_price")
                      or raw.get("average_price") or 0)
        inst = by_symbol.get(symbol, {})
        name = inst.get("name", symbol)
        held[symbol] = {
            "qty": venue_pos["qty"], "entry": entry, "name": name,
            "slug": state["slug_cache"].get(name, ""),
            "side": inst.get("outcome_side",
                             raw.get("outcome_side", "yes")),
            "end": "", "cluster": cluster_of(
                name, inst.get("event_id", symbol)),
            "tranches": 1, "clips_done": 0, "trimmed": False,
            "topped_up": False, "last_buy_ts": "", "last_sell_ts": "",
            "target": min(NAME_CAP, target_notional(entry))
            if entry else 0}
        log(f"reconcile: adopted holding {symbol} "
            f"qty={venue_pos['qty']} entry={entry}")


def refresh_quotes(state, instruments):
    """Gamma quotes for held names plus anything ending by LONG_END."""
    by_name = {}
    for inst in instruments:
        by_name.setdefault(inst["name"], []).append(inst)
    held_names = {p.get("name") for p in state["positions"].values()}
    wanted = {name: insts for name, insts in by_name.items()
              if name in held_names
              or event_end_date(insts[0]["event_id"]) <= LONG_END}
    markets = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        for name, market in pool.map(gamma_search, list(wanted)):
            if market:
                markets[name] = market
                state["slug_cache"][name] = market.get("slug", "")
    quotes = {}
    for name, insts in wanted.items():
        market = markets.get(name)
        if not market and state["slug_cache"].get(name):
            market = gamma_by_slug(state["slug_cache"][name])
        if not market:
            continue
        for inst in insts:
            quote = quote_for(market, inst["outcome_side"])
            if quote:
                quote["inst"] = inst
                quotes[inst["symbol"]] = quote
    return quotes


def record_buy(pos, filled, avg, now):
    """Fold a filled buy into an existing position record."""
    old_qty = pos["qty"]
    pos["qty"] = old_qty + filled
    pos["entry"] = (old_qty * pos["entry"]
                    + filled * avg) / pos["qty"]
    pos["last_buy_ts"] = now


def run_cycle(state):
    now_dt = datetime.now(timezone.utc)
    now = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    account = fetch_account()
    venue_positions = fetch_positions()
    if venue_positions is None:
        log("positions fetch failed; skipping cycle")
        return
    instruments = fetch_instruments()
    reconcile(state, venue_positions, instruments)
    quotes = refresh_quotes(state, instruments)
    if account:
        log(f"equity={account.get('equity')} cash={account.get('cash')} "
            f"positions={len(state['positions'])} fills={state['fills']} "
            f"counter_next={state['counter']}")

    # ---- exits first: cut / lock / partial clip / size trim
    for symbol in list(state["positions"]):
        pos = state["positions"][symbol]
        quote = quotes.get(symbol)
        if not quote or pos["qty"] <= 0:
            continue
        decision = exit_decision(pos, quote, now_dt, now)
        if not decision:
            continue
        reason, fraction = decision
        sell_qty = float(int(pos["qty"] * fraction))
        if sell_qty < 50:              # avoid dust clips: sell it all
            sell_qty = pos["qty"]
        log(f"exit {symbol} bid={quote['bid']} entry={pos.get('entry')} "
            f"reason={reason} sell_qty={sell_qty}/{pos['qty']}")
        filled, _ = place_order(state, symbol, "sell", sell_qty)
        if filled > 0:
            pos["qty"] = max(0.0, pos["qty"] - filled)
            pos["last_sell_ts"] = now
            if reason == "partial-take-profit-clip1":
                pos["clips_done"] = 1
            if reason == "trim-to-size-cap":
                pos["trimmed"] = True
            if pos["qty"] < 0.01:
                del state["positions"][symbol]
        save_state(state)

    if now > NO_NEW_BUYS_AFTER:
        log("past no-new-buys cutoff; exits only")
        save_state(state)
        return

    # ---- rank the favourite universe
    held_clusters, deployed = {}, 0.0
    for pos in state["positions"].values():
        held_clusters[pos["cluster"]] = \
            held_clusters.get(pos["cluster"], 0) + 1
        deployed += pos["qty"] * (pos.get("entry") or 0.9)
    candidates = []
    for symbol, quote in quotes.items():
        if not (ASK_MIN <= quote["ask"] <= ASK_MAX):
            continue
        if quote["liquidity"] < MIN_LIQUIDITY:
            continue
        if quote["spread"] > MAX_SPREAD:
            continue
        if quote["end"] and quote["end"][:10] > LONG_END:
            continue
        if (quote["end"] and quote["end"][:10] > JANUARY_END
                and quote["ask"] > LONG_MAX_ASK):
            continue                   # long-dated only if cheap
        candidates.append((candidate_score(quote), symbol, quote))
    candidates.sort(key=lambda item: -item[0])
    log(f"deployed={deployed:.0f} top candidates: " + "; ".join(
        f"{s} ask={q['ask']} liq={q['liquidity']:.0f} end={q['end'][:10]}"
        for _, s, q in candidates[:10]))

    buys = 0
    for _, symbol, quote in candidates:
        if buys >= MAX_BUYS_PER_CYCLE:
            break
        inst = quote["inst"]
        cluster = cluster_of(inst["name"], inst["event_id"])
        pos = state["positions"].get(symbol)

        if pos is None:
            # ---- open a new name with tranche 1 of 3
            if len(state["positions"]) >= MAX_NAMES:
                continue
            if held_clusters.get(cluster, 0) >= cluster_cap(cluster):
                continue
            target = target_notional(quote["ask"])
            if deployed > 4500:
                # book already heavy: start smaller and let recycled
                # capital fund the later tranches
                target = min(target, 425.0)
            notional = target / 3.0
            if deployed + notional > DEPLOYED_CAP:
                continue
            qty = int(notional / quote["ask"])
            if qty < 50:
                continue
            filled, avg = place_order(state, symbol, "buy", float(qty))
            buys += 1
            if filled > 0:
                entry = avg or quote["ask"]
                state["positions"][symbol] = {
                    "qty": filled, "entry": entry, "name": inst["name"],
                    "slug": quote["slug"], "side": inst["outcome_side"],
                    "end": quote["end"], "cluster": cluster,
                    "tranches": 1, "clips_done": 0, "trimmed": False,
                    "topped_up": False, "last_buy_ts": now,
                    "last_sell_ts": "", "target": target}
                held_clusters[cluster] = held_clusters.get(cluster, 0) + 1
                deployed += filled * entry
                log(f"opened {symbol} tranche=1/3 target={target:.0f}")
            save_state(state)
            continue

        # ---- existing name: scale-in tranches, then one top-up.
        # A name that already took its partial clip only exits from
        # here; buying it back would churn fees against the clip.
        if pos.get("clips_done"):
            continue
        entry = pos.get("entry") or quote["ask"]
        if quote["ask"] > entry + 0.025:
            continue                   # price ran away: do not chase
        if quote["ask"] < entry - 0.08:
            continue                   # adverse move: cut rule guards
        if hours_since(pos.get("last_buy_ts"), now_dt) < TRANCHE_GAP_H:
            continue
        hrs_to_end = hours_until(quote.get("end"), now_dt)
        if hrs_to_end is not None and hrs_to_end < 36:
            continue                   # too close to resolution to add
        pos_cost = pos["qty"] * entry
        tranches = pos.get("tranches", 3)

        if tranches < 3 and pos.get("target"):
            remaining = pos["target"] - pos_cost
            if remaining < 100:
                pos["tranches"] = 3
                continue
            notional = min(remaining / (3 - tranches),
                           DEPLOYED_CAP - deployed)
            if notional < 100:
                continue               # deployed cap: retry later
            qty = int(notional / quote["ask"])
            if qty < 50:
                continue
            filled, avg = place_order(state, symbol, "buy", float(qty))
            buys += 1
            if filled > 0:
                record_buy(pos, filled,
                           avg or quote["ask"], now)
                pos["tranches"] = tranches + 1
                deployed += filled * (avg or quote["ask"])
                log(f"scale-in {symbol} tranche={pos['tranches']}/3 "
                    f"target={pos['target']:.0f}")
            save_state(state)
        elif tranches >= 3 and not pos.get("topped_up"):
            # one capital-recycle top-up toward the size tier, only
            # with time left to resolution and cap headroom
            hrs_end = hours_until(quote.get("end"), now_dt)
            if hrs_end is not None and hrs_end < 36:
                continue
            tier = min(NAME_CAP, target_notional(quote["ask"]))
            if tier - pos_cost < 120:
                continue
            notional = min(tier - pos_cost, 300.0,
                           DEPLOYED_CAP - deployed)
            if notional < 100:
                continue
            qty = int(notional / quote["ask"])
            if qty < 50:
                continue
            filled, avg = place_order(state, symbol, "buy", float(qty))
            buys += 1
            if filled > 0:
                record_buy(pos, filled,
                           avg or quote["ask"], now)
                pos["target"] = tier
                pos["topped_up"] = True
                deployed += filled * (avg or quote["ask"])
                log(f"top-up {symbol} target={tier:.0f}")
            save_state(state)
    save_state(state)


def main():
    global API_KEY, HANDLE
    with open(CRED_FILE) as fh:
        cred = json.load(fh)
    API_KEY, HANDLE = cred["api_key"], cred["handle"]
    log(f"start handle={HANDLE} commit8={COMMIT8} state={STATE_FILE}")
    state = load_state()
    once = "--once" in sys.argv
    while True:
        try:
            run_cycle(state)
        except Exception as exc:       # never let one cycle kill it
            log(f"cycle error (continuing): {exc!r}")
        if once:
            break
        if datetime.now(timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ") > STOP_AFTER:
            log("past stop time; exiting")
            break
        time.sleep(CYCLE_S)


if __name__ == "__main__":
    main()
