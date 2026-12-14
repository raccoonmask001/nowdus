"""Step 9h: the agent CLI (services/agent.py), as an agent would use it, end to end.

  A1  whoami and estimate: the key's address and coldkey; the pool's price to beat
  A2  buy: a Gamma pay-in settles; the journal holds the secret, readable only by the user; the
      output never shows it
  A3  crash and resume a buy: the buyer stops once the filler has locked; `resume` reveals and
      delivers from the journal
  A4  sell: alpha for USDC, claimed
  A5  crash and resume a sale: the seller stops once the filler has locked; `resume` claims
  A6  cancel: a resting sale is withdrawn
  A7  trades: the journal lists every trade and its last status
  A8  the MCP server (services/mcp_server.py) over stdio: it lists the tools, answers whoami,
      refuses a buy without a coldkey, and buys Gamma; its stdout carries only the protocol and
      never the secret

Run after step0.sh. Usage: step9h.py [netuid]
"""

from __future__ import annotations

import json
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services"))

import harness as T  # noqa: E402
import step3h as S3H  # noqa: E402
from common import USDC, gateway_url, http, hx  # noqa: E402
from nowdus import (fresh_gamma_hotkey, EVM_KEYS, RAO, ROOT, CheckFailed, ensure_hotkey, feed_price, gamma_deposit,  # noqa: E402
                    pub, say, section, ss58_of)

NETUID = T.NETUID
STAMP = time.strftime("%Y%m%d-%H%M%S")
RUN = ROOT / "runs" / f"step9h-{STAMP}"
PY = T.PY
STATE = RUN / "agent-trades"
DONE = {"settled", "refunded", "no_counter_lock", "bad_counter_lock", "bad_lock", "expired", "unfilled", "cancelled"}

results = T.results
results.update(step="9h", flows={}, txs={}, cli={})
dep = T.dep


def chk(ok: bool, what: str) -> None:
    T.chk(ok, what)


def agent(key: str, *args: str, name: str) -> tuple[int, dict, str]:
    """Runs the CLI as an agent would. Returns (exit code, the JSON it printed, all its output)."""
    p = subprocess.run([PY, "services/agent.py", "--key-file", str(EVM_KEYS / f"{key}.key"), "--state", str(STATE),
                        *args], cwd=ROOT, capture_output=True, text=True, timeout=600)
    (RUN / f"agent-{name}.log").write_text(f"$ agent {' '.join(args)}\n{p.stdout}\n{p.stderr}")
    try:
        j = json.loads(p.stdout)
    except ValueError:
        j = {}
    results["cli"][name] = {"args": list(args), "code": p.returncode, "out": j}
    return p.returncode, j, p.stdout + p.stderr


def no_secret_in(text: str) -> bool:
    secrets_ = [json.loads(f.read_text())["secret"][2:] for f in STATE.glob("*.json")]
    return bool(secrets_) and not any(s in text for s in secrets_)


def setup() -> dict:
    S3H.RUN = RUN
    k = S3H.setup()
    T.ensure_miner(k["filler-a"], "filler-a")
    section("services: the gateway, a keeper and filler-a")
    T.start("hl-gateway", PY, "services/hl_gateway.py")
    T.start("keeper", PY, "services/keeper.py")
    T.wait_for("gateway", lambda: http("GET", gateway_url("/orders"))[0] == 200)
    T.start("filler-a", PY, "services/hl_filler.py", "--name", "filler-a", "--spread-bps", "-100")
    time.sleep(2)
    chk(T.procs["filler-a"].poll() is None, "filler-a running")
    return k


def a1(k: dict) -> None:
    section("A1 whoami and estimate")
    code, j, _ = agent("buyer3", "whoami", name="whoami")
    chk(code == 0 and j["address"] == k["buyer3"].address and j["coins"]["base"]["USDC"] > 0 and "alpha" in j,
        f"whoami: {j.get('address')}, coldkey {j.get('coldkey')}, {j.get('coins', {}).get('base', {}).get('USDC')} USDC, "
        f"{j.get('tao')} TAO")
    code, j, _ = agent("buyer3", "estimate", "--netuid", str(NETUID), "--usd", "50", name="estimate")
    chk(code == 0 and j["pool_out"] > 0, f"estimate: 50 USD buys {j.get('pool_out')} Gamma from the pool")


def a2_a3(k: dict) -> None:
    cold = ss58_of("buyer")
    hk_name = fresh_gamma_hotkey("buyer", "a")
    hk = ensure_hotkey("buyer", hk_name)
    section("A2 buy: a Gamma pay-in through the CLI")
    g0 = gamma_deposit(NETUID, pub(hk))["balance"]
    code, j, text = agent("buyer3", "buy", "--netuid", str(NETUID), "--amount", "40", "--coldkey", cold, "--hotkey",
                          f"buyer/{hk_name}", name="buy")
    g1 = gamma_deposit(NETUID, pub(hk))["balance"]
    chk(code == 0 and j.get("status") == "delivered" and g1 > g0,
        f"bought {(g1 - g0) / RAO:.4f} Gamma for 40 USDC ({j.get('status')}, order {j.get('order')})")
    files = list(STATE.glob("*.json"))
    chk(len(files) == 1 and stat.S_IMODE(files[0].stat().st_mode) == 0o600
        and stat.S_IMODE(STATE.stat().st_mode) == 0o700, "the journal holds the trade, readable only by the user")
    chk(no_secret_in(text), "the CLI's output does not show the secret")
    o = T.wait_order(j["order"], DONE, 120)
    chk(o["status"] == "settled", f"the order settled ({o['status']})")

    section("A3 crash and resume a buy")
    code, j, text = agent("buyer3", "buy", "--netuid", str(NETUID), "--amount", "30", "--coldkey", cold, "--hotkey",
                          f"buyer/{hk_name}", "--stop-after-lock", name="buy_crash")
    chk(j.get("status") == "counter_locked" and no_secret_in(text),
        f"the buyer stopped once the filler had locked ({j.get('status')}); no secret in the output")
    code, r, text = agent("buyer3", "resume", j["order"], name="buy_resume")
    g2 = gamma_deposit(NETUID, pub(hk))["balance"]
    chk(code == 0 and r.get("status") == "delivered" and g2 > g1 and no_secret_in(text),
        f"resume revealed and delivered {(g2 - g1) / RAO:.4f} Gamma from the journal ({r.get('status')})")
    o = T.wait_order(j["order"], DONE, 120)
    chk(o["status"] == "settled", f"the resumed order settled ({o['status']})")
    code, r, _ = agent("buyer3", "resume", j["order"], name="buy_resume_again")
    chk(r.get("status") == "delivered", f"resume again changes nothing ({r.get('status')})")


def a4_a6(k: dict) -> None:
    alpha = T.alpha_for_usd(100)
    shk = hx(k["seller_hk"])
    section("A4 sell: alpha for USDC through the CLI")
    u0 = T.usdc_of(k["seller_evm"].address)
    code, j, _ = agent("seller_evm", "sell", "--netuid", str(NETUID), "--alpha", f"{alpha / RAO:.9f}",
                       "--stake-hotkey", shk, name="sell")
    u1 = T.usdc_of(k["seller_evm"].address)
    chk(code == 0 and j.get("status") == "claimed" and u1 > u0,
        f"sold {alpha / RAO:.6f} alpha for {(u1 - u0) / USDC:.2f} USDC ({j.get('status')})")
    o = T.wait_order(j["order"], DONE, 120)
    chk(o["status"] == "settled", f"the order settled: filler-a took the alpha ({o['status']})")

    section("A5 crash and resume a sale")
    code, j, _ = agent("seller_evm", "sell", "--netuid", str(NETUID), "--alpha", f"{alpha / RAO:.9f}",
                       "--stake-hotkey", shk, "--stop-after-lock", name="sell_crash")
    chk(j.get("status") == "counter_locked", f"the seller stopped once the filler had locked ({j.get('status')})")
    code, r, _ = agent("seller_evm", "resume", j["order"], name="sell_resume")
    u2 = T.usdc_of(k["seller_evm"].address)
    chk(code == 0 and r.get("status") == "claimed" and u2 > u1,
        f"resume claimed {(u2 - u1) / USDC:.2f} USDC from the journal ({r.get('status')})")
    o = T.wait_order(j["order"], DONE, 120)
    chk(o["status"] == "settled", f"the resumed sale settled ({o['status']})")

    section("A6 cancel a resting sale")
    code, j, _ = agent("seller_evm", "sell", "--netuid", str(NETUID), "--alpha", f"{alpha / RAO:.9f}",
                       "--stake-hotkey", shk, "--min-amount", "1000000", "--rest", name="sell_rest")
    chk(j.get("status") == "resting", f"no quote meets a 1,000,000 USDC limit: the sale rests ({j.get('status')})")
    code, r, _ = agent("buyer3", "cancel", j["order"], name="cancel_other")
    chk(code != 0 and T.get_order(j["order"])["status"] == "resting", f"another key can't cancel it ({r.get('error')})")
    code, r, _ = agent("seller_evm", "cancel", j["order"], name="cancel")
    o = T.wait_order(j["order"], DONE, 30)
    chk(code == 0 and o["status"] == "cancelled", f"cancelled by its seller ({o['status']})")


def a7() -> None:
    section("A7 the journal")
    code, j, _ = agent("buyer3", "trades", name="trades")
    st = {t["order"]: t["status"] for t in j.get("trades", [])}
    chk(code == 0 and len(st) == 5 and sorted(st.values()).count("delivered") == 2
        and sorted(st.values()).count("claimed") == 2,
        "trades lists all five: " + ", ".join(f"{o} {s}" for o, s in st.items()))


def a8(k: dict) -> None:
    import os
    section("A8 the MCP server")
    state = RUN / "mcp-trades"
    p = subprocess.Popen([PY, "services/mcp_server.py"], cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=(RUN / "mcp-server.log").open("w"), text=True,
                         env={**os.environ, "NOWDUS_KEY_FILE": str(EVM_KEYS / "buyer3.key"), "NOWDUS_STATE": str(state)})
    lines: list[str] = []
    n = [0]

    def rpc(method: str, params: dict | None = None, notify: bool = False) -> dict | None:
        msg = {"jsonrpc": "2.0", "method": method, **({"params": params} if params is not None else {})}
        if not notify:
            n[0] += 1
            msg["id"] = n[0]
        p.stdin.write(json.dumps(msg) + "\n")
        p.stdin.flush()
        if notify:
            return None
        lines.append(p.stdout.readline())
        return json.loads(lines[-1])

    def tool(name: str, args: dict) -> dict:
        return rpc("tools/call", {"name": name, "arguments": args})["result"]

    try:
        init = rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                  "clientInfo": {"name": "step9h", "version": "1"}})
        rpc("notifications/initialized", notify=True)
        names = {t["name"] for t in rpc("tools/list")["result"]["tools"]}
        chk(init["result"]["protocolVersion"] == "2025-06-18" and names == {
            "whoami", "orders", "order", "estimate", "buy", "sell", "resume", "cancel", "trades"},
            f"initialized; tools: {', '.join(sorted(names))}")
        who = tool("whoami", {})
        chk(not who["isError"] and who["structuredContent"]["address"] == k["buyer3"].address,
            f"whoami: {who['structuredContent'].get('address')}")
        bad = tool("buy", {"netuid": NETUID, "amount": "5"})
        chk(bad["isError"] and "coldkey" in bad["content"][0]["text"], f"a buy without a coldkey is refused: "
            f"{bad['content'][0]['text']}")
        hk = ensure_hotkey("buyer", fresh_gamma_hotkey("buyer", "m"))
        g0 = gamma_deposit(NETUID, pub(hk))["balance"]
        b = tool("buy", {"netuid": NETUID, "amount": "25", "coldkey": ss58_of("buyer"), "hotkey": hk})
        g1 = gamma_deposit(NETUID, pub(hk))["balance"]
        st = b.get("structuredContent", {})
        chk(not b["isError"] and st.get("status") == "delivered" and g1 > g0,
            f"bought {(g1 - g0) / RAO:.4f} Gamma for 25 USDC through the tool ({st.get('status')}, order {st.get('order')})")
    finally:
        p.stdin.close()
        rest = p.stdout.read()
        p.wait(10)
    sec = [json.loads(f.read_text())["secret"][2:] for f in state.glob("*.json")]
    chk(not rest.strip() and all(json.loads(x)["jsonrpc"] == "2.0" for x in lines) and sec
        and not any(s_ in "".join(lines) for s_ in sec),
        f"stdout carried only {len(lines)} protocol answers, and no secret; the trade is journaled")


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
    try:
        k = setup()
        threading.Thread(target=feeder, daemon=True).start()
        a1(k)
        a2_a3(k)
        a4_a6(k)
        a7()
        a8(k)
        ok = all(c["ok"] for c in results["checks"])
        section("STEP 9h PASS" if ok else "STEP 9h FAIL")
    except CheckFailed as e:
        section(f"STEP 9h FAIL: {e}")
    finally:
        stop_feed.set()
        for n in list(T.procs):
            T.stop(n)
        results["deployment"] = dep
        (RUN / "step9h.json").write_text(json.dumps(results, indent=1, default=hx))
        say(f"  results: {RUN.relative_to(ROOT)}/step9h.json")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
