"""Step 10h: the website (services/web.py and web/): the page's own buy and sell code, run against
the local chains with a test wallet, and the routes for agents.

  W1  the website: every page served in the site's layout with a strict content policy, its styles
      and scripts, a 404 page, the docs as pages, and a config that lists every chain and coin
  W2  a buy in the page's code (web/app.js, in Node): the wallet signs one lock (EIP-712: a USDC
      authorization only the escrow can use, which the filler sends) and sends no transaction;
      Gamma arrives in the buyer's deposit, the order settles; the secret stays in the browser's
      storage until the filler's lock is right and final, and then goes only to the gateway
  W3  a closed tab: the page stops after the lock; reopened, it continues from the browser's storage,
      hands over the secret, and the Gamma arrives
  W4  a stranger asks for the buyer's steps: refused
  W5  the miners' table (this epoch of our subnet so far, or the last): filler-a's UID, its fills
      and its weight
  W6  a sale in the page's code: alpha for USDC; the wallet sends the approve and the lock, nothing
      else; the secret goes only to the gateway, once the filler's lock is right and final; the
      filler pays the seller
  W7  a TAO sale for USDT on Arbitrum; the tab closes after locking and the reopened page hands over
      the secret and is paid
  W8  for agents: /api, /llms.txt and /agents.md; estimates and holdings; each step names the
      next; the gateway refuses a Gamma deposit at another coldkey's hotkey before anyone locks

The test wallet is a signer in this script: it signs with a local test key what the page asks
the wallet to sign, as a browser wallet would. Run after step0.sh. Usage: step10h.py [netuid]
"""

from __future__ import annotations

import json
import os
import re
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
import hashlock as H  # noqa: E402
import hl_client as C  # noqa: E402
import step3h as S3H  # noqa: E402
from common import CONFIG, gateway_url, http, hx  # noqa: E402
from eth_account import Account  # noqa: E402
from eth_account.messages import encode_typed_data  # noqa: E402
from nowdus import (fresh_gamma_hotkey, BT, OUTSIDE, RAO, ROOT, CheckFailed, ensure_hotkey, ensure_stake_evm, feed_price,  # noqa: E402
                    gamma_deposit, mapped_account, pub, say, section, ss58_of, stake_of)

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
                elif m == "eth_signTypedData_v4":
                    typed = json.loads(j["params"][1])
                    sig = Account.sign_message(encode_typed_data(full_message=typed), acct.key).signature
                    res = "0x" + sig.hex().removeprefix("0x")
                    signed_log.append({"what": "typed", "primary": typed["primaryType"], "chain": j["chainId"],
                                       "message": typed["message"]})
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


def secret_only_to_gateway(r: dict, signed: list[dict]) -> bool:
    """The trade's secret, from the browser's storage, is the one the gateway holds, and is in
    nothing the wallet signed or sent."""
    secret = storage()[r["hash"]]["secret"].lower()
    o = T.get_order(r["order"])
    return (o.get("customer_secret", "").lower() == secret
            and not any(secret[2:] in json.dumps(s).lower() for s in signed))


def setup() -> dict:
    S3H.RUN = RUN
    k = S3H.setup()
    T.ensure_miner(k["filler-a"], "filler-a")
    # The wallet also sells: TAO for its sale and gas, and alpha staked on the seller's hotkey.
    T.fund_bt(k["buyer3"], 5)
    ensure_stake_evm(k["buyer3"], k["seller_hk"], NETUID, RAO // 50, RAO)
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
    import re
    import urllib.error
    import urllib.request

    def get(path: str) -> tuple[int, str, str, str]:
        try:
            with urllib.request.urlopen(WEB + path) as r:
                return r.status, r.read().decode(), r.headers.get("Content-Security-Policy", ""), r.headers.get("Content-Type", "")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode(), e.headers.get("Content-Security-Policy", ""), e.headers.get("Content-Type", "")
    pages = ["/", "/trade", "/activity", "/miners", "/developers", "/docs", "/docs/agents", "/docs/miners", "/docs/validators"]
    got = {p: get(p) for p in pages}
    csp = got["/"][2]
    inline = [p for p, (_, html, _, _) in got.items() if re.search(r"<script(?![^>]*\bsrc=)[^>]*>", html)]
    chk(all(st == 200 and "<title>" in html and 'href="/assets/site.css"' in html for st, html, _, _ in got.values())
        and not inline and "script-src" not in csp and "default-src 'self'" in csp,
        f"{len(pages)} pages are served, each with the site's layout; no inline scripts run ({csp})")
    assets = ["/assets/site.css", "/assets/site.js", "/assets/icons.js", "/assets/trade.js", "/app.js"]
    types = {a: get(a)[3] for a in assets}
    missing = get("/no-such-page")
    chk(all(("css" if a.endswith(".css") else "javascript") in t for a, t in types.items())
        and missing[0] == 404 and "text/html" in missing[3],
        "the styles and scripts are served with their types; an unknown page answers 404")
    docs = got["/docs/agents"][1]
    main = re.search(r"<main\b[^>]*>(.*?)</main>", docs, re.S)
    chk('id="the-step-api"' in docs and "<table>" in docs and main and "<script" not in main.group(1),
        "the agents' guide is served as a page: headings with anchors, tables, no scripts from the Markdown")
    st, cfg = http("GET", WEB + "/api/config")
    coins = {c: sorted(v.get("tokens", {})) for c, v in cfg["chains"].items()}
    chk(st == 200 and set(cfg["chains"]) == {"bittensor", *dep["chains"]},
        "config lists every chain and its coins: " + "; ".join(f"{c} {', '.join(t)}" for c, t in coins.items()))


def w2_w4(k: dict) -> None:
    cold = ss58_of("buyer")
    hk_name = fresh_gamma_hotkey("buyer", "w")
    hk = ensure_hotkey("buyer", hk_name)
    params = json.dumps({"netuid": NETUID, "chain": "base", "token": "USDC", "amount": "25", "want": "gamma",
                         "coldkey": cold, "hotkey": hk})
    section("W2 a buy in the page's code, with a test wallet")
    g0 = gamma_deposit(NETUID, pub(hk))["balance"]
    acct = k["buyer3"]
    eth0, tao0 = OUTSIDE["base"].balance_wei(acct.address), BT.balance_wei(acct.address)
    n0 = len(signed_log)
    r = page("buy", "buy", PARAMS=params)
    g1 = gamma_deposit(NETUID, pub(hk))["balance"]
    chk(r.get("status") == "settled" and g1 > g0, f"bought {(g1 - g0) / RAO:.4f} Gamma for 25 USDC in the page "
        f"({r.get('status') or r.get('error')}, order {r.get('order')})")
    signed = signed_log[n0:]
    chk(len(signed) == 1 and signed[0]["what"] == "typed" and signed[0]["primary"] == "ReceiveWithAuthorization"
        and OUTSIDE["base"].balance_wei(acct.address) == eth0 and BT.balance_wei(acct.address) == tao0,
        f"the wallet signed one lock ({signed[0].get('primary') if signed else 'nothing'}) and sent no transaction: "
        f"the filler sent it and paid the gas")
    chk(secret_only_to_gateway(r, signed), "the secret was in the browser's storage, and left it only for the "
        "gateway, once the filler's lock was right and final")
    o = T.wait_order(r["order"], DONE, 60)
    results["flows"]["W2"] = {"order": o["id"], "status": o["status"], "by": o["award"]["by"]}

    section("W3 a closed tab: the page continues from the browser's storage")
    r = page("buy_then_close", "close", PARAMS=params)
    chk(r.get("status") == "lock done", f"the tab closed after the lock ({r.get('status') or r.get('error')})")
    r2 = page("continue", "continue", HASH=r["hash"])
    g2 = gamma_deposit(NETUID, pub(hk))["balance"]
    chk(r2.get("status") == "settled" and g2 > g1, f"reopened, it handed over the secret and {(g2 - g1) / RAO:.4f} "
        f"Gamma arrived ({r2.get('status') or r2.get('error')})")

    section("W4 a stranger asks for the buyer's steps")
    st, j = http("POST", WEB + f"/api/buy/{r['order']}/release", {"buyer": k["outsider"].address})
    chk(st == 403, f"refused ({st}: {j.get('error')})")


def w5(k: dict) -> None:
    section("W5 the miners' table")
    import identity
    uid = identity.uid_of(k["filler-a"].address)

    def listed():
        st, m = http("GET", WEB + "/api/miners")
        rows = m.get("miners", []) + m.get("last", {}).get("miners", [])  # the trades' epoch may have just ended
        return next((x for x in rows if x["uid"] == uid and x["fills"] >= 1), None)
    T.wait_for("filler-a in the miners' table", listed, 90)
    x = listed()
    chk(x["weight"] > 0, f"UID {uid}: {x['fills']} fills, {x['usd']:.2f} USD, weight {x['weight']:.4f}")


def holding(addr: str) -> dict:
    return http("GET", WEB + f"/api/holdings/{addr}")[1]


def w6_w7(k: dict) -> None:
    acct = k["buyer3"]
    section("W6 a sale in the page's code: alpha for USDC")
    h0 = holding(acct.address)
    stake = next((x for x in h0["alpha"] if x["netuid"] == NETUID and x["hotkey_hex"] == hx(k["seller_hk"])), None)
    alpha = T.alpha_for_usd(20)  # sized in dollars: a localnet's alpha price moves a lot
    chk(stake is not None and stake["alpha"] * RAO >= alpha, f"holdings list the wallet's alpha: "
        f"{stake and stake['alpha']:.6f} on subnet {NETUID}, hotkey {stake and stake['hotkey'][:10]}…")
    a0 = stake_of(k["seller_hk"], mapped_account(acct.address), NETUID)
    n0 = len(signed_log)
    r = page("sell", "sell", PARAMS=json.dumps({"netuid": NETUID, "asset": "alpha", "amount": f"{alpha / RAO:.9f}",
                                                 "stakeHotkey": stake["hotkey"], "chain": "base", "token": "USDC"}))
    h1 = holding(acct.address)
    a1 = stake_of(k["seller_hk"], mapped_account(acct.address), NETUID)
    got = h1["coins"]["base"]["USDC"] - h0["coins"]["base"]["USDC"]
    # The lock holds what was sold; the stake itself also earns emissions meanwhile, so it drops by less.
    lk = H.bt_lock(dep, H.lock_id(acct.address, bytes.fromhex(T.get_order(r["order"])["hashlock"][2:])))
    chk(r.get("status") == "settled" and got > 0 and lk["state"] == "delivered" and lk["amount"] >= alpha * 9 // 10
        and a1 < a0, f"sold {lk['amount'] / RAO:.6f} alpha for {got:.6f} USDC in the page "
        f"({r.get('status') or r.get('error')})")
    signed = signed_log[n0:]
    kinds = [s["what"] if s["what"] != "tx" else s["data"][:10] for s in signed]
    chk(len(signed) == 2 and all(s["what"] == "tx" and s["ok"] for s in signed),
        f"the wallet sent 2 transactions, the approve and the lock, and nothing else ({', '.join(kinds)})")
    chk(secret_only_to_gateway(r, signed), "the secret was in the browser's storage, and left it only for the "
        "gateway, once the filler's lock was right and final")
    st, j = http("POST", WEB + f"/api/sell/{r['order']}/release", {"seller": k["outsider"].address})
    chk(st == 403, f"a stranger asks for the seller's steps: refused ({st}: {j.get('error')})")

    section("W7 a TAO sale on Arbitrum; the tab closes after locking")
    r = page("sell_then_close", "sell-close", PARAMS=json.dumps({"netuid": NETUID, "asset": "tao", "amount": "0.2",
                                                                 "chain": "arbitrum", "token": "USDT"}))
    chk(r.get("status") == "lock done", f"the tab closed after locking the TAO ({r.get('status') or r.get('error')})")
    r2 = page("continue", "sell-continue", HASH=r["hash"])
    h2 = holding(acct.address)
    got = h2["coins"]["arbitrum"]["USDT"] - h1["coins"]["arbitrum"]["USDT"]
    chk(r2.get("status") == "settled" and got > 0, f"reopened, it was paid {got:.4f} USDT for 0.2 TAO "
        f"({r2.get('status') or r2.get('error')})")


def w8(k: dict) -> None:
    section("W8 for agents")
    import urllib.request
    st, idx = http("GET", WEB + "/api")
    with urllib.request.urlopen(WEB + "/llms.txt") as r:
        llms = r.read().decode()
    with urllib.request.urlopen(WEB + "/agents.md") as r:
        guide = r.read().decode()
    with urllib.request.urlopen(WEB + "/llms-full.txt") as r:
        full = r.read().decode()
    links = re.findall(r"\]\((http[^)]+)\)", llms)
    dead = []
    for u in links:
        try:
            urllib.request.urlopen(u.replace("0xADDRESS", "0x" + "00" * 19 + "01")).close()
        except OSError:
            dead.append(u)
    chk(st == 200 and any("/api/sell/ID/STEP" in x for x in idx["routes"]) and idx["sell_steps"] == ["lock", "release", "receive"]
        and llms.startswith("# nowdus\n\n> ") and "## Optional" in llms and "/docs/agents.md" in llms and "step" in guide.lower()
        and full.startswith(llms) and "# Running a validator" in full and len(links) >= 10 and not dead,
        f"/api lists {len(idx.get('routes', []))} lines of routes; /llms.txt links {len(links)} pages, all served"
        f"{'' if not dead else ' (dead: ' + ', '.join(dead) + ')'}; /llms-full.txt and /agents.md are served")
    q = f"kind=buy&netuid={NETUID}&chain=base&token=USDC&amount=25&want=gamma"
    st1, e1 = http("GET", WEB + f"/api/estimate?{q}")
    st2, e2 = http("GET", WEB + f"/api/estimate?kind=sell&netuid={NETUID}&asset=alpha&amount=0.01&chain=base&token=USDC")
    st3, e3 = http("GET", WEB + f"/api/estimate?kind=buy&netuid={NETUID}&chain=base&token=USDC&amount=1.2345678")
    chk(st1 == st2 == 200 and e1["pool_out"] > 0 and e2["pool_out"] > 0 and st3 == 400,
        f"estimates: 25 USDC buys {e1.get('pool_out', 0):.4f} Gamma, 0.01 alpha sells for {e2.get('pool_out', 0):.4f} USDC "
        f"at the pool; too many decimals refused ({st3})")
    st, sn = http("GET", WEB + f"/api/subnet/{NETUID}")
    st4, _ = http("GET", WEB + "/api/subnet/999")
    chk(st == 200 and sn["gamma"] and sn["owner_hotkey"] and st4 == 404,
        f"subnet {NETUID}: Gamma on, owner hotkey {sn.get('owner_hotkey', '')[:10]}…; no subnet 999 ({st4})")
    # Each step names the next one: an order of the buyer's, already settled, asked again.
    oid = results["flows"]["W2"]["order"]
    st, j = http("POST", WEB + f"/api/buy/{oid}/lock", {"buyer": k["buyer3"].address})
    st2, j2 = http("POST", WEB + f"/api/buy/{oid}/receive", {"buyer": k["buyer3"].address})
    chk(st == 200 and j.get("step") == "lock" and j.get("ready") and j.get("next") == "release" and j2.get("next") is None,
        f"steps name the next one: lock -> {j.get('next')} ({j.get('why')}); receive -> {j2.get('next')}")
    # A Gamma deposit at another coldkey's hotkey can't be delivered: refused before anyone locks.
    _, h = C.H.new_secret()
    st, j = http("POST", gateway_url("/orders"), {
        "kind": "pay_in", "netuid": NETUID, "chain": "base", "token": "USDC", "amount": 20 * 10**6,
        "buyer": k["buyer3"].address, "coldkey": hx(pub(ss58_of("buyer"))), "hotkey": hx(k["seller_hk"]),
        "want": "gamma", "min_out": 0, "customer_hash": hx(h)})
    chk(st == 400 and "another coldkey" in j.get("error", ""), f"the gateway refuses a Gamma deposit at the "
        f"seller's hotkey ({st}: {j.get('error')})")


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
        w6_w7(k)
        w8(k)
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
