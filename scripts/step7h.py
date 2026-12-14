"""Step 7h: when a party fails. The same service as step 5h (gateway, two fillers, a keeper), with a
filler that misbehaves on purpose and a buyer that walks away. No one posts a bond: a customer can
only ever get its coin back or what it bought, and the gateway's strikes stand behind the parties'
promises; the keeper finishes trades for parties that went offline; nothing is ever stuck.

  R1 the buyer walks away after the filler locks, keeping its secret: every lock comes back, and
     the gateway counts a strike against the buyer
  R2 a filler wins and never locks: a buyer's signed lock it never sends lapses unused (the USDC
     never moves); a buyer's USDT locked by transaction comes back after its deadline; two strikes
  R3 a filler crashes right after it locks for a pay-in: restarted, it finishes from its saved secret
     once the buyer has handed over its own, and the buyer gets its Gamma
  R4 a filler crashes after it locks for a cash-out: restarted, it takes the seller's TAO and pays
     the seller
  R5 a filler locks under other terms (one rao less Gamma): the buyer keeps its secret, every lock
     comes back, and the gateway counts a strike against the filler
  R6 a filler takes the buyer's USDC with both secrets and never completes its own lock: the
     keeper completes it with the published secrets, and the buyer gets its Gamma
  R7 three strikes within an hour: the gateway leaves the filler's quotes out; and a filler that
     is no miner of the service's subnet is not heard at all
  R8 a blacklisted address, or a paused coin: the buyer refuses before anything is locked
  R9 an order over the size limit: the gateway refuses it
  R10 a subnet where alpha could get stuck (stake transfers off, or next in line to be pruned): an
     open alpha lock waits until transfers are on again; no new alpha order or lock; Gamma still
     comes from TAO
  R11 requests in another's name (a quote, a cancel, a buyer's signed lock, signed by the wrong key)
     are refused, while an order binds no one until its buyer signs or locks; a resting seller that
     is offline is not matched, and is once it says it is online
  R12 malformed and oversized requests, bad fields, orders without funds and too many live orders are
     refused; the gateway restarts without losing orders or strikes
  R13 coin prices come from a feed on the coin's chain: a price move changes what an order is worth;
     a stale price stops orders in that coin, and only in that coin

Base (anvil) is moved forward in time for the customers' deadlines; Bittensor runs in real time, so
the fillers' locks there (which outlive the customers' by the margin) are waited out. Base then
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
import subnets  # noqa: E402
from common import USDC, gateway_url, http, hx, post_signed  # noqa: E402
from nowdus import (ALPHA, BT, OUTSIDE, RAO, ROOT, STAKING, SUBNET, CheckFailed, btcli_try,  # noqa: E402
                    ensure_hotkey, eth_call, evm_key, feed_price, gamma_deposit, mapped_account, pub, say, section,
                    ss58_of, stake_of)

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
usdc_of, coin_of = S3H.usdc_of, S3H.coin_of


def b(x: str) -> bytes:
    return bytes.fromhex(x[2:])


def warp(seconds: int, chain: str = "base") -> None:
    """Moves an anvil chain's clock forward (Bittensor can't be: its waits are real)."""
    OUTSIDE[chain].rpc_result("evm_increaseTime", [seconds])
    OUTSIDE[chain].rpc_result("evm_mine", [])


def strikes() -> dict:
    return http("GET", gateway_url("/strikes"))[1]["strikes"]


def back_after_deadline(lid: bytes, whose: str) -> None:
    """Waits for a filler's Bittensor lock to go back to it after its deadline (a keeper sends the
    refund). Bittensor runs in real time: the wait is as long as the lock has left."""
    left = H.bt_lock(dep, lid)["deadline"] - H.bt_now()
    T.wait_for(f"{whose} lock on Bittensor to come back", lambda: H.bt_lock(dep, lid)["state"] == "refunded",
               max(left, 0) + 4 * P["step_s"])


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
    section("R1 the buyer walks away after the filler locks, keeping its secret: every lock comes back")
    buyer, x = k["buyer4"], 20 * USDC
    before = usdc_of(buyer.address)
    rec = C.buy(buyer, NETUID, x, cold, hk, release=False)
    o = S5H.order(rec["order"])
    a = o["award"]
    chk(rec["status"] == "counter_locked" and usdc_of(buyer.address) == before - x,
        f"both sides locked ({a['by']} won); the buyer keeps its secret and never hands it over")
    o = S5H.wait_status(rec["order"], DONE, 3 * P["step_s"])
    chk(o["status"] == "refunded" and strikes().get(buyer.address.lower()) == 1,
        f"the gateway marks the order refunded and counts a strike against the buyer "
        f"({o['history'][-1].get('reason')})")
    warp(H.plan(o)["customer_life"] + 1)
    T.wait_for("the buyer's USDC to come back", lambda: usdc_of(buyer.address) == before, 30)
    chk(usdc_of(buyer.address) == before, "the buyer's USDC went back to it after its deadline (sent by a keeper)")
    bt_id = b(rec["bt_lock"])
    back_after_deadline(bt_id, f"{a['by']}'s")
    chk(H.bt_lock(dep, bt_id)["state"] == "refunded", f"{a['by']}'s TAO lock went back to it after its deadline, "
        "which outlives the buyer's: it lost only time")
    record("R1_buyer_walks", rec, o, usdc=x / USDC)


def r2_never_locks(k: dict, cold: bytes, hk: bytes) -> None:
    section("R2 a filler wins and never locks: a signed lock it never sends lapses; a lock made by transaction "
            "comes back")
    filler_x("--never-lock")
    buyer, x = k["buyer4"], 20 * USDC
    fx = k["filler-x"].address.lower()
    before = usdc_of(buyer.address)
    rec = C.buy(buyer, NETUID, x, cold, hk)
    o = S5H.wait_status(rec["order"], DONE, 4 * P["step_s"])
    chk(o["award"]["by"] == "filler-x" and rec["status"] == "not_locked" and o["status"] == "no_counter_lock"
        and usdc_of(buyer.address) == before,
        f"filler-x won and never sent the buyer's signed lock: the signature lapsed unused, the USDC never left "
        f"({rec.get('error')})")
    chk(strikes().get(fx) == 1, "the gateway counts a strike against filler-x")
    record("R2_never_sends", rec, o, usdc=x / USDC)

    usdt0 = coin_of("USDT", buyer.address)
    rec = C.buy(buyer, NETUID, x, cold, hk, token="USDT")
    o = S5H.wait_status(rec["order"], DONE, 3 * P["step_s"])
    chk(o["award"]["by"] == "filler-x" and rec["status"] == "no_counter_lock" and o["status"] == "no_counter_lock"
        and coin_of("USDT", buyer.address) == usdt0 - x,
        f"a USDT buy, locked by the buyer's own transactions: filler-x won and never locked ({rec['status']})")
    warp(H.plan(o)["customer_life"] + 1)
    T.wait_for("the buyer's USDT to come back", lambda: coin_of("USDT", buyer.address) == usdt0, 30)
    chk(coin_of("USDT", buyer.address) == usdt0, "the buyer's USDT went back to it after its deadline (sent by a keeper)")
    chk(strikes().get(fx) == 2, "a second strike against filler-x")
    record("R2_never_locks", rec, o, usdt=x / USDC)


def r3_crash_pay_in(k: dict, cold: bytes, hk: bytes) -> None:
    section("R3 a filler crashes right after it locks: restarted, it finishes from its saved secret")
    filler_x("--exit-after-lock")
    buyer, x = k["buyer4"], 20 * USDC
    fx = k["filler-x"].address
    before, g0 = usdc_of(fx), gamma_deposit(NETUID, hk)["balance"]
    rec = C.buy(buyer, NETUID, x, cold, hk, wait_delivery=False)
    T.wait_for("filler-x to stop after its lock", lambda: T.procs["filler-x"].poll() is not None, 10)
    chk(rec["status"] == "released", f"filler-x stopped right after its lock; the buyer checked that lock and handed "
        f"over its secret all the same ({rec['status']})")
    filler_x()  # restarted: it finds the order released and finishes it with its saved secret
    o = S5H.wait_status(rec["order"], DONE, 3 * P["step_s"])
    got = gamma_deposit(NETUID, hk)["balance"] - g0
    chk(o["award"]["by"] == "filler-x" and o["status"] == "settled" and got >= o["award"]["out"],
        f"restarted, filler-x took the USDC and completed its lock: the buyer got {got / RAO:.6f} Gamma "
        f"({o['status']})")
    chk(usdc_of(fx) - before == x - S5H.fee_of(x), "filler-x was paid the USDC minus the fee")
    T.stop("filler-x")
    record("R3_crash_pay_in", rec, o, usdc=x / USDC)


def r4_crash_cash_out(k: dict) -> None:
    section("R4 a filler crashes after it locks for a cash-out: restarted, it takes the seller's TAO and pays the "
            "seller")
    filler_x("--exit-after-lock")
    seller, tao = k["seller_evm"], RAO // 20
    box: dict = {}
    sale = threading.Thread(target=lambda: box.update(rec=C.sell(seller, 0, tao, None, seller)), daemon=True)
    sale.start()
    T.wait_for("filler-x to stop right after its lock", lambda: T.procs["filler-x"].poll() is not None,
               3 * P["step_s"])
    filler_x()  # restarted: it finds the order released and finishes it with its saved secret
    sale.join(4 * P["step_s"])
    rec = box.get("rec") or {}
    chk(rec.get("order") is not None, f"the sale ran to its end ({rec.get('status') or 'no answer'})")
    o = S5H.wait_status(rec["order"], DONE, 3 * P["step_s"])
    lk = H.bt_lock(dep, b(rec["bt_lock"]))
    chk(o["award"]["by"] == "filler-x" and rec["status"] == "claimed" and o["status"] == "settled",
        f"the seller handed over its secret while filler-x was down; restarted, filler-x paid it ({o['status']})")
    chk(lk["state"] == "delivered" and lk["coldkey"] == mapped_account(k["filler-x"].address),
        "filler-x took the seller's TAO with both secrets: it went to filler-x's coldkey")
    T.stop("filler-x")
    record("R4_crash_cash_out", rec, o, tao=tao / RAO)


def r5_cheat_terms(k: dict, cold: bytes, hk: bytes) -> None:
    section("R5 a filler locks under other terms (one rao less Gamma): the buyer keeps its secret; every lock "
            "comes back")
    filler_x("--cheat-terms")
    buyer, x = k["buyer4"], 20 * USDC
    before = usdc_of(buyer.address)
    rec = C.buy(buyer, NETUID, x, cold, hk)
    o = S5H.wait_status(rec["order"], DONE, 3 * P["step_s"])
    chk(rec["status"] == "bad_counter_lock" and o["status"] == "bad_counter_lock" and not o.get("customer_secret"),
        f"the buyer and the gateway saw the lock's terms differ; the buyer kept its secret ({rec.get('error')})")
    chk(strikes().get(k["filler-x"].address.lower()) == 3, "a third strike against filler-x")
    warp(H.plan(o)["customer_life"] + 1)
    T.wait_for("the buyer's USDC to come back", lambda: usdc_of(buyer.address) == before, 30)
    chk(usdc_of(buyer.address) == before, "the buyer's USDC came back after its deadline (sent by a keeper)")
    bt_id = b(rec["bt_lock"])
    back_after_deadline(bt_id, "filler-x's")
    chk(H.bt_lock(dep, bt_id)["state"] == "refunded", "filler-x's TAO lock went back to it after its deadline")
    record("R5_cheat_terms", rec, o, usdc=x / USDC)


def r6_keeps_both(k: dict, cold: bytes, hk: bytes) -> None:
    section("R6 a filler takes the buyer's USDC and never completes its own lock: the keeper completes it")
    filler_x("--keep-both")
    buyer, x = k["buyer4"], 20 * USDC
    fx = k["filler-x"].address
    before, g0 = usdc_of(fx), gamma_deposit(NETUID, hk)["balance"]
    rec = C.buy(buyer, NETUID, x, cold, hk)
    o = S5H.wait_status(rec["order"], DONE, 3 * P["step_s"])
    got = gamma_deposit(NETUID, hk)["balance"] - g0
    chk(o["award"]["by"] == "filler-x" and "claimed" in [h["status"] for h in o["history"]]
        and usdc_of(fx) - before == x - S5H.fee_of(x),
        "filler-x took the buyer's USDC with both secrets, and stopped there")
    lg = H.last_log(dep, "bittensor", [H.REVEALED, hx(b(rec["bt_lock"]))])
    by = BT.rpc_result("eth_getTransactionByHash", [lg["transactionHash"]])["from"].lower() if lg else None
    chk(by == k["keeper"].address.lower(),
        f"the keeper revealed filler-x's lock with the secrets the claim published (sent by {by})")
    chk(rec["status"] == "delivered" and o["status"] == "settled" and got >= o["award"]["out"],
        f"the buyer got {got / RAO:.6f} Gamma, at least the quote; the order settled ({o['status']})")
    chk(not strikes().get(fx.lower()), "no strike against filler-x: the trade settled")
    T.stop("filler-x")
    record("R6_keeps_both", rec, o, usdc=x / USDC)


def r7_struck_out(k: dict, cold: bytes, hk: bytes) -> None:
    section("R7 three strikes within an hour: the gateway leaves the filler's quotes out; and a filler that "
            "is no miner of our subnet is not heard at all")
    filler_x()
    T.start("filler-y", PY, "services/hl_filler.py", "--name", "filler-y", "--spread-bps", "-200",
            "--quote-without-uid")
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


def sudo(call: str, args: dict, done) -> None:
    """A root call on the local chain (alice is sudo there), resent until it takes effect: root too
    waits out a subnet's admin freeze window."""
    for _ in range(60):
        if done():
            return
        btcli_try("call", f"AdminUtils.{call}", "--args", json.dumps(args), "--sudo", "-w", "alice", "-y")
        if done():
            return
        time.sleep(3)
    raise CheckFailed(f"root call {call} {args} did not take effect")


def transfers(netuid: int, on: bool) -> None:
    sudo("sudo_set_toggle_transfer", {"netuid": netuid, "toggle": on},
         lambda: BT.call(SUBNET, "getSubnetCapacityConfig(uint16)", (netuid,), subnets.CAPACITY)[9] == on)


def net_limits() -> tuple:
    return BT.call(SUBNET, "getGlobalNetworkLimits()", (), subnets.LIMITS)


def r10_unsafe_subnet(k: dict, cold: bytes, hk: bytes) -> None:
    section("R10 a subnet where alpha could get stuck (stake transfers off, or next in line to be pruned): an open "
            "alpha lock waits; no new alpha order or lock; Gamma still comes from TAO")
    seller, shk, buyer, hp = k["seller_evm"], k["seller_hk"], k["buyer4"], dep["hashpayin"]
    alpha, x = T.alpha_for_usd(20), 20 * USDC
    flow = results["flows"]["R10_unsafe_subnet"] = {}

    # A. A lock already open when the subnet's transfers go off.
    fs, fh = H.new_secret()
    cs, ch = H.new_secret()
    h = H.lock_hash(fh, ch)
    BT.tx(seller, STAKING, "approve(address,uint256,uint256)", (hp, NETUID, alpha))
    rc = BT.tx(seller, hp, H.LOCK_ALPHA, (h, NETUID, cold, H.ZERO32, shk, alpha, 0, H.bt_now() + 600))
    lid = H.lock_id(seller.address, h)
    chk(rc["status_ok"], f"the seller locked {alpha / RAO:.6f} alpha for the buyer's coldkey")
    held0 = stake_of(shk, cold, NETUID)
    transfers(NETUID, False)
    try:
        say(f"  root turned stake transfers off on subnet {NETUID}")
        rc_r = BT.tx(seller, hp, H.REVEAL, (lid, fs, cs))
        err = H.call_error(BT, hp, seller.address, "deliver(bytes32)", (lid,))
        time.sleep(10)  # the keeper sees the reveal and tries to deliver
        chk(rc_r["status_ok"] and err and H.bt_lock(dep, lid)["state"] == "revealed",
            f"the secrets are out, but deliver reverts while transfers are off ({err if len(err or '') > 2 else 'no reason'}"
            "): the alpha waits in the contract")

        # B. New orders on the subnet while transfers are off.
        # alpha is staked on a registered hotkey (the gateway refuses others first): the seller's
        r_buy = C.buy(buyer, NETUID, x, cold, shk, want="alpha")
        r_sell = C.sell(seller, NETUID, alpha, shk, seller)
        chk(all(r["status"] == "rejected" and "transfers off" in (r.get("error") or "") for r in (r_buy, r_sell)),
            f"the gateway refused an alpha pay-in and an alpha cash-out ({r_buy.get('error')})")
        r_gamma = C.buy(buyer, NETUID, x, cold, hk)
        o = S5H.wait_status(r_gamma["order"], DONE, 120) if r_gamma.get("order") else {}
        chk(r_gamma["status"] == "delivered" and o.get("status") == "settled"
            and o["award"]["lock_kind"] == "tao_to_gamma",
            f"a Gamma pay-in settled, made from TAO ({(o.get('award') or {}).get('lock_kind')}): no alpha was locked")
        S5H.show_history(o)
    except BaseException:
        transfers(NETUID, True)  # leave the chain as the other steps expect it
        raise

    # C. Transfers on again: the waiting lock is delivered.
    transfers(NETUID, True)
    say(f"  root turned stake transfers on again on subnet {NETUID}")
    T.wait_for("the open alpha lock to be delivered", lambda: H.bt_lock(dep, lid)["state"] == "delivered", 60)
    d = H.delivery(dep, lid)
    got = stake_of(shk, cold, NETUID) - held0
    chk(d and d["out"] >= alpha - 2 and got >= d["out"] - 1,
        f"transfers on: the keeper delivered the waiting lock; the buyer's coldkey got {got / RAO:.6f} alpha")

    # D. The subnet next in line to be pruned: root lowers the subnet limit to the number of subnets
    # and ends every subnet's immunity, so the next registration would dissolve the cheapest one.
    lim = net_limits()
    old_limit, total, old_immunity = lim[4], lim[5], lim[6]
    try:
        sudo("sudo_set_subnet_limit", {"max_subnets": total - 1}, lambda: net_limits()[4] == total - 1)
        sudo("sudo_set_network_immunity_period", {"immunity_period": 0}, lambda: net_limits()[6] == 0)
        say(f"  root set the subnet limit to {total - 1} (the number of subnets) and immunity to 0")
        time.sleep(subnets.CACHE_S + 1)
        watch = sorted(subnets.prune_watch())
        # Which subnets are cheapest depends on the trading so far: test one of the two whose alpha
        # the tests trade that is in line.
        target = next((n for n in (NETUID, k["plain"]) if n in watch), None)
        r_pruned = C.buy(buyer, target, x, cold, shk, want="alpha") if target is not None else {"status": "not run"}
        chk(target is not None and r_pruned["status"] == "rejected" and "dissolved" in (r_pruned.get("error") or ""),
            f"subnets {watch} could be pruned next: the gateway refused an alpha pay-in on subnet {target} "
            f"({r_pruned.get('error')})")
    finally:
        sudo("sudo_set_subnet_limit", {"max_subnets": old_limit}, lambda: net_limits()[4] == old_limit)
        sudo("sudo_set_network_immunity_period", {"immunity_period": old_immunity},
             lambda: net_limits()[6] == old_immunity)
    time.sleep(subnets.CACHE_S + 1)
    chk(subnets.alpha_risk(NETUID) is None, f"limit ({old_limit}) and immunity restored: the subnet is safe again")
    flow.update(waiting_lock=hx(lid), delivered=d["out"] if d else None, refused=[r_buy, r_sell, r_pruned],
                gamma_order=o.get("id"), prune_watch=watch)


def r11_not_yours(k: dict, cold: bytes, hk: bytes) -> None:
    section("R11 requests in another's name are refused; a resting seller that is offline is not matched")
    mallory, buyer, fa = evm_key("mallory"), k["buyer4"], k["filler-a"]
    flow = results["flows"]["R11_not_yours"] = {}
    _, h = H.new_secret()
    body = {"kind": "pay_in", "netuid": NETUID, "chain": "base", "token": "USDC", "amount": 20 * USDC,
            "buyer": buyer.address, "coldkey": hx(cold), "hotkey": hx(hk), "customer_hash": hx(h)}
    # An order needs no signature: until its buyer signs its lock or locks, it binds no one. Open for
    # quotes: a quote in filler-a's name and a cancel, both signed by another key.
    st, o = http("POST", gateway_url("/orders"), body)
    chk(st == 200, "an order in buyer4's name needs no signature: it costs buyer4 nothing until it signs or locks")
    q = {"filler": "filler-a", "uid": None, "out": 10**15, "payee": fa.address, "locker": fa.address}
    st_q, r_q = post_signed(mallory, f"/orders/{o['id']}/quote", q)
    st_c, r_c = post_signed(mallory, f"/orders/{o['id']}/cancel", {})
    st_own, own = C.cancel(buyer, o["id"])
    quoted = S5H.wait_status(o["id"], ("cancelled",), 10) or {}
    chk(st_q == 401 and st_c == 401 and st_own == 200
        and not any(x["out"] == q["out"] for x in quoted.get("quotes", [])),
        f"a quote in filler-a's name and a cancel, signed by another key: refused ({r_q.get('error')}; "
        f"{r_c.get('error')}); buyer4 cancelled its own order")

    # An awarded order: a signed lock for it, signed by another key, or by buyer4 for a lock that pays
    # another. The gateway takes neither; the order expires with nothing locked, and no one is struck.
    _, h2 = H.new_secret()
    before = strikes()
    st, so = http("POST", gateway_url("/orders"), {**body, "customer_hash": hx(h2)})
    chk(st == 200, f"buyer4's second order was taken ({so.get('error')})")
    a = S5H.wait_status(so["id"], ("awarded",), 30)
    p = H.plan(a)
    deadline, valid_before = H.base_now() + p["customer_life"], H.base_now() + p["sign_s"]

    def signed_lock(signer, payee: str) -> tuple[int, dict]:
        typed = H.authorization(dep, "base", "USDC", buyer.address, b(a["hashlock"]), payee, a["amount"], deadline,
                                valid_before)
        return http("POST", gateway_url(f"/orders/{a['id']}/authorize"),
                    {**H.sign_authorization(signer, typed), "deadline": deadline, "valid_before": valid_before})
    st_m, r_m = signed_lock(mallory, a["award"]["payee"])
    st_p, r_p = signed_lock(buyer, mallory.address)
    chk(st_m == 401 and st_p == 401 and not T.get_order(a["id"]).get("authorization"),
        f"a signed lock for buyer4's order, signed by another key, or by buyer4 for a lock that pays another: "
        f"refused ({r_m.get('error')})")
    flow.update(quote=r_q, cancel=r_c, signed_lock=r_m, signed_lock_other_payee=r_p)

    # A resting seller with a better price than the fillers, offline: not matched.
    seller, shk = k["seller_evm"], k["seller_hk"]
    alpha = T.alpha_for_usd(60)
    spot = eth_call(ALPHA, "getAlphaPrice(uint16)", (NETUID,), ("uint256",)) // RAO
    limit = T.rao_to_usdc(spot) * 998 // 1_000
    rest = C.sell(seller, NETUID, alpha, shk, seller, min_amount=alpha * limit // RAO, rest=True)
    chk(rest["status"] == "resting", f"a seller's order rests at {limit / USDC:,.2f} USD per alpha; no match server")
    x = max(20 * USDC, alpha * limit // RAO // 2)  # half the rest: above the least lock however dear alpha is
    r1 = C.buy(buyer, NETUID, x, cold, hk)
    o1 = S5H.wait_status(r1["order"], DONE, 120)
    chk(r1["status"] == "delivered" and o1["status"] == "settled" and not o1["award"]["by"].startswith("match:"),
        f"the offline seller was not matched: {o1['award']['by']} filled the buyer instead")
    server = C.MatchServer("seller", seller, seller, rest["order"], rest["terms"]).start()
    time.sleep(1)
    r2 = C.buy(buyer, NETUID, x, cold, hk)
    o2 = S5H.wait_status(r2["order"], DONE, 120)
    server.stop.set()
    chk(r2["status"] == "delivered" and o2["status"] == "settled" and o2["award"]["by"].startswith("match:"),
        f"once its match server said it was online, the seller was matched ({o2['award']['by']})")
    st, co = C.cancel(seller, rest["order"])
    chk(st == 200 and co["status"] == "cancelled" and seller.address.lower() not in strikes(),
        "the seller cancelled the rest of its order, with no strike for the time it was offline")
    flow.update(offline=o1["award"]["by"], online=o2["award"]["by"])
    S5H.show_history(o2)
    gone = S5H.wait_status(a["id"], DONE, 3 * P["step_s"] + 60)
    chk(gone["status"] == "expired" and strikes() == before,
        "the order with no signed lock from its buyer expired with nothing locked, and no one was struck")
    flow.update(unsigned=gone["status"])


def raw_post(path: str, data: bytes, length: int | None = None) -> int:
    """A POST with any bytes as the body (and any Content-Length): the HTTP status."""
    import urllib.error
    import urllib.request
    req = urllib.request.Request(gateway_url(path), data, {"Content-Type": "application/json",
                                                           "Content-Length": str(length or len(data))})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except (ConnectionError, urllib.error.URLError):
        return 0


def r12_bad_requests(k: dict, cold: bytes, hk: bytes) -> None:
    section("R12 malformed requests, orders without funds and too many live orders are refused; the gateway "
            "restarts without losing orders or strikes")
    buyer, seller, shk, mallory = k["buyer4"], k["seller_evm"], k["seller_hk"], evm_key("mallory")
    flow = results["flows"]["R12_bad_requests"] = {}
    codes = {"not JSON": raw_post("/orders", b"{not json"), "a JSON list": raw_post("/orders", b"[1, 2]"),
             "65 KiB": raw_post("/orders", b"{" + b" " * (65 * 1024) + b"}")}
    chk(codes == {"not JSON": 400, "a JSON list": 400, "65 KiB": 413},
        f"a body that is not JSON, not an object, or too long: refused {codes}")
    _, h = H.new_secret()
    good = {"kind": "pay_in", "netuid": NETUID, "chain": "base", "token": "USDC", "amount": 20 * USDC,
            "buyer": buyer.address, "coldkey": hx(cold), "hotkey": hx(hk), "customer_hash": hx(h)}
    bad = {"a negative amount": {**good, "amount": -5},
           "a 31-byte customer_hash": {**good, "customer_hash": hx(h)[:-2]},
           "an amount as text": {**good, "amount": "20000000"}}
    got = {what: http("POST", gateway_url("/orders"), body) for what, body in bad.items()}
    chk(all(st == 400 for st, _ in got.values()),
        "bad fields refused: " + "; ".join(f"{w} ({r.get('error')})" for w, (st, r) in got.items()))
    st, r = http("POST", gateway_url("/orders"), {**good, "buyer": mallory.address})
    chk(st == 400 and "holds less" in r.get("error", ""), f"an order from an address without the coin: refused "
                                                         f"({r.get('error')})")
    # Live orders per address: resting sales (never awarded, so no one is struck), then one too many.
    limit = H.CONFIG["gateway"].get("max_open", 5)
    alpha = T.alpha_for_usd(5)
    rests = [C.sell(seller, NETUID, alpha, shk, seller, min_amount=10**12, rest=True) for _ in range(limit)]
    extra = C.sell(seller, NETUID, alpha, shk, seller, min_amount=10**12, rest=True)
    cancelled = [C.cancel(seller, r["order"])[0] for r in rests if r.get("order")]
    chk(all(r["status"] == "resting" for r in rests) and extra["status"] == "rejected"
        and "live orders" in (extra.get("error") or "") and cancelled == [200] * limit,
        f"{limit} live orders from one address taken, one more refused ({extra.get('error')}); all cancelled")
    # A restart: the gateway reads its orders and strikes back.
    before = strikes()
    some = rests[0]["order"]
    T.stop("hl-gateway")
    (RUN / "hl-gateway.log").rename(RUN / "hl-gateway-before-restart.log")
    T.start("hl-gateway", PY, "services/hl_gateway.py")
    T.wait_for("gateway", lambda: http("GET", gateway_url("/strikes"))[0] == 200)
    st, o = http("GET", gateway_url(f"/orders/{some}"))
    chk(strikes() == before and st == 200 and o["status"] == "cancelled",
        f"after a restart the gateway still knows its orders and strikes ({before})")
    flow.update(codes=codes, bad={w: r for w, (st, r) in got.items()}, no_funds=r, too_many=extra, strikes=before)


def r13_prices(k: dict, cold: bytes, hk: bytes) -> None:
    section("R13 coin prices come from a feed on each chain: a price move changes an order's size; a stale "
            "price stops orders in that coin only")
    base, owner, buyer = OUTSIDE["base"], k["base_deployer"], k["buyer4"]
    feed = dep["chains"]["base"]["feeds"]["ETH"]
    eth = H.MAX_USD * 96 * 10**18 // (100 * 3_000)  # 96% of the per-order limit at 3,000 USD, over it at 3,300

    def order(token: str, amount: int) -> tuple[int, dict]:
        """Places a pay-in and cancels it at once if it was taken (so it is never awarded)."""
        _, h = H.new_secret()
        st, r = http("POST", gateway_url("/orders"), {"kind": "pay_in", "netuid": NETUID, "chain": "base",
                                                      "token": token, "amount": amount, "buyer": buyer.address,
                                                      "coldkey": hx(cold), "hotkey": hx(hk), "customer_hash": hx(h)})
        if st == 200:
            C.cancel(buyer, r["id"])
        return st, r

    def set_eth(usd: int, age_s: int = 0) -> None:
        base.tx(owner, feed, "setAnswer(int256)", (usd * 10**8,))
        if age_s:
            now = int(base.rpc_result("eth_getBlockByNumber", ["latest", False])["timestamp"], 16)
            base.tx(owner, feed, "setUpdatedAt(uint256)", (now - age_s,))
        time.sleep(3.5)  # the parties keep a price for 3 s

    set_eth(3_000)
    st1, r1 = order("ETH", eth)
    set_eth(3_300)
    st2, r2 = order("ETH", eth)
    chk(st1 == 200 and st2 == 400 and "limit" in r2.get("error", ""),
        f"{eth / 10**18:g} ETH at 3,000 USD: taken; at 3,300 USD the same order is over the limit ({r2.get('error')})")
    set_eth(3_000, age_s=2 * 3600)
    st3, r3 = order("ETH", eth)
    st4, _ = order("USDC", 20 * USDC)
    set_eth(3_000)
    chk(st3 == 400 and "old" in r3.get("error", "") and st4 == 200,
        f"an ETH price 2 hours old stops ETH orders ({r3.get('error')}); USDC orders go on")
    results["flows"]["R13_prices"] = {"eth_3000": st1, "eth_3300": r2, "eth_stale": r3, "usdc_while_stale": st4}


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
        r6_keeps_both(k, cold, hk)  # before filler-x's strikes (R2, R5) shut it out
        r2_never_locks(k, cold, hk)
        r5_cheat_terms(k, cold, hk)
        r7_struck_out(k, cold, hk)
        r10_unsafe_subnet(k, cold, hk)
        r11_not_yours(k, cold, hk)
        r12_bad_requests(k, cold, hk)
        r13_prices(k, cold, hk)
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
