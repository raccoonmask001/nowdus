"""Website for people: the live order book, recent trades, the miners' scores, and buying with a
browser wallet (any EIP-1193 wallet, such as MetaMask).

The page makes the trade's secret in the browser and keeps it there (and in the browser's
storage, to continue after a reload) until it reveals it on Bittensor, when it is public anyway.
The wallet signs every order and transaction; this service has no key. It builds the
transactions the page asks the wallet to send, and checks the filler's bond and lock for the
page before it locks and before it reveals. The page trusts the host that serves it, as any web
page does; agents use services/agent.py, which checks everything itself.

  GET  /                       the page (web/index.html, web/ui.js, web/app.js)
  GET  /api/config             chains, chain ids, contracts and coins
  GET  /api/orders[/ID]        from the gateway
  POST /api/orders             a signed order, passed on to the gateway as it is
  GET  /api/ss58/ADDRESS       an ss58 address as a 0x public key (checksum checked)
  GET  /api/miners             the miners' scores and weights in the validators' window (cached)
  POST /api/buy/ID/STEP        {"buyer": address}; STEP: bond, lock, reveal, deliver, settle.
                               {"ready": false, "why": ...} to wait, {"stop": true, "why": ...} to
                               give up, or {"ready": true, "txs": [...]} for the wallet to send

Usage: web.py [--port 18100]
"""

from __future__ import annotations

import argparse
import json
import re
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import hashlock as H
import identity
import subnets
from common import CONFIG, MAX_BODY, ROOT, b32, gateway_url, http, hx, log

from bittensor.evm.addresses import ss58_to_pubkey
from nowdus import BT, calldata, selector

NAME = "web"
WEB = ROOT / "web"
STATIC = {"/": ("index.html", "text/html; charset=utf-8"), "/app.js": ("app.js", "text/javascript; charset=utf-8"),
          "/ui.js": ("ui.js", "text/javascript; charset=utf-8")}
MINERS_EVERY_S = 30
_miners: dict = {"t": 0, "miners": [], "error": "not scored yet"}
_chain_ids: dict[str, int] = {}


def chain_id(chain: str) -> int:
    if chain not in _chain_ids:
        _chain_ids[chain] = int(H.evm(chain).rpc_result("eth_chainId", []), 16)
    return _chain_ids[chain]


def tx(chain: str, to: str, sig: str, args: tuple, value: int = 0) -> dict:
    return {"chain": chain, "chainId": hex(chain_id(chain)), "to": to, "data": "0x" + calldata(sig, args).hex(),
            "value": hex(value), "what": sig.split("(")[0]}


# ---------- reads ----------

def config(_m, _b):
    dep = H.deployment()
    chains = {"bittensor": {"chain_id": chain_id("bittensor"), "rpc": CONFIG["bittensor_rpc"], "native": "TAO",
                            "decimals": 18}}
    for name, c in dep["chains"].items():
        cc = H._chain_config(name)
        chains[name] = {"chain_id": chain_id(name), "rpc": cc["rpc"], "native": cc["native"],
                        "tokens": {sym: {"address": addr, "decimals": H.decimals(name, sym)}
                                   for sym, addr in c["tokens"].items()}}
    return 200, {"chains": chains, "hashpayin": dep["hashpayin"], "escrows": {n: H.escrow(dep, n) for n in dep["chains"]},
                 "service_netuid": dep.get("netuid"), "our_netuid": identity.NETUID,
                 "max_usd": CONFIG["limits"]["max_usd"], "fee_bps": CONFIG["escrow"]["fee_bps"]}


def orders(_m, _b):
    return http("GET", gateway_url("/orders"))


def order(m, _b):
    return http("GET", gateway_url(f"/orders/{m.group(1)}"))


def post_order(_m, b: dict):
    return http("POST", gateway_url("/orders"), b)


def ss58(m, _b):
    try:
        return 200, {"hex": "0x" + ss58_to_pubkey(m.group(1))[2:]}
    except Exception:
        return 400, {"error": "not a valid ss58 address"}


def miners(_m, _b):
    return 200, _miners


def score_loop() -> None:
    import scoring
    window = CONFIG.get("validator", {}).get("window_blocks", 7200)
    while True:
        try:
            head = BT.block_number()
            r = scoring.score(None, bt_from=max(0, head - window), bt_to=head)
            rows = [{"name": e["name"], "uid": e.get("uid"), "fills": e["fills"], "usd": round(e["usd"], 2),
                     "score": e["score"], "weight": e["weight"]} for e in r["weights"].values()]
            trades = [{k: f.get(k) for k in ("kind", "lock_kind", "netuid", "chain", "token", "usd", "filler_name",
                                              "improvement_pct", "seconds", "credit", "score", "delivery_block")}
                      for f in r["fills"][-50:]]
            _miners.clear()
            _miners.update(t=time.time(), window=[max(0, head - window), head], netuid=identity.NETUID,
                           miners=sorted(rows, key=lambda x: -x["weight"]), trades=trades[::-1])
        except Exception as e:
            _miners.update(error=f"{type(e).__name__}: {e}")
            log(NAME, f"scoring failed: {e}")
        time.sleep(MINERS_EVERY_S)


# ---------- the buy steps ----------

def _awarded(oid: str, buyer: str) -> dict:
    st, o = http("GET", gateway_url(f"/orders/{oid}"))
    if st != 200:
        raise LookupError("no such order")
    if o["kind"] != "pay_in" or o["buyer"].lower() != buyer.lower():
        raise PermissionError("not this buyer's pay-in")
    if not o.get("award"):
        raise LookupError(f"not awarded ({o['status']})")
    return o


def buy_step(m, b: dict):
    oid, step = m.group(1), m.group(2)
    buyer = b["buyer"]
    try:
        o = _awarded(oid, buyer)
    except LookupError as e:
        return 200, {"ready": False, "why": str(e)}
    except PermissionError as e:
        return 403, {"error": str(e)}
    dep, a, chain = H.deployment(), o["award"], o["chain"]
    p, legs = H.plan(o), H.legs(dep, o)
    h = b32(o["hashlock"])
    bt_id = legs["counter"]["id"]
    if step == "bond":
        if o["status"] != "awarded":
            return 200, {"stop": True, "why": f"the order is {o['status']}"}
        err = H.bonds_fair(o, "customer") or subnets.order_risk(o)
        if err:
            return 200, {"stop": True, "why": err}
        args = H.bond_args(legs["counter"], H.bt_now() + p["lock_by"], p["customer_window"])
        return 200, {"ready": True, "txs": [tx("bittensor", H.contract(dep, "bittensor"), H.BOND_SIG, args,
                                               a["bonds"]["customer"])]}
    if step == "lock":
        if H.base_lock(dep, H.lock_id(buyer, h), chain)["exists"]:
            return 200, {"ready": True, "txs": [], "why": "already locked"}
        err = H.check_bond(dep, legs["customer"], a["bonds"]["counter"] * 9 // 10, p["counter_window"],
                           H.base_now(chain) + 2)
        if err:
            return 200, {"ready": False, "why": f"waiting for the filler's bond ({err})"}
        risk = subnets.order_risk(o)
        if risk:
            return 200, {"stop": True, "why": risk}
        deadline = H.base_now(chain) + p["customer_life"]
        calls = H.base_lock_calls(dep, o["token"], h, a["payee"], o["amount"], deadline, chain)
        return 200, {"ready": True, "txs": [tx(chain, to, sig, args, value) for to, sig, args, value in calls]}
    if step == "reveal":
        lk = H.bt_lock(dep, bt_id)
        if lk["state"] in ("revealed", "delivered"):
            return 200, {"ready": True, "done": True, "why": f"already {lk['state']}"}
        if lk["state"] == "none":
            return 200, {"ready": False, "why": "waiting for the filler's lock on Bittensor"}
        base = H.base_lock(dep, H.lock_id(buyer, h), chain)
        err = H.check_bt_lock(dep, bt_id, H.want_bt(o), p["safe"], base["deadline"] - p["margin"]) \
            or H.bond_binds(dep, legs["counter"])
        if err:
            return 200, {"stop": True, "why": f"the filler's lock is wrong: {err}"}
        if not H.wait_final(dep, "bittensor", bt_id, 0.5):
            return 200, {"ready": False, "why": "waiting for the filler's lock to be final"}
        if H.bt_now() > lk["deadline"] - p["safe"]:
            return 200, {"stop": True, "why": "too close to the filler's deadline to reveal safely"}
        prefix = selector("reveal(bytes32,bytes32)") + bt_id
        return 200, {"ready": True, "reveal": {"chain": "bittensor", "chainId": hex(chain_id("bittensor")),
                                               "to": dep["hashpayin"], "data_prefix": "0x" + prefix.hex(),
                                               "value": "0x0", "what": "reveal"}}
    if step == "deliver":
        st = H.bt_lock(dep, bt_id)["state"]
        if st == "delivered":
            d = H.delivery(dep, bt_id)
            return 200, {"ready": True, "done": True, "delivered": d["out"] if d else None}
        if st != "revealed":
            return 200, {"ready": False, "why": f"the lock is {st}"}
        return 200, {"ready": True, "txs": [tx("bittensor", dep["hashpayin"], "deliver(bytes32)", (bt_id,))]}
    if step == "settle":
        bid = H.bond_id(buyer, bt_id)
        c = H.contract(dep, "bittensor")
        if H.call_error(BT, c, buyer, "settleBond(bytes32)", (bid,)):
            return 200, {"ready": True, "txs": [], "why": "no bond due (paid out already, or not yet)"}
        return 200, {"ready": True, "txs": [tx("bittensor", c, "settleBond(bytes32)", (bid,))]}
    return 404, {"error": "no such step"}


ROUTES = [
    ("GET", r"/api/config", config),
    ("GET", r"/api/orders", orders),
    ("GET", r"/api/orders/(\w+)", order),
    ("POST", r"/api/orders", post_order),
    ("GET", r"/api/ss58/(\w+)", ss58),
    ("GET", r"/api/miners", miners),
    ("POST", r"/api/buy/(\w+)/(bond|lock|reveal|deliver|settle)", buy_step),
]


class Handler(BaseHTTPRequestHandler):
    def _send(self, status: int, data: bytes, ctype: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; connect-src *; style-src 'self' 'unsafe-inline'")
        self.end_headers()
        self.wfile.write(data)

    def _do(self, method: str) -> None:
        path = self.path.split("?")[0]
        if method == "GET" and path in STATIC:
            f, ctype = STATIC[path]
            return self._send(200, (WEB / f).read_bytes(), ctype)
        body = {}
        if method == "POST":
            n = int(self.headers.get("Content-Length") or 0)
            if not 0 <= n <= MAX_BODY:
                return self._json(413, {"error": "body too large"})
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                body = None
            if not isinstance(body, dict):
                return self._json(400, {"error": "the body must be a JSON object"})
        for m, rx, fn in ROUTES:
            mt = re.fullmatch(rx, path)
            if m == method and mt:
                try:
                    return self._json(*fn(mt, body))
                except (KeyError, ValueError, TypeError) as e:
                    return self._json(400, {"error": f"bad request: {type(e).__name__}: {e}"})
                except Exception as e:
                    log(NAME, f"error on {method} {path}: {e}\n{traceback.format_exc()}")
                    return self._json(500, {"error": "internal error"})
        return self._json(404, {"error": "not found"})

    def _json(self, status: int, out) -> None:
        self._send(status, json.dumps(out, default=hx).encode(), "application/json")

    def do_GET(self):  # noqa: N802
        self._do("GET")

    def do_POST(self):  # noqa: N802
        self._do("POST")

    def log_message(self, *a):
        pass


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--host", default=CONFIG.get("web", {}).get("host", "127.0.0.1"))
    ap.add_argument("--port", type=int, default=CONFIG.get("web", {}).get("port", 18100))
    a = ap.parse_args()
    threading.Thread(target=score_loop, daemon=True).start()
    httpd = ThreadingHTTPServer((a.host, a.port), Handler)
    log(NAME, f"listening on http://{a.host}:{a.port}")
    httpd.serve_forever()


if __name__ == "__main__":
    main()
