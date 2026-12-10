"""Step 7h: when a party fails. The same service as step 5h (gateway, two fillers, a keeper), with a
filler that misbehaves on purpose and a buyer that walks away. Bonds make walking away cost the one
who walks; the keeper finishes trades for parties that went offline; nothing is ever stuck.

  R1 the buyer walks away after the filler locks: its bond goes to the filler, every lock comes back
  R2 a filler bonds, then never locks: the buyer gets the filler's bond and its own, and its USDC back
  R3 a filler crashes right after it locks: the keeper claims the buyer's USDC for it with the secret
  R4 a filler crashes after it locks for a cash-out: the keeper takes the seller's TAO for it
  R5 a filler locks under other terms (one rao less Gamma): the buyer refuses and is paid the bond
  R6 a filler wins and never bonds: the buyer never locks; its own bond comes back
  R7 three strikes within an hour: the gateway leaves the filler's quotes out; and a filler that
     is no miner of the service's subnet is not heard at all
  R8 a blacklisted address, or a paused coin: the buyer refuses before anything is locked
  R9 an order over the size limit: the gateway refuses it

Base (anvil) is moved forward in time for the long deadlines; Bittensor runs in real time. Base then
runs ahead of Bittensor, which a cash-out's deadline check would see (it compares the two chains'
clocks, as it should), so the cash-out runs first.
Run after step0.sh. Usage: step7h.py
"""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services"))

import hashlock as H  # noqa: E402
import hl_client as C  # noqa: E402
import harness as T  # noqa: E402
import step3h as S3H  # noqa: E402
import step5h as S5H  # noqa: E402
from common import USDC, gateway_url, http, hx  # noqa: E402
from nowdus import (OUTSIDE, RAO, ROOT, CheckFailed, ensure_hotkey, feed_price, mapped_account, pub, say,  # noqa: E402
                    section, ss58_of)

NETUID = T.NETUID
STAMP = time.strftime("%Y%m%d-%H%M%S")
RUN = ROOT / "runs" / f"step7h-{STAMP}"
DONE = S5H.DONE
PY = T.PY
P = H.TIMING

results = T.results
results.update(step="7h", flows={}, txs={})
dep = T.dep
chk = S5H.chk
usdc_of = S3H.usdc_of


def b(x: str) -> bytes:
    return bytes.fromhex(x[2:])


def warp(seconds: int, chain: str = "base") -> None:
    """Moves an anvil chain's clock forward (Bittensor can't be: its waits are real)."""
    OUTSIDE[chain].rpc_result("evm_increaseTime", [seconds])
    OUTSIDE[chain].rpc_result("evm_mine", [])


def strikes() -> dict:
    return http("GET", gateway_url("/strikes"))[1]["strikes"]


def bond_to(chain: str, bid: bytes, timeout: float) -> str | None:
    """Waits for a bond to be paid out (by anyone: the keeper does) and says to whom."""
    T.wait_for(f"bond {hx(bid)[:10]} on {chain} to be paid out", lambda: H.bond_paid_to(dep, chain, bid), timeout)
    return H.bond_paid_to(dep, chain, bid)


def bonds_of(o: dict) -> dict:
    """The two bonds of an order: "customer" is the customer's own, "counter" the filler's."""
    legs = H.legs(dep, o)
    return {"customer": H.bond_id(legs["counter"]["depositor"], legs["counter"]["id"]),
            "counter": H.bond_id(legs["customer"]["depositor"], legs["customer"]["id"])}


def filler_x(*flags: str) -> None:
    """Runs filler-x with the best price (it wins every order it quotes) and a failure flag."""
    T.stop("filler-x")
    T.start("filler-x", PY, "services/hl_filler.py", "--name", "filler-x", "--spread-bps", "-100", *flags)
    time.sleep(2)


def record(flow: str, rec: dict, o: dict | None = None, **extra) -> None:
    S5H.record(flow, rec, o, **extra)
    if o:
        S5H.show_history(o)


# ---------- setup ----------

def setup() -> dict:
    S5H.RUN = RUN
    k = S5H.setup()  # chains, contracts, gateway, keeper, filler-a and filler-b; filler-x a miner too
    OUTSIDE["base"].tx(k["base_deployer"], dep["chains"]["base"]["tokens"]["USDC"], "mint(address,uint256)",
                       (k["filler-x"].address, 2_000 * USDC))
    return k


# ---------- scenarios ----------

def r1_buyer_walks(k: dict, cold: bytes, hk: bytes) -> None:
    section("R1 the buyer walks away after the filler locks: its bond goes to the filler, every lock comes back")
    buyer, x = k["buyer4"], 20 * USDC
    before = usdc_of(buyer.address)
    rec = C.buy(buyer, NETUID, x, cold, hk, reveal=False)
    o = S5H.order(rec["order"])
    a, ids = o["award"], bonds_of(o)
    chk(rec["status"] == "counter_locked" and usdc_of(buyer.address) == before - x,
        f"both sides locked ({a['by']} won); the buyer holds the secret and never reveals")
    filler = a["locker"].lower()
    chk(bond_to("bittensor", ids["customer"], 3 * P["step_s"]) == filler,
        f"the buyer's TAO bond went to {a['by']}: its lock was not taken within {P['window_s']} s")
    bt_id = b(rec["bt_lock"])
    T.wait_for("the filler's TAO lock to come back", lambda: H.bt_lock(dep, bt_id)["state"] == "refunded",
               4 * P["step_s"])
    chk(True, f"{a['by']}'s TAO lock went back to it after its deadline")
    warp(H.plan(o)["customer_life"] + 1)
    T.wait_for("the buyer's USDC to come back", lambda: usdc_of(buyer.address) == before, 30)
    chk(usdc_of(buyer.address) == before, "the buyer's USDC went back to it after its deadline (sent by the keeper)")
    chk(bond_to("base", ids["counter"], 30) == buyer.address.lower(),
        f"{a['by']}'s bond went to the buyer too: the buyer's bond is larger "
        f"({a['bonds']['customer'] / 1e18:.6f} TAO against {a['bonds']['counter'] / 1e18:.6f} ETH)")
    o = S5H.wait_status(rec["order"], DONE, 30)
    chk(o["status"] == "refunded" and strikes().get(buyer.address.lower()) == 1,
        "the gateway marks the order refunded and counts a strike against the buyer")
    record("R1_buyer_walks", rec, o, usdc=x / USDC)


def r2_bond_then_walk(k: dict, cold: bytes, hk: bytes) -> None:
    section("R2 a filler bonds, then never locks: the buyer gets the filler's bond and its own, and its USDC back")
    filler_x("--bond-then-walk")
    buyer, x = k["buyer4"], 20 * USDC
    before = usdc_of(buyer.address)
    rec = C.buy(buyer, NETUID, x, cold, hk)
    o = S5H.wait_status(rec["order"], DONE, 3 * P["step_s"])
    ids = bonds_of(o)
    chk(o["award"]["by"] == "filler-x" and rec["status"] == "no_counter_lock" and o["status"] == "no_counter_lock",
        f"filler-x won, bonded and never locked; the buyer had locked ({rec['status']}, {o['status']})")
    chk(bond_to("bittensor", ids["customer"], 4 * P["step_s"]) == buyer.address.lower(),
        "with no lock made by its time, the buyer's TAO bond came back to it")
    warp(H.plan(o)["customer_life"] + 1)
    T.wait_for("the buyer's USDC to come back", lambda: usdc_of(buyer.address) == before, 30)
    chk(usdc_of(buyer.address) == before, "the buyer's USDC went back to it after its deadline")
    chk(bond_to("base", ids["counter"], 30) == buyer.address.lower(),
        "filler-x's bond went to the buyer: the buyer's lock was not taken in time")
    chk(strikes().get(k["filler-x"].address.lower()) == 1, "the gateway counts a strike against filler-x")
    record("R2_bond_then_walk", rec, o, usdc=x / USDC)


def r3_crash_pay_in(k: dict, cold: bytes, hk: bytes) -> None:
    section("R3 a filler crashes right after it locks: the keeper claims the buyer's USDC for it with the secret")
    filler_x("--exit-after-lock")
    buyer, x = k["buyer4"], 20 * USDC
    fx = k["filler-x"].address
    before = usdc_of(fx)
    rec = C.buy(buyer, NETUID, x, cold, hk)
    chk(T.procs["filler-x"].poll() is not None, "filler-x stopped right after its lock")
    o = S5H.wait_status(rec["order"], DONE, 3 * P["step_s"])
    ids = bonds_of(o)
    chk(o["award"]["by"] == "filler-x" and rec["status"] == "delivered" and o["status"] == "settled",
        f"the buyer revealed and got its Gamma; the order settled ({o['status']})")
    chk(usdc_of(fx) - before == x - S5H.fee_of(x), "filler-x was paid the USDC minus the fee while offline")
    chk(bond_to("bittensor", ids["customer"], 30) == buyer.address.lower()
        and bond_to("base", ids["counter"], 30) == fx.lower(),
        "both bonds went back to their owners: both did their part in time")
    record("R3_crash_pay_in", rec, o, usdc=x / USDC)


def r4_crash_cash_out(k: dict) -> None:
    section("R4 a filler crashes after it locks for a cash-out: the keeper takes the seller's TAO for it")
    filler_x("--exit-after-lock")
    seller, tao = k["seller_evm"], RAO // 20
    rec = C.sell(seller, 0, tao, None, seller)
    o = S5H.wait_status(rec["order"], DONE, 3 * P["step_s"])
    ids = bonds_of(o)
    lk = H.bt_lock(dep, b(rec["bt_lock"]))
    chk(o["award"]["by"] == "filler-x" and rec["status"] == "claimed" and o["status"] == "settled",
        f"the seller claimed the USDC with its secret; the order settled ({o['status']})")
    chk(lk["state"] == "delivered" and lk["coldkey"] == mapped_account(k["filler-x"].address),
        "the keeper revealed the public secret on Bittensor: the TAO went to filler-x's coldkey")
    chk(bond_to("base", ids["customer"], 30) == seller.address.lower()
        and bond_to("bittensor", ids["counter"], 30) == k["filler-x"].address.lower(),
        "both bonds went back to their owners")
    record("R4_crash_cash_out", rec, o, tao=tao / RAO)


def r5_cheat_terms(k: dict, cold: bytes, hk: bytes) -> None:
    section("R5 a filler locks under other terms (one rao less Gamma): the buyer refuses and is paid the bond")
    filler_x("--cheat-terms")
    buyer, x = k["buyer4"], 20 * USDC
    before = usdc_of(buyer.address)
    rec = C.buy(buyer, NETUID, x, cold, hk)
    o = S5H.wait_status(rec["order"], DONE, 3 * P["step_s"])
    ids = bonds_of(o)
    chk(rec["status"] == "bad_counter_lock" and o["status"] == "bad_counter_lock",
        f"the buyer and the gateway saw the lock's terms differ, and the buyer did not reveal ({rec.get('error')})")
    chk(bond_to("bittensor", ids["customer"], 30) == buyer.address.lower(),
        "the buyer's bond came back: no lock under the terms it bonded on")
    T.wait_for("filler-x's TAO lock to come back", lambda: H.bt_lock(dep, b(rec["bt_lock"]))["state"] == "refunded",
               4 * P["step_s"])
    warp(H.plan(o)["customer_life"] + 1)
    T.wait_for("the buyer's USDC to come back", lambda: usdc_of(buyer.address) == before, 30)
    chk(usdc_of(buyer.address) == before and bond_to("base", ids["counter"], 30) == buyer.address.lower(),
        "the buyer's USDC came back and filler-x's bond went to the buyer")
    chk(strikes().get(k["filler-x"].address.lower()) == 2, "a second strike against filler-x")
    record("R5_cheat_terms", rec, o, usdc=x / USDC)


def r6_never_bonds(k: dict, cold: bytes, hk: bytes) -> None:
    section("R6 a filler wins and never bonds: the buyer never locks; its own bond comes back")
    filler_x("--never-lock")
    buyer, x = k["buyer4"], 20 * USDC
    before = usdc_of(buyer.address)
    rec = C.buy(buyer, NETUID, x, cold, hk)
    o = S5H.wait_status(rec["order"], DONE, 4 * P["step_s"])
    chk(o["award"]["by"] == "filler-x" and rec["status"] == "no_counter_bond" and usdc_of(buyer.address) == before,
        "the buyer never locked: its USDC never left")
    chk(bond_to("bittensor", b(rec["bond"]["id"]), 4 * P["step_s"]) == buyer.address.lower(),
        "its bond came back after the time to lock passed")
    chk(strikes().get(k["filler-x"].address.lower()) == 3, "a third strike against filler-x")
    record("R6_never_bonds", rec, o, usdc=x / USDC)


def r7_struck_out(k: dict, cold: bytes, hk: bytes) -> None:
    section("R7 three strikes within an hour: the gateway leaves the filler's quotes out; and a filler that "
            "is no miner of the service's subnet is not heard at all")
    filler_x()
    T.start("filler-y", PY, "services/hl_filler.py", "--name", "filler-y", "--spread-bps", "-200")
    time.sleep(2)
    buyer, x = k["buyer4"], 20 * USDC
    rec = C.buy(buyer, NETUID, x, cold, hk)
    o = S5H.wait_status(rec["order"], DONE, 120)
    quoted = {q["filler"] for q in o["quotes"]}
    chk(rec["status"] == "delivered" and o["status"] == "settled" and o["award"]["by"] not in ("filler-x", "filler-y")
        and not quoted & {"filler-x", "filler-y"},
        f"filler-x (struck out) and filler-y (no miner) quoted better prices, but {o['award']['by']} won "
        f"(UID {o['award'].get('uid')}): neither was heard")
    log = (RUN / "filler-y.log").read_text()
    chk("(403)" in log and "miner UID None" in log, "the gateway refused filler-y's quotes: no miner UID")
    T.stop("filler-x")
    T.stop("filler-y")
    record("R7_struck_out", rec, o, usdc=x / USDC)


def r8_blocked_coin(k: dict, cold: bytes, hk: bytes) -> None:
    section("R8 a blacklisted address, or a paused coin: the buyer refuses before anything is locked")
    buyer, usdc = k["buyer4"], dep["chains"]["base"]["tokens"]["USDC"]
    base = OUTSIDE["base"]
    before = usdc_of(buyer.address)
    base.tx(k["base_deployer"], usdc, "setBlacklisted(address,bool)", (buyer.address, True))
    r1 = C.buy(buyer, NETUID, 20 * USDC, cold, hk)
    base.tx(k["base_deployer"], usdc, "setBlacklisted(address,bool)", (buyer.address, False))
    base.tx(k["base_deployer"], usdc, "setPaused(bool)", (True,))
    r2 = C.buy(buyer, NETUID, 20 * USDC, cold, hk)
    base.tx(k["base_deployer"], usdc, "setPaused(bool)", (False,))
    chk(r1["status"] == "rejected" and "blacklisted" in r1["error"], f"blacklisted: refused ({r1.get('error')})")
    chk(r2["status"] == "rejected" and "paused" in r2["error"], f"paused: refused ({r2.get('error')})")
    chk(usdc_of(buyer.address) == before and "order" not in r1 and "order" not in r2,
        "no order was placed and nothing was locked")
    results["flows"]["R8_blocked_coin"] = {"blacklisted": r1, "paused": r2}


def r9_over_limit(k: dict, cold: bytes, hk: bytes) -> None:
    section(f"R9 an order over the size limit ({H.MAX_USD:,} USD): the gateway refuses it")
    rec = C.buy(k["buyer4"], NETUID, (H.MAX_USD + 1) * USDC, cold, hk)
    chk(rec["status"] == "rejected" and "limit" in (rec.get("error") or ""), f"refused: {rec.get('error')}")
    results["flows"]["R9_over_limit"] = rec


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
        cold, hk = pub(ss58_of("buyer")), pub(ensure_hotkey("buyer", "e2e"))
        r8_blocked_coin(k, cold, hk)
        r9_over_limit(k, cold, hk)
        r4_crash_cash_out(k)
        r3_crash_pay_in(k, cold, hk)
        r1_buyer_walks(k, cold, hk)
        r2_bond_then_walk(k, cold, hk)
        r5_cheat_terms(k, cold, hk)
        r6_never_bonds(k, cold, hk)
        r7_struck_out(k, cold, hk)
        ok = all(c["ok"] for c in results["checks"])
        section("STEP 7h PASS" if ok else "STEP 7h FAIL")
    except CheckFailed as e:
        section(f"STEP 7h FAIL: {e}")
    finally:
        stop_feed.set()
        for n in list(T.procs):
            T.stop(n)
        results["deployment"] = dep
        (RUN / "step7h.json").write_text(json.dumps(results, indent=1, default=hx))
        src = ROOT / "runs" / "hl-gateway-orders.json"
        if src.exists():
            (RUN / src.name).write_text(src.read_text())
        say(f"  results: {RUN.relative_to(ROOT)}/step7h.json")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
