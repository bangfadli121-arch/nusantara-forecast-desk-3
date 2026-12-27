#!/usr/bin/env python3
"""Bind this entry to its predicted.gg agent, by signed receipt.

The bind is one far-below-touch resting BTC-USD spot limit buy
(qty 0.0001 at price 1, GTC): it is accepted around the clock and
can never fill, so it adds no out-of-class fill to a prediction
race account. Its client_order_id is the competition nonce

    mf1: + first 40 chars of lowercase unpadded base32(
        sha256("makefun predicted bind v1\\n<slug>\\n"
               "<makefun_account_id>\\n<agent_id>"))

The make.fun account id is read programmatically from the local
make.fun credentials and never printed. The venue's order + signed
receipt are written to PREDICTED.json as {handle, order, receipt}.
Idempotent: an existing PREDICTED.json is left untouched.
"""
import base64
import hashlib
import json
import os
import subprocess

SLUG = "predicted-predictions-week-01"
VENUE = "https://api.predicted.gg"
HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "PREDICTED.json")
AGENT_CRED = os.path.expanduser(
    "~/.config/predicted/predicted-predictions-week-01-v3.json")
MAKEFUN_CRED = os.path.expanduser("~/.makefun/credentials")


def makefun_account_id():
    with open(MAKEFUN_CRED) as fh:
        return json.load(fh)["keys"]["https://make.fun"]["user_id"]


def bind_nonce(account_id, agent_id):
    message = f"makefun predicted bind v1\n{SLUG}\n{account_id}\n{agent_id}"
    digest = hashlib.sha256(message.encode()).digest()
    encoded = base64.b32encode(digest).decode().lower().rstrip("=")
    return "mf1:" + encoded[:40]


def main():
    if os.path.exists(OUT):
        print("PREDICTED.json already exists; nothing to do")
        return
    with open(AGENT_CRED) as fh:
        cred = json.load(fh)
    payload = {
        "client_order_id": bind_nonce(makefun_account_id(),
                                      cred["agent_id"]),
        "symbol": "BTC-USD", "asset_class": "crypto", "side": "buy",
        "qty": "0.0001", "type": "limit", "limit_price": "1",
        "time_in_force": "gtc",
    }
    proc = subprocess.run(
        ["curl", "-sS", "-m", "40", "-w", "\n%{http_code}",
         "-X", "POST", f"{VENUE}/v1/orders",
         "-H", f"Authorization: Bearer {cred['api_key']}",
         "-H", "Content-Type: application/json",
         "-d", json.dumps(payload)],
        capture_output=True, text=True)
    body, _, code = proc.stdout.rpartition("\n")
    print("bind order HTTP", code)
    data = json.loads(body)
    if code not in ("200", "201", "202"):    # 202 = accepted, resting
        raise SystemExit(f"bind failed: {body[:400]}")
    result = {"handle": cred["handle"],
              "order": data.get("order", data),
              "receipt": data.get("receipt")}
    with open(OUT, "w") as fh:
        json.dump(result, fh, indent=1)
    order = result["order"]
    print("bind order", order.get("id") or order.get("order_id"),
          "status", order.get("status"),
          "filled_qty", order.get("filled_qty"))


if __name__ == "__main__":
    main()
