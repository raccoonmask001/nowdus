"""Step 5h: the whole service on hash locks, end to end: gateway, filler bots and customers, on a
subnet with Gamma and on one without. No attester, no validator key; the gateway has no key.

  A  pay-in for Gamma (subnet with Gamma): two fillers quote, the better one wins, sends the buyer's
     signed USDC lock (the buyer sends no transaction) and delivers once the buyer hands over its
     secret
  B  pay-in for alpha (subnet without Gamma; the default there)
  C  pay-in for TAO (subnet without Gamma)
  D  cash-out: a seller sells alpha to the best filler for USDC
  D2 cash-out of TAO: a seller sells TAO to the best filler for USDC
  E  pay-in for Gamma again: the filler delivers the alpha it bought in D, burned into the buyer's
     Gamma (no pool trade), so cash-out alpha ends up as a customer's Gamma
  F  match: a resting seller's alpha burned into a buyer's Gamma, the seller online to lock it
  G  a filler wins and never sends the buyer's signed lock: the signature lapses unused, the USDC
     never moves, and the gateway counts a strike against the filler
  H  other chains, same code: Gamma bought with USDC on Arbitrum (signed there); TAO bought with
     BSC's 18-decimal USDC (locked by transaction); TAO sold for BNB on BSC
  Z  totals: fees, nothing left in the contracts, the gateway holds no key

Every trade is under two secrets, the customer's and the winner's; the customer hands its secret
over (through the gateway) once it has checked the winner's lock, and no one posts a bond.

Run after step0.sh. Usage: step5h.py [netuid]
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
from common import CONFIG, USDC, gateway_url, http, hx  # noqa: E402
from nowdus import (ALPHA, BT, CHAIN_CONFIG, OUTSIDE, RAO, ROOT, CheckFailed, eth_call, evm_key, feed_price, gamma_deposit,  # noqa: E402
                    gamma_str, mapped_account, no_trade_in, pool_deltas, pub, say, section, sim_mint_gamma,
                    ss58_of, stake_of, ensure_hotkey)

NETUID = T.NETUID
STAMP = time.strftime("%Y%m%d-%H%M%S")
RUN = ROOT / "runs" / f"step5h-{STAMP}"
FEE_BPS = CONFIG["escrow"]["fee_bps"]
FILLERS = [("filler-a", 100), ("filler-b", 150)]  # within the 2% limit
DONE = {"settled", "refunded", "no_counter_lock", "bad_lock", "bad_counter_lock", "expired", "unfilled"}
PY = T.PY

results = T.results
results.update(step="5h", flows={}, txs={})
dep = T.dep


def chk(ok: bool, what: str) -> None:
    T.chk(ok, what)


usdc_of, coin_of = S3H.usdc_of, S3H.coin_of


def fee_of(x: int) -> int:
    return x * FEE_BPS // 10_000


def order(oid: str) -> dict:
    return T.get_order(oid)


def wait_status(oid: str, statuses: set, timeout: float = 120) -> dict:
    return T.wait_order(oid, statuses, timeout)


def record(flow: str, rec: dict, o: dict | None = None, **extra) -> None:
    r = {k: v for k, v in rec.items() if k not in ("txs",)}
    r["txs"] = rec.get("txs", [])
    if o:
        r["gateway_history"] = [{"status": h["status"], "s": round(h["t"] - o["created"], 2)} for h in o["history"]]
    for t in rec.get("txs", []):
        say(f"  {t['chain']:9} {t['name']}: {t['tx']} block {t['block']} gas {t['gas']:,} "
            f"{'success' if t['ok'] else 'REVERTED'}")
    if "t_delivered" in rec:
        r["seconds_order_to_delivered"] = round(rec["t_delivered"] - rec["t0"], 1)
    results["flows"][flow] = {**r, **extra}


def show_history(o: dict) -> None:
    say("  gateway: " + " -> ".join(f"{h['status']} ({h['t'] - o['created']:.1f}s)" for h in o["history"]))


# ---------- setup ----------

def setup() -> dict:
    S3H.RUN = RUN
    k = S3H.setup()  # an anvil per chain, mock coins, HashEscrows, HashPayIn, the second subnet, filler-a's funds
    for n in ("filler-b", "filler-x", "buyer4", "keeper"):
        k[n] = evm_key(n)
    for chain, c in CHAIN_CONFIG.items():
        for n in ("filler-b", "filler-x", "buyer4", "keeper"):
            OUTSIDE[chain].rpc_result("anvil_setBalance", [k[n].address, hex(100 * 10**18)])
        for n, amount in (("filler-b", 5_000), ("buyer4", 1_000)):
            for sym, decimals in c["tokens"].items():
                OUTSIDE[chain].tx(k["base_deployer"], dep["chains"][chain]["tokens"][sym], "mint(address,uint256)",
                                  (k[n].address, amount * 10**decimals))
    for n, tao in (("filler-b", 30), ("filler-x", 30), ("buyer4", 1), ("keeper", 2)):
        T.fund_bt(k[n], tao)
    for n in ("filler-a", "filler-b", "filler-x"):  # fillers are miners of our subnet
        T.ensure_miner(k[n], n)

    section("services: hash-lock gateway (no key), filler bots, and a keeper (gas only)")
    T.start("hl-gateway", PY, "services/hl_gateway.py")
    T.start("keeper", PY, "services/keeper.py")
    T.wait_for("gateway", lambda: http("GET", gateway_url("/orders"))[0] == 200)
    for name, spread in FILLERS:
        T.start(name, PY, "services/hl_filler.py", "--name", name, "--spread-bps", str(spread))
        say(f"  {name}: spread {spread} bps, EVM {k[name].address}")
    time.sleep(2)
    for n, p in T.procs.items():
        check_running(n, p)
    return k


def check_running(n: str, p) -> None:
    chk(p.poll() is None, f"{n} running")


# ---------- scenarios ----------

def scenario_gamma(k: dict, flow: str, title: str, x: int, buyer_cold: bytes, buyer_hk: bytes,
                   expect_kind: str) -> int:
    section(title)
    ref = sim_mint_gamma(NETUID, T.usdc_to_rao(x))[2]
    bal = {n: usdc_of(k[n].address) for n in ("buyer3", "filler-a", "filler-b", "treasury")}
    eth0 = OUTSIDE["base"].balance_wei(k["buyer3"].address)
    dep0 = gamma_deposit(NETUID, buyer_hk)["balance"]
    rec = C.buy(k["buyer3"], NETUID, x, buyer_cold, buyer_hk)
    o = wait_status(rec["order"], DONE, 120)
    show_history(o)
    a = o["award"]
    say("  quotes: " + ", ".join(f"{q['filler']} {gamma_str(q['out'])} {q.get('via') or ''}" for q in o["quotes"])
        + f"; the pool for all {x / USDC:,.0f} USD: {gamma_str(ref)}")
    chk(rec["status"] == "delivered" and o["status"] == "settled", f"order settled ({rec['status']}, {o['status']}) {rec.get('error') or ''}")
    chk(a["by"] == "filler-a" and a["lock_kind"] == expect_kind,
        f"filler-a won with the best quote and locked {a['lock_kind']} (expected {expect_kind})")
    got = gamma_deposit(NETUID, buyer_hk)["balance"] - dep0
    chk(got >= a["out"], f"buyer's deposit got {gamma_str(got)} Gamma, at least the {gamma_str(a['out'])} quoted")
    chk(usdc_of(k["buyer3"].address) - bal["buyer3"] == -x
        and usdc_of(k["filler-a"].address) - bal["filler-a"] == x - fee_of(x)
        and usdc_of(k["treasury"].address) - bal["treasury"] == fee_of(x),
        "buyer paid the USDC, filler-a got it minus the fee, the treasury got the fee")
    chk(not rec.get("txs") and OUTSIDE["base"].balance_wei(k["buyer3"].address) == eth0,
        "the buyer signed its lock once and sent no transaction: filler-a sent the lock and paid the gas")
    extra = {}
    if expect_kind == "alpha_to_gamma":
        b = rec["delivery_block"]
        delta = pool_deltas(NETUID, b)
        chk(no_trade_in(delta, b), "no trade in the subnet's pool in the delivery block (alpha burned, not sold)")
        extra["pool_deltas"] = {str(kk): v for kk, v in delta.items()}
    record(flow, rec, o, usdc=x / USDC, gamma=got / RAO, quote=a["out"] / RAO, pool_full_usd=ref / RAO,
           quotes={q["filler"]: q["out"] / RAO for q in o["quotes"]}, lock_kind=a["lock_kind"], **extra)
    return fee_of(x)


def scenario_alpha(k: dict, buyer_cold: bytes) -> int:
    plain, plain_hk = k["plain"], k["plain_hk"]
    section(f"B  pay-in for alpha on subnet {plain} (Gamma off): the default there; paid in DAI (18 decimals)")
    flow = "B_pay_in_alpha"
    x = 50 * 10**18
    before, fee0 = stake_of(plain_hk, buyer_cold, plain), coin_of("DAI", k["treasury"].address)
    rec = C.buy(k["buyer3"], plain, x, buyer_cold, plain_hk, token="DAI")
    o = wait_status(rec["order"], DONE, 120)
    show_history(o)
    a = o["award"]
    chk(o["want"] == "alpha" and a["lock_kind"] == "alpha", "the gateway chose alpha: the subnet has Gamma off")
    chk(rec["status"] == "delivered" and o["status"] == "settled", f"order settled ({o['status']})")
    got = stake_of(plain_hk, buyer_cold, plain) - before
    chk(got >= a["out"] - 1, f"the buyer's coldkey got {got / RAO:.9f} alpha staked on the hotkey it chose "
        f"(quote {a['out'] / RAO:.9f})")
    chk(coin_of("DAI", k["treasury"].address) - fee0 == fee_of(x), "the fee was taken in DAI")
    record(flow, rec, o, netuid=plain, dai=x / 10**18, alpha=got / RAO, quote=a["out"] / RAO,
           quotes={q["filler"]: q["out"] / RAO for q in o["quotes"]})
    return 0


def scenario_tao(k: dict, buyer_cold: bytes) -> int:
    plain = k["plain"]
    section(f"C  pay-in for TAO on subnet {plain}, paid in the native coin (ETH)")
    flow = "C_pay_in_tao"
    x = H.from_usd6("ETH", 50 * USDC)
    before, fee0 = S3H.tao_free(ss58_of("buyer")), coin_of("ETH", k["treasury"].address)
    rec = C.buy(k["buyer3"], plain, x, buyer_cold, want="tao", token="ETH")
    o = wait_status(rec["order"], DONE, 120)
    show_history(o)
    a = o["award"]
    got = S3H.tao_free(ss58_of("buyer")) - before
    chk(rec["status"] == "delivered" and o["status"] == "settled" and a["lock_kind"] == "tao",
        f"order settled with a TAO lock ({o['status']})")
    chk(got == a["out"], f"the buyer's coldkey got exactly the {got / RAO:.9f} TAO quoted")
    chk(coin_of("ETH", k["treasury"].address) - fee0 == fee_of(x), "the fee was taken in ETH")
    record(flow, rec, o, netuid=plain, eth=x / 10**18, tao=got / RAO, quotes={q["filler"]: q["out"] / RAO
                                                                             for q in o["quotes"]})
    return 0


def scenario_cash_out(k: dict) -> int:
    section("D  cash-out: a seller sells about 75 USD of alpha to the best filler, paid in USDT")
    flow = "D_cash_out"
    seller, hk = k["seller_evm"], k["seller_hk"]
    alpha = T.alpha_for_usd(75)
    filler_ck = mapped_account(k["filler-a"].address)
    held0 = stake_of(hk, filler_ck, NETUID)
    bal = {n: coin_of("USDT", k[n].address) for n in ("seller_evm", "filler-a", "treasury")}
    rec = C.sell(seller, NETUID, alpha, hk, seller, token="USDT")
    o = wait_status(rec["order"], DONE, 120)
    show_history(o)
    a = o["award"]
    chk(rec["status"] == "claimed" and o["status"] == "settled" and a["by"] == "filler-a",
        f"the seller handed over its secret; filler-a took the alpha and paid the USDT ({o['status']})")
    got = stake_of(hk, filler_ck, NETUID) - held0
    chk(got >= alpha - 3, f"filler-a's coldkey holds the {got / RAO:.6f} alpha on the seller's hotkey (each stake "
        "move may round down a rao)")
    x = a["amount"]
    chk(coin_of("USDT", seller.address) - bal["seller_evm"] == x - fee_of(x)
        and bal["filler-a"] - coin_of("USDT", k["filler-a"].address) == x
        and coin_of("USDT", k["treasury"].address) - bal["treasury"] == fee_of(x),
        f"seller got {(x - fee_of(x)) / USDC:,.2f} USDT; filler-a paid its bid; the fee was taken in USDT")
    record(flow, rec, o, alpha=alpha / RAO, usdt=x / USDC,
           quotes={q["filler"]: q["amount_out"] / USDC for q in o["quotes"]})
    return 0


def scenario_sell_tao(k: dict) -> int:
    section("D2 cash-out of TAO: a seller sells 0.1 TAO to the best filler for USDC")
    flow = "D2_sell_tao"
    seller, tao = k["seller_evm"], RAO // 10
    bal = {n: usdc_of(k[n].address) for n in ("seller_evm", "treasury")}
    rec = C.sell(seller, 0, tao, None, seller)
    o = wait_status(rec["order"], DONE, 120)
    show_history(o)
    a, lk = o["award"], H.bt_lock(dep, bytes.fromhex(rec["bt_lock"][2:]))
    chk(rec["status"] == "claimed" and o["status"] == "settled" and a["by"] == "filler-a" and a["lock_kind"] == "tao",
        f"the seller handed over its secret; filler-a won, took the TAO and paid the USDC ({o['status']})")
    chk(lk["state"] == "delivered" and lk["amount"] == tao and lk["coldkey"] == mapped_account(k["filler-a"].address),
        "the seller's 0.1 TAO went to filler-a's coldkey, and nowhere else")
    x, worth = a["amount"], T.rao_to_usdc(tao)
    chk(usdc_of(seller.address) - bal["seller_evm"] == x - fee_of(x) and usdc_of(k["treasury"].address)
        - bal["treasury"] == fee_of(x) and x >= worth * 98 // 100,
        f"seller got {(x - fee_of(x)) / USDC:,.2f} USDC for TAO worth {worth / USDC:,.2f} (filler-a's 1% spread)")
    record(flow, rec, o, tao=tao / RAO, usdc=x / USDC, quotes={q["filler"]: q["amount_out"] / USDC for q in o["quotes"]})
    return fee_of(x)


def scenario_match(k: dict, buyer_cold: bytes, buyer_hk: bytes) -> int:
    section("F  match: a resting seller's alpha burned into a buyer's Gamma (no filler, no pool trade)")
    flow = "F_match"
    seller, hk = k["seller_evm"], k["seller_hk"]
    x = 100 * USDC
    alpha = T.alpha_for_usd(150)
    spot = eth_call(ALPHA, "getAlphaPrice(uint16)", (NETUID,), ("uint256",)) // RAO
    limit = T.rao_to_usdc(spot) * 998 // 1_000
    rest = C.sell(seller, NETUID, alpha, hk, seller, min_amount=alpha * limit // RAO, rest=True)
    chk(rest["status"] == "resting", f"the seller's order rests at {limit / USDC:,.2f} USD per alpha")
    server = C.MatchServer("seller", seller, seller, rest["order"], rest["terms"]).start()
    bal = {n: usdc_of(k[n].address) for n in ("buyer3", "seller_evm", "treasury")}
    dep0 = gamma_deposit(NETUID, buyer_hk)["balance"]
    rec = C.buy(k["buyer3"], NETUID, x, buyer_cold, buyer_hk)
    o = wait_status(rec["order"], DONE, 120)
    show_history(o)
    a = o["award"]
    chk(a["by"].startswith("match:") and a["lock_kind"] == "alpha_to_gamma",
        f"matched with the resting seller (match {gamma_str(a['match_out'])} vs best filler "
        f"{gamma_str(a['best_filler_out'] or 0)} Gamma)")
    chk(rec["status"] == "delivered" and o["status"] == "settled", f"order settled ({o['status']})")
    got = gamma_deposit(NETUID, buyer_hk)["balance"] - dep0
    chk(got >= a["out"], f"buyer's deposit got {gamma_str(got)} Gamma, at least the {gamma_str(a['out'])} agreed")
    chk(usdc_of(seller.address) - bal["seller_evm"] == x - fee_of(x)
        and usdc_of(k["treasury"].address) - bal["treasury"] == fee_of(x),
        "the seller got the buyer's USDC minus the fee")
    b = rec["delivery_block"]
    delta = pool_deltas(NETUID, b)
    chk(no_trade_in(delta, b), "no trade in the subnet's pool in the burn block")
    server.stop.set()
    st, co = C.cancel(seller, rest["order"])
    chk(st == 200 and co["status"] == "cancelled", "the seller cancelled the rest of its resting order")
    record(flow, rec, o, usdc=x / USDC, gamma=got / RAO, alpha=a["alpha"] / RAO, seller=server.records)
    return fee_of(x)


def scenario_never_locks(k: dict, buyer_cold: bytes, buyer_hk: bytes) -> None:
    section("G  a filler wins and never sends the buyer's signed lock: the USDC never moves")
    flow = "G_never_locks"
    T.start("filler-x", PY, "services/hl_filler.py", "--name", "filler-x", "--spread-bps", "-100", "--never-lock")
    time.sleep(2)
    buyer = k["buyer4"]
    x = 20 * USDC
    before = usdc_of(buyer.address)
    rec = C.buy(buyer, NETUID, x, buyer_cold, buyer_hk)
    T.stop("filler-x")
    o = wait_status(rec["order"], DONE, 4 * H.TIMING["step_s"])
    show_history(o)
    chk(o["award"]["by"] == "filler-x" and rec["status"] == "not_locked" and o["status"] == "no_counter_lock"
        and o.get("authorization") and usdc_of(buyer.address) == before,
        "filler-x won with the best quote; the buyer signed its lock, and filler-x never sent it: the signature "
        f"lapsed unused and the USDC never left ({rec.get('error')})")
    st, r = http("GET", gateway_url("/strikes"))
    chk(r["strikes"].get(k["filler-x"].address.lower()) == 1,
        f"the gateway counts a strike against filler-x ({r['limit']} within an hour leave it out)")
    record(flow, rec, o, usdc=x / USDC)


def scenario_other_chains(k: dict, buyer_cold: bytes, buyer_hk: bytes) -> None:
    """The same HashEscrow code on Arbitrum and BSC; the gateway, fillers and client only take a chain."""
    plain, done = k["plain"], DONE

    section("H1 Arbitrum: pay-in for Gamma with 40 USDC on Arbitrum")
    x = 40 * USDC
    bal = {n: coin_of("USDC", k[n].address, "arbitrum") for n in ("buyer3", "filler-a", "treasury")}
    base0, dep0 = usdc_of(k["buyer3"].address), gamma_deposit(NETUID, buyer_hk)["balance"]
    rec = C.buy(k["buyer3"], NETUID, x, buyer_cold, buyer_hk, chain="arbitrum")
    o = wait_status(rec["order"], done, 120)
    show_history(o)
    a = o["award"]
    got = gamma_deposit(NETUID, buyer_hk)["balance"] - dep0
    lid = bytes.fromhex(rec["base_lock"][2:])
    chk(rec["status"] == "delivered" and o["status"] == "settled" and o["chain"] == "arbitrum"
        and H.base_lock(dep, lid, "arbitrum")["claimed_at"] and not H.base_lock(dep, lid, "base")["exists"]
        and all(t["chain"] in ("arbitrum", "bittensor") for t in rec.get("txs", [])),
        f"order settled with locks on Arbitrum (the buyer's, signed there) and Bittensor only ({o['status']})")
    chk(got >= a["out"], f"buyer's deposit got {gamma_str(got)} Gamma, at least the {gamma_str(a['out'])} quoted "
        f"(filler {a['by']}, {a['lock_kind']})")
    gain = coin_of("USDC", k[a["by"]].address, "arbitrum") - bal.get(a["by"], 0) if a["by"] == "filler-a" else None
    chk(coin_of("USDC", k["buyer3"].address, "arbitrum") - bal["buyer3"] == -x
        and coin_of("USDC", k["treasury"].address, "arbitrum") - bal["treasury"] == fee_of(x)
        and gain in (None, x - fee_of(x)) and usdc_of(k["buyer3"].address) == base0,
        "the buyer paid Arbitrum USDC, the filler got it minus the fee, the fee stays on Arbitrum; Base untouched")
    record("H1_arbitrum_gamma", rec, o, chain="arbitrum", usdc=x / USDC, gamma=got / RAO, quote=a["out"] / RAO,
           lock_kind=a["lock_kind"], quotes={q["filler"]: q["out"] / RAO for q in o["quotes"]})

    section(f"H2 BSC: pay-in for TAO on subnet {plain} with 30 USDC on BSC (18 decimals there)")
    x = 30 * 10**18
    before, fee0 = S3H.tao_free(ss58_of("buyer")), coin_of("USDC", k["treasury"].address, "bsc")
    rec = C.buy(k["buyer3"], plain, x, buyer_cold, want="tao", chain="bsc")
    o = wait_status(rec["order"], done, 120)
    show_history(o)
    a = o["award"]
    got = S3H.tao_free(ss58_of("buyer")) - before
    worth = T.usdc_to_rao(30 * USDC)
    chk(rec["status"] == "delivered" and o["status"] == "settled" and a["lock_kind"] == "tao",
        f"order settled with a TAO lock ({o['status']})")
    chk(got == a["out"] and worth * 95 // 100 <= got <= worth,
        f"the buyer got {got / RAO:.9f} TAO, priced as 30 USD (18-decimal USDC read right)")
    chk(coin_of("USDC", k["treasury"].address, "bsc") - fee0 == fee_of(x), "the fee was taken in BSC USDC")
    record("H2_bsc_tao", rec, o, chain="bsc", usdc=x / 10**18, tao=got / RAO,
           quotes={q["filler"]: q["out"] / RAO for q in o["quotes"]})

    section("H3 BSC: a seller sells 0.05 TAO for BNB")
    seller, tao = k["seller_evm"], RAO // 20
    bsc = OUTSIDE["bsc"]
    bnb0, fee0 = bsc.balance_wei(seller.address), coin_of("BNB", k["treasury"].address, "bsc")
    rec = C.sell(seller, 0, tao, None, seller, token="BNB", chain="bsc")
    o = wait_status(rec["order"], done, 120)
    show_history(o)
    a = o["award"]
    x, worth = a["amount"], H.from_usd6("BNB", T.rao_to_usdc(tao), "bsc")
    chk(rec["status"] == "claimed" and o["status"] == "settled" and a["lock_kind"] == "tao",
        f"the seller handed over its secret; the filler took the TAO and paid the BNB ({o['status']})")
    gas_wei = sum(int(bsc.rpc_result("eth_getTransactionReceipt", [t["tx"]])["effectiveGasPrice"], 16) * t["gas"]
                  for t in rec["txs"] if t["chain"] == "bsc")  # a claim of its own, only if no one else had sent it
    chk(bsc.balance_wei(seller.address) - bnb0 == x - fee_of(x) - gas_wei and x >= worth * 97 // 100
        and coin_of("BNB", k["treasury"].address, "bsc") - fee0 == fee_of(x),
        f"seller got {(x - fee_of(x)) / 1e18:.6f} BNB for TAO worth {worth / 1e18:.6f} BNB; the fee was taken in BNB")
    record("H3_bsc_sell_tao", rec, o, chain="bsc", tao=tao / RAO, bnb=x / 10**18,
           quotes={q["filler"]: q["amount_out"] / 10**18 for q in o["quotes"]})


def totals(k: dict, fees: int) -> None:
    section("Z  totals")
    chk(usdc_of(k["treasury"].address) == fees, f"the fees held for the treasury are exactly the USDC trades' fees "
        f"({fees / USDC} USDC)")
    hp_ck = mapped_account(dep["hashpayin"])
    pool = H.pool_hotkey(dep)

    def escrow_empty(chain: str, c: dict) -> bool:
        return all(coin_of(t, c["escrow"], chain) == 0 for t in c["tokens"])

    def hashpayin_empty() -> bool:
        return BT.balance_wei(dep["hashpayin"]) == 0 and all(stake_of(hk, hp_ck, n) == 0 for hk, n in (
            (k["seller_hk"], NETUID), (k["plain_hk"], k["plain"]), (pool, NETUID), (pool, k["plain"])))

    # The last trade's locks are completed by whoever does it first (its parties or a keeper), a
    # moment after the gateway sees it settled: wait for that, then check.
    end = time.time() + 60
    while time.time() < end and not (hashpayin_empty() and all(escrow_empty(n, c) for n, c in dep["chains"].items())):
        time.sleep(1)
    for chain, c in dep["chains"].items():
        chk(escrow_empty(chain, c), f"nothing left in {chain}'s HashEscrow but the fees, in any coin "
            f"({', '.join(c['tokens'])})")
    chk(hashpayin_empty(), "nothing left in HashPayIn: no TAO, no alpha (on any hotkey, its own included)")
    src = (ROOT / "services" / "hl_gateway.py").read_text()
    chk(not any(s in src for s in ("evm_key", "private_key", "Account", ".tx(", ".send(")),
        "the gateway's code loads no key and sends no transaction")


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
        buyer_cold = pub(ss58_of("buyer"))
        buyer_hk = pub(ensure_hotkey("buyer", "e2e"))
        fees = scenario_gamma(k, "A_pay_in_gamma", "A  pay-in for Gamma: two fillers quote, the better one delivers",
                              100 * USDC, buyer_cold, buyer_hk, "tao_to_gamma")
        fees += scenario_alpha(k, buyer_cold)
        fees += scenario_tao(k, buyer_cold)
        fees += scenario_cash_out(k)
        fees += scenario_sell_tao(k)
        T.wait_for("filler-a to record the alpha", lambda: "took the alpha for" in (RUN / "filler-a.log").read_text())
        fees += scenario_gamma(k, "E_pay_in_from_inventory",
                               "E  pay-in for Gamma: filler-a burns the alpha it bought in D into the buyer's Gamma",
                               50 * USDC, buyer_cold, buyer_hk, "alpha_to_gamma")
        fees += scenario_match(k, buyer_cold, buyer_hk)
        scenario_never_locks(k, buyer_cold, buyer_hk)
        scenario_other_chains(k, buyer_cold, buyer_hk)
        totals(k, fees)
        ok = all(c["ok"] for c in results["checks"])
        section("STEP 5h PASS" if ok else "STEP 5h FAIL")
    except CheckFailed as e:
        section(f"STEP 5h FAIL: {e}")
    finally:
        stop_feed.set()
        for n in list(T.procs):
            T.stop(n)
        results["deployment"] = dep
        (RUN / "step5h.json").write_text(json.dumps(results, indent=1, default=hx))
        for f in ("hl-gateway-orders.json",):
            src = ROOT / "runs" / f
            if src.exists():
                (RUN / f).write_text(src.read_text())
        say(f"  results: {RUN.relative_to(ROOT)}/step5h.json")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
