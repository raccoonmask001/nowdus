"""Step 10h: the website (services/web.py and web/): the page's own buy code, run against the local
chains with a test wallet.

  W1  the page: served with a strict content policy; its config lists every chain and coin
  W2  a buy in the page's code (web/app.js, in Node): the wallet signs the order and every
      transaction, Gamma arrives in the buyer's deposit, the order settles; the secret was only in
      the browser's storage until the reveal
  W3  a closed tab: the page stops after locking; reopened, it continues from the browser's storage
      and delivers
  W4  a stranger asks for the buyer's steps: refused
  W5  the miners' table: filler-a's UID, its fills and its weight

The test wallet is a signer in this script: it signs with a local test key what the page asks
the wallet to sign, as a browser wallet would. Run after step0.sh. Usage: step10h.py [netuid]
"""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services"))

import harness as T  # noqa: E402
import step3h as S3H  # noqa: E402
from common import CONFIG, gateway_url, http, hx  # noqa: E402
from eth_account.messages import encode_defunct  # noqa: E402
from nowdus import (BT, OUTSIDE, RAO, ROOT, CheckFailed, ensure_hotkey, feed_price, gamma_deposit, pub,  # noqa: E402
                    say, section, ss58_of)

NETUID = T.NETUID
STAMP = time.strftime("%Y%m%d-%H%M%S")
RUN = ROOT / "runs" / f"step10h-{STAMP}"
PY = T.PY
WEB = f"http://{CONFIG['web']['host']}:{CONFIG['web']['port']}"
SIGNER_PORT = 18111
DONE = {"settled", "refunded", "no_counter_lock", "bad_counter_lock", "bad_lock", "expired", "unfilled"}

results = T.results
results.update(step="10h", flows={}, txs={}, page={})
dep = T.dep
signed_log: list[dict] = []


def chk(ok: bool, what: str) -> None:
    T.chk(ok, what)


def signer(acct) -> ThreadingHTTPServer:
    """The test wallet: signs what the page asks a wallet to sign, with `acct`."""
    chains = {int(BT.rpc_result("eth_chainId", []), 16): BT}
    chains.update({int(ev.rpc_result("eth_chainId", []), 16): ev for ev in OUTSIDE.values()})

    class H(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            j = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            try:
                m = j["method"]
                if m == "eth_accounts":
                    res = [acct.address]
                elif m == "personal_sign":
                    res = "0x" + acct.sign_message(encode_defunct(primitive=bytes.fromhex(j["params"][0][2:]))) \
                        .signature.hex().removeprefix("0x")
                    signed_log.append({"what": "personal_sign", "text": bytes.fromhex(j["params"][0][2:]).decode()})
                elif m == "eth_sendTransaction":
                    tx = j["params"][0]
                    ev = chains[int(j["chainId"], 16)]
                    rc = ev.send(acct, tx["to"], bytes.fromhex(tx["data"][2:]), int(tx.get("value") or "0x0", 16))
                    res = rc["transactionHash"]
                    signed_log.append({"what": "tx", "chain": j["chainId"], "to": tx["to"], "data": tx["data"],
                                       "tx": res, "ok": rc["status_ok"]})
                else:
                    raise ValueError(f"no {m}")
                out = {"result": res}
            except Exception as e:
                out = {"error": f"{type(e).__name__}: {e}"}
            data = json.dumps(out).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", SIGNER_PORT), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def page(mode: str, name: str, **env) -> dict:
    """Runs the page's code in Node; returns its result."""
    p = subprocess.run(["node", "web/test_app.mjs"], cwd=ROOT, capture_output=True, text=True, timeout=600,
                       env={**os.environ, "WEB": WEB, "SIGNER": f"http://127.0.0.1:{SIGNER_PORT}",
                            "STORE": str(RUN / "browser-storage.json"), "MODE": mode, **env})
    (RUN / f"page-{name}.log").write_text(p.stdout + p.stderr)
    for line in p.stdout.splitlines():
        if not line.startswith("RESULT "):
            say(f"    {line}")
    res = next((json.loads(x[7:]) for x in p.stdout.splitlines() if x.startswith("RESULT ")), {"error": p.stderr[-500:]})
    results["page"][name] = res
    return res


def storage() -> dict:
    return json.loads(json.loads((RUN / "browser-storage.json").read_text())["nowdus.trades"])


def setup() -> dict:
    S3H.RUN = RUN
    k = S3H.setup()
    T.ensure_miner(k["filler-a"], "filler-a")
    section("services: the gateway, a keeper, filler-a and the web service")
    T.start("hl-gateway", PY, "services/hl_gateway.py")
    T.start("keeper", PY, "services/keeper.py")
    T.wait_for("gateway", lambda: http("GET", gateway_url("/orders"))[0] == 200)
    T.start("filler-a", PY, "services/hl_filler.py", "--name", "filler-a", "--spread-bps", "-100")
    T.start("web", PY, "services/web.py")
    T.wait_for("web", lambda: http("GET", WEB + "/api/config")[0] == 200)
    return k


def w1() -> None:
    section("W1 the page")
    import urllib.request
    with urllib.request.urlopen(WEB + "/") as r:
        html, csp = r.read().decode(), r.headers.get("Content-Security-Policy", "")
    with urllib.request.urlopen(WEB + "/app.js") as r:
        js_type = r.headers.get("Content-Type", "")
    chk("<title>nowdus</title>" in html and "script-src" not in csp and "default-src 'self'" in csp
        and "javascript" in js_type, f"the page and its scripts are served; no inline scripts run ({csp})")
    st, cfg = http("GET", WEB + "/api/config")
    coins = {c: sorted(v.get("tokens", {})) for c, v in cfg["chains"].items()}
    chk(st == 200 and set(cfg["chains"]) == {"bittensor", *dep["chains"]},
        "config lists every chain and its coins: " + "; ".join(f"{c} {', '.join(t)}" for c, t in coins.items()))


def w2_w4(k: dict) -> None:
    cold = ss58_of("buyer")
    hk_name = f"w{secrets.token_hex(3)}"
    hk = ensure_hotkey("buyer", hk_name)
    params = json.dumps({"netuid": NETUID, "chain": "base", "token": "USDC", "amount": "25", "want": "gamma",
                         "coldkey": cold, "hotkey": hk})
    section("W2 a buy in the page's code, with a test wallet")
    g0 = gamma_deposit(NETUID, pub(hk))["balance"]
    n0 = len(signed_log)
    r = page("buy", "buy", PARAMS=params)
    g1 = gamma_deposit(NETUID, pub(hk))["balance"]
    chk(r.get("status") == "settled" and g1 > g0, f"bought {(g1 - g0) / RAO:.4f} Gamma for 25 USDC in the page "
        f"({r.get('status') or r.get('error')}, order {r.get('order')})")
    signed = signed_log[n0:]
    kinds = [s["what"] if s["what"] != "tx" else s["data"][:10] for s in signed]
    chk(signed[0]["what"] == "personal_sign" and signed[0]["text"].startswith("/orders\n") and len(signed) >= 5
        and all(s.get("ok", True) for s in signed), f"the wallet signed the order and {len(signed) - 1} transactions, "
        f"all succeeded ({', '.join(kinds)})")
    rec = storage()[r["hashlock"]]
    reveal = next(s for s in signed if s["what"] == "tx" and s["data"].startswith("0xfc334e8c"))  # reveal(bytes32,bytes32)
    chk(rec["secret"][2:] in reveal["data"] and not any(rec["secret"][2:] in json.dumps(s) for s in signed
                                                         if s is not reveal),
        "the secret was in the browser's storage, and left it only in the reveal")
    o = T.wait_order(r["order"], DONE, 60)
    results["flows"]["W2"] = {"order": o["id"], "status": o["status"], "by": o["award"]["by"]}

    section("W3 a closed tab: the page continues from the browser's storage")
    r = page("buy_then_close", "close", PARAMS=params)
    chk(r.get("status") == "lock done", f"the tab closed after locking the coin ({r.get('status') or r.get('error')})")
    r2 = page("continue", "continue", HASHLOCK=r["hashlock"])
    g2 = gamma_deposit(NETUID, pub(hk))["balance"]
    chk(r2.get("status") == "settled" and g2 > g1, f"reopened, it revealed and delivered {(g2 - g1) / RAO:.4f} Gamma "
        f"({r2.get('status') or r2.get('error')})")

    section("W4 a stranger asks for the buyer's steps")
    st, j = http("POST", WEB + f"/api/buy/{r['order']}/reveal", {"buyer": k["outsider"].address})
    chk(st == 403, f"refused ({st}: {j.get('error')})")


def w5(k: dict) -> None:
    section("W5 the miners' table")
    import identity
    uid = identity.uid_of(k["filler-a"].address)

    def listed():
        st, m = http("GET", WEB + "/api/miners")
        return next((x for x in m.get("miners", []) if x["uid"] == uid and x["fills"] >= 2), None)
    T.wait_for("filler-a in the miners' table", listed, 90)
    x = listed()
    chk(x["weight"] > 0, f"UID {uid}: {x['fills']} fills, {x['usd']:.2f} USD, weight {x['weight']:.4f}")


def main() -> int:
    RUN.mkdir(parents=True, exist_ok=True)
    T.RUN = RUN
    stop_feed = threading.Event()

    def feeder():
        while not stop_feed.wait(15):
            try:
                feed_price()
            except Exception as e:
                say(f"  (price feed failed: {e})")

    ok = False
    srv = None
    try:
        k = setup()
        srv = signer(k["buyer3"])
        threading.Thread(target=feeder, daemon=True).start()
        w1()
        w2_w4(k)
        w5(k)
        ok = all(c["ok"] for c in results["checks"])
        section("STEP 10h PASS" if ok else "STEP 10h FAIL")
    except CheckFailed as e:
        section(f"STEP 10h FAIL: {e}")
    finally:
        stop_feed.set()
        if srv:
            srv.shutdown()
        for n in list(T.procs):
            T.stop(n)
        results["signed"] = signed_log
        results["deployment"] = dep
        (RUN / "step10h.json").write_text(json.dumps(results, indent=1, default=hx))
        say(f"  results: {RUN.relative_to(ROOT)}/step10h.json")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
