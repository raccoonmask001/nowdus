"""Step 3: fillers and a second chain.

anvil stands in for Base (mock USDC and Escrow). Services, each its own process: the
PLACEHOLDER validator (attests deliveries for the escrow), the gateway (orders, quotes,
matching) and two filler bots with different spreads. The buyer and the sellers are played
by this script.

  A pay-in     a buyer pays USDC on Base; the best filler delivers Gamma on Bittensor and claims.
  B cash-out   a seller sells alpha for USDC through a filler.
  C match      a resting seller's alpha is burned into a buyer's Gamma and the buyer's USDC goes
               to the seller; the subnet's pool is not used.
  D failure    a filler that wins and never delivers cannot take the buyer's USDC; the escrow
               refunds after the deadline.
  E fee policy the fees sit in the treasury as USDC; the policy is one config value.

Run after step0.sh (and step 2, or this sets the seller up). Usage: step3.py [netuid]
"""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services"))

from bittensor.evm.addresses import h160_to_ss58, pubkey_to_ss58  # noqa: E402
from eth_account import Account  # noqa: E402
from eth_account.messages import encode_defunct  # noqa: E402

from common import (CONFIG, DEPLOY_FILE, USDC, addr32, b32, gateway_url, http, hx, terms_hash,  # noqa: E402
                    validator_url)
from nowdus import (ALPHA, BASE, BASE_RPC, BT, RAO, ROOT, STAKING, TAO_USD_PRICE, WEI_PER_RAO,  # noqa: E402
                    CheckFailed, btcli, calldata, check, ensure_hotkey, ensure_seller, eth_call, evm_key, feed_price,
                    gamma_deposit, gamma_str, logs_of, mapped_account, no_emission_in, pool_deltas, pub, say, section, selector,
                    sim_mint_gamma, sim_sell_alpha, ss58_of, stake_of, wait_for_emission)

NETUID = int(sys.argv[1]) if len(sys.argv) > 1 else 2
STAMP = time.strftime("%Y%m%d-%H%M%S")
RUN = ROOT / "runs" / f"step3-{STAMP}"
PY = str(ROOT / ".venv" / "bin" / "python")
ANVIL = str(ROOT / ".tools" / "foundry" / "anvil")
FEE_BPS = CONFIG["escrow"]["fee_bps"]
DEADLINE_S = CONFIG["escrow"]["deadline_s"]
LOCK_OUT = ("address", "uint64", "bool", "address", "uint128", "bytes32")
PAID_IN_STAKE = "PaidInWithStake(address,bytes32,bytes32,bytes32,uint64,uint64)"
ESCROW_ERRORS = {"0x" + selector(f"{e}()").hex(): e for e in (
    "BadSignature", "DeadlinePassed", "DeadlineNotPassed", "AlreadySettled", "NotLocked", "BadLock", "IdTaken")}

results: dict = {"netuid": NETUID, "checks": [], "flows": {}, "txs": {}}
procs: dict[str, subprocess.Popen] = {}
dep: dict = {}


# ---------- small helpers ----------

def chk(ok: bool, what: str) -> None:
    results["checks"].append({"ok": bool(ok), "check": what})
    check(ok, what)


def note_tx(flow: str, name: str, chain: str, rc: dict, **extra) -> None:
    results["txs"].setdefault(flow, []).append(
        {"name": name, "chain": chain, "tx": rc["transactionHash"], "block": rc["block"], "gas": rc["gas"],
         "ok": rc["status_ok"], **extra})
    say(f"  {chain:9} {name}: {rc['transactionHash']} block {rc['block']} gas {rc['gas']:,} "
        f"{'success' if rc['status_ok'] else 'REVERTED'}")


def start(name: str, *args: str) -> None:
    log = (RUN / f"{name}.log").open("w")
    procs[name] = subprocess.Popen(list(args), stdout=log, stderr=subprocess.STDOUT, cwd=ROOT,
                                   env={**os.environ, "PYTHONUNBUFFERED": "1"})


def stop(name: str) -> None:
    p = procs.pop(name, None)
    if p and p.poll() is None:
        p.terminate()
        try:
            p.wait(10)
        except subprocess.TimeoutExpired:
            p.kill()


def wait_for(what: str, fn, timeout: float = 30):
    end = time.time() + timeout
    while time.time() < end:
        try:
            r = fn()
            if r:
                return r
        except Exception:
            pass
        time.sleep(0.3)
    raise CheckFailed(f"timed out waiting for {what}")


def usdc_of(addr: str) -> int:
    return BASE.call(dep["usdc"], "balanceOf(address)", (addr,), ("uint256",))


def base_now() -> int:
    return int(BASE.rpc_result("eth_getBlockByNumber", ["latest", False])["timestamp"], 16)


def usdc_to_rao(usdc: int) -> int:
    return usdc * RAO * RAO // (USDC * TAO_USD_PRICE)


def rao_to_usdc(rao: int) -> int:
    return rao * TAO_USD_PRICE * USDC // (RAO * RAO)


def post_order(body: dict) -> dict:
    st, o = http("POST", gateway_url("/orders"), body)
    check(st == 200, f"gateway accepted the {body['kind']} order")
    return o


def get_order(oid: str) -> dict:
    return http("GET", gateway_url(f"/orders/{oid}"))[1]


def wait_order(oid: str, statuses: set[str], timeout: float = 180) -> dict:
    end = time.time() + timeout
    while time.time() < end:
        o = get_order(oid)
        if o["status"] in statuses:
            return o
        time.sleep(0.3)
    raise CheckFailed(f"order {oid} stuck in {o['status']}: {json.dumps(o['history'])[-600:]}")


def history(o: dict, status: str) -> dict:
    return next(h for h in o["history"] if h["status"] == status)


def escrow_call_error(sender: str, sig: str, args: tuple) -> str | None:
    """The Escrow error a call would revert with (eth_call), or None if it would succeed."""
    r = BASE.rpc("eth_call", [{"from": sender, "to": dep["escrow"], "data": "0x" + calldata(sig, args).hex()},
                              "latest"])
    if "error" not in r:
        return None
    data = r["error"].get("data") or ""
    if isinstance(data, dict):
        data = data.get("data", "")
    return ESCROW_ERRORS.get(data[:10], data[:10] or r["error"].get("message"))


def lock_usdc(o: dict, payer, flow: str) -> dict:
    """The buyer locks the USDC in the escrow for the award."""
    a = o["award"]
    note_tx(flow, "approve USDC (buyer)", "base",
            BASE.tx(payer, dep["usdc"], "approve(address,uint256)", (dep["escrow"], a["usdc"])))
    rc = BASE.tx(payer, dep["escrow"], "lock(bytes32,address,uint128,uint64,bytes32)",
                 (b32(o["escrow_id"]), a["payee"], a["usdc"], base_now() + DEADLINE_S, terms_hash(a["terms"])))
    st, r = http("POST", gateway_url(f"/orders/{o['id']}/locked"), {"tx": rc["transactionHash"]})
    note_tx(flow, "lock (buyer)", "base", rc)
    check(rc["status_ok"] and st == 200, "USDC locked in the escrow; the gateway checked the lock on Base")
    return rc


def verify_lock_for(o: dict, payee: str) -> None:
    """A payee checks the lock on Base itself before delivering anything."""
    a = o["award"]
    payer, deadline, settled, lk_payee, amount, th = BASE.call(dep["escrow"], "locks(bytes32)",
                                                               (b32(o["escrow_id"]),), LOCK_OUT)
    check(lk_payee.lower() == payee.lower() and amount == a["usdc"] and th == terms_hash(a["terms"])
          and not settled and deadline >= base_now() + DEADLINE_S // 2,
          "payee checked the lock on Base itself: its address, the amount, the terms, a long enough deadline")


def attest(o: dict, evidence: dict) -> tuple[int, dict]:
    return http("POST", validator_url("/attest"),
                {"escrow_id": o["escrow_id"], "terms": o["award"]["terms"], "evidence": evidence})


def claim(o: dict, acct, signature: str, flow: str) -> dict:
    rc = BASE.tx(acct, dep["escrow"], "claim(bytes32,bytes)", (b32(o["escrow_id"]), b32(signature)))
    note_tx(flow, "claim", "base", rc)
    http("POST", gateway_url(f"/orders/{o['id']}/settled"), {"tx": rc["transactionHash"]})
    return rc


def rao_for_gamma(gamma: int, start_rao: int) -> int:
    rao = start_rao
    for _ in range(6):
        sim = sim_mint_gamma(NETUID, rao)
        if sim and sim[2] >= gamma:
            return rao
        rao = rao * gamma // sim[2] * 1_005 // 1_000 + 1 if sim else rao * 11 // 10
    return rao


def fund_bt(acct, tao: float) -> None:
    btcli("tx", "transfer", "--dest", h160_to_ss58(acct.address), "--amount-tao", str(tao), "-w", "alice", "-y")


def flow_timing(flow: str, o: dict, b0: int, delivery_block: int | None) -> None:
    t_settled = o["history"][-1]["t"]
    t_delivered = next((h["t"] for h in o["history"] if h["status"] == "delivered"), None)
    results["flows"][flow].update(
        bittensor_blocks_order_to_delivery=(delivery_block - b0) if delivery_block else None,
        seconds_order_to_delivery=round(t_delivered - o["created"], 1) if t_delivered else None,
        seconds_order_to_settled=round(t_settled - o["created"], 1),
        gas_base=sum(t["gas"] for t in results["txs"].get(flow, []) if t["chain"] == "base"),
        gas_bittensor=sum(t["gas"] for t in results["txs"].get(flow, []) if t["chain"] == "bittensor"))


# ---------- setup ----------

def setup() -> dict:
    section("Base stand-in: anvil, mock USDC, Escrow")
    if _port_open():
        raise SystemExit(f"something already listens on {BASE_RPC}; stop it first")
    start("anvil", ANVIL, "--port", BASE_RPC.rsplit(":", 1)[1], "--chain-id", str(CONFIG["base_chain_id"]),
          "--dump-state", str(RUN / "anvil-state.json"))
    wait_for("anvil", lambda: int(BASE.rpc_result("eth_chainId", []), 16) == CONFIG["base_chain_id"])
    k = {n: evm_key(n) for n in ("base_deployer", "buyer3", "filler-a", "filler-b", "filler-c", "validator",
                                 "treasury", "seller_payout", "payer")}
    seller, seller_hk, seller_evm = ensure_seller(NETUID)
    k["seller_evm"] = seller_evm
    for acct in k.values():
        BASE.rpc_result("anvil_setBalance", [acct.address, hex(100 * 10**18)])
    rc = BASE.deploy(k["base_deployer"], "MockUSDC", [], [])
    usdc = rc["contractAddress"]
    note_tx("setup", "deploy MockUSDC", "base", rc)
    rc = BASE.deploy(k["base_deployer"], "Escrow", ["address", "address", "address", "uint16"],
                     [usdc, k["validator"].address, k["treasury"].address, FEE_BPS])
    escrow = rc["contractAddress"]
    note_tx("setup", "deploy Escrow", "base", rc)
    for n, amount in (("buyer3", 10_000), ("filler-a", 5_000), ("filler-b", 5_000), ("filler-c", 5_000)):
        BASE.tx(k["base_deployer"], usdc, "mint(address,uint256)", (k[n].address, amount * USDC))
    say(f"  USDC {usdc}, Escrow {escrow} (fee {FEE_BPS} bps, PLACEHOLDER attester {k['validator'].address})")

    section("Bittensor chain: PayIn, filler and seller funds (setup)")
    feed_price()
    for n, tao in (("payer", 20), ("filler-a", 30), ("filler-b", 30), ("seller_evm", 5)):
        fund_bt(k[n], tao)
    pool = secrets.token_bytes(32)
    rc = BT.deploy(k["payer"], "PayIn", ["uint16", "bytes32"], [NETUID, pool])
    note_tx("setup", "deploy PayIn", "bittensor", rc)
    payin = rc["contractAddress"]
    # The native seller (scenario B) sells from its own coldkey's stake.
    if stake_of(seller_hk, pub(seller), NETUID) < RAO:
        btcli("tx", "transfer", "--dest", seller, "--amount-tao", "50", "-w", "alice", "-y")
        btcli("stake", "add", "--netuid", str(NETUID), "--hotkey", pubkey_to_ss58(seller_hk), "--amount-tao", "20",
              "-w", "seller", "-y", "--no-slippage-protection", "--no-mev-shield")
    say(f"  PayIn {payin}; seller coldkey {seller}, hotkey {pubkey_to_ss58(seller_hk)}")

    dep.update(usdc=usdc, escrow=escrow, payin=payin, treasury=k["treasury"].address, netuid=NETUID,
               attester=k["validator"].address, base_chain_id=CONFIG["base_chain_id"], pool_hotkey=hx(pool))
    DEPLOY_FILE.write_text(json.dumps(dep, indent=1))
    for f in ("validator-used.json", "gateway-orders.json", "validator-attestations.jsonl"):
        (ROOT / "runs" / f).unlink(missing_ok=True)

    section("services: PLACEHOLDER validator, gateway, two fillers")
    start("validator", PY, "services/validator.py")
    start("gateway", PY, "services/gateway.py")
    wait_for("validator", lambda: http("GET", validator_url("/health"))[0] == 200)
    wait_for("gateway", lambda: http("GET", gateway_url("/orders"))[0] == 200)
    for f in CONFIG["fillers"]:
        start(f["name"], PY, "services/filler.py", "--name", f["name"], "--spread-bps", str(f["spread_bps"]))
        say(f"  {f['name']}: spread {f['spread_bps']} bps, EVM {k[f['name']].address}")
    time.sleep(2)
    for n, p in procs.items():
        check(p.poll() is None, f"{n} running")
    k.update(seller_coldkey=seller, seller_hk=seller_hk)
    return k


def _port_open() -> bool:
    try:
        BASE.rpc("eth_chainId", [])
        return True
    except Exception:
        return False


# ---------- scenarios ----------

def scenario_pay_in(k: dict, buyer_cold: bytes, buyer_hk: bytes) -> dict:
    section("A  pay-in: a buyer pays 100 USDC for Gamma; the best filler delivers")
    flow = "A_pay_in"
    results["flows"][flow] = {}
    x = 100 * USDC
    ref = sim_mint_gamma(NETUID, usdc_to_rao(x))[2]
    s = {n: usdc_of(k[n].address) for n in ("buyer3", "filler-a", "filler-b", "treasury")}
    s["escrow"], s["deposit"] = usdc_of(dep["escrow"]), gamma_deposit(NETUID, buyer_hk)["balance"]
    b0 = BT.block_number()
    o = post_order({"kind": "pay_in", "usdc": x, "netuid": NETUID, "coldkey": hx(buyer_cold), "hotkey": hx(buyer_hk),
                    "buyer": k["buyer3"].address})
    o = wait_order(o["id"], {"awarded", "unfilled"}, 30)
    q = {x_["filler"]: x_["gamma_out"] for x_ in o["quotes"]}
    say("  quotes: " + ", ".join(f"{n} {gamma_str(g)} Gamma" for n, g in sorted(q.items())))
    chk(set(q) == {"filler-a", "filler-b"} and q["filler-a"] > q["filler-b"],
        "both fillers quoted; filler-a (1% spread) offers more Gamma than filler-b (3%)")
    chk(o["status"] == "awarded" and o["award"]["by"] == "filler-a", "the best quote wins: filler-a")
    t = o["award"]["terms"]
    chk(t["kind"] == "gamma" and t["a"] == hx(buyer_cold) and t["b"] == hx(buyer_hk)
        and t["c"] == addr32(k["filler-a"].address), "buyer checked the terms: its deposit, delivered by filler-a")
    lock_usdc(o, k["buyer3"], flow)
    o = wait_order(o["id"], {"settled", "refunded"})
    chk(o["status"] == "settled", "filler-a delivered, got the attestation and claimed")
    ev = history(o, "delivered")["evidence"]
    rc_d = BT.receipt(ev["evm_tx"])
    note_tx(flow, "payIn (filler-a, its own TAO)", "bittensor", rc_d,
            tao=int(BT.rpc_result("eth_getTransactionByHash", [ev["evm_tx"]])["value"], 16) / WEI_PER_RAO / RAO,
            fee_tao=rc_d["fee_wei"] / WEI_PER_RAO / RAO)
    rc_c = BASE.receipt(history(o, "settled")["tx"])
    note_tx(flow, "claim (filler-a)", "base", rc_c)
    d = gamma_deposit(NETUID, buyer_hk)
    got = d["balance"] - s["deposit"]
    fee = x * FEE_BPS // 10_000
    say(f"  buyer got {gamma_str(got)} Gamma for 100 USDC (the pool would give {gamma_str(ref)} for 100 USD of "
        f"TAO with no fee or spread)")
    chk(d["exists"] and d["coldkey"] == buyer_cold and got >= t["amount"],
        "buyer's deposit (its own coldkey) got at least the quoted Gamma")
    chk(usdc_of(k["buyer3"].address) - s["buyer3"] == -x, "buyer paid 100 USDC")
    chk(usdc_of(k["filler-a"].address) - s["filler-a"] == x - fee, "filler-a received 99.50 USDC")
    chk(usdc_of(k["treasury"].address) - s["treasury"] == fee, "treasury received the 0.50 USDC fee")
    chk(usdc_of(k["filler-b"].address) == s["filler-b"], "the losing filler's USDC unchanged")
    chk(usdc_of(dep["escrow"]) == s["escrow"], "nothing left in the escrow for this order")
    results["flows"][flow].update(order=o["id"], usdc=x / USDC, gamma=got / RAO, quotes={n: g / RAO for n, g in q.items()},
                                  pool_reference_gamma=ref / RAO, fee_usdc=fee / USDC)
    flow_timing(flow, o, b0, rc_d["block"])
    return {"order": o, "evidence": ev, "fee": fee}


def alpha_for_usd(usd: int) -> int:
    """Alpha worth about `usd` dollars at the pool's spot price (the price moves a lot on a localnet)."""
    spot = eth_call(ALPHA, "getAlphaPrice(uint16)", (NETUID,), ("uint256",)) // RAO  # rao of TAO per alpha
    return usdc_to_rao(usd * USDC) * RAO // spot


def scenario_cash_out(k: dict) -> dict:
    alpha = alpha_for_usd(75)
    section(f"B  cash-out: a seller sells {alpha / RAO:.6f} alpha (about 75 USD) for USDC through a filler")
    flow = "B_cash_out"
    results["flows"][flow] = {}
    seller, hk = k["seller_coldkey"], k["seller_hk"]
    payout = k["seller_payout"]
    ref = rao_to_usdc(sim_sell_alpha(NETUID, alpha))
    s = {n: usdc_of(k[n].address) for n in ("seller_payout", "filler-a", "treasury")}
    s["escrow"] = usdc_of(dep["escrow"])
    filler_mirror = mapped_account(k["filler-a"].address)
    b0 = BT.block_number()
    o = post_order({"kind": "cash_out", "alpha": alpha, "netuid": NETUID, "stake_hotkey": hx(hk),
                    "payout": payout.address, "min_usdc": 0, "deliver_from": "native",
                    "seller_coldkey": hx(pub(seller))})
    o = wait_order(o["id"], {"locked", "resting", "expired"}, 60)
    q = {x_["filler"]: x_["usdc_out"] for x_ in o["quotes"]}
    say("  quotes: " + ", ".join(f"{n} {u / USDC:,.2f} USDC" for n, u in sorted(q.items()))
        + f" (the pool would pay {ref / USDC:,.2f} USD of TAO)")
    chk(o["status"] == "locked" and o["award"]["by"] == "filler-a" and q["filler-a"] > q["filler-b"],
        "the best bid wins (filler-a) and the filler locked its own USDC for the seller")
    rc_l = BASE.receipt(history(o, "locked")["tx"])
    note_tx(flow, "lock (filler-a, its own USDC)", "base", rc_l)
    verify_lock_for(o, payout.address)
    t = o["award"]["terms"]
    chk(t["kind"] == "alpha" and t["a"] == hx(filler_mirror) and t["amount"] == alpha,
        "terms: the alpha goes to filler-a's coldkey")
    ref_ck = pub(h160_to_ss58(k["seller_evm"].address))  # another staker on the hotkey, untouched here
    wait_for_emission(hk, ref_ck, NETUID)
    out = btcli("tx", "transfer-stake", "--dest", pubkey_to_ss58(b32(t["a"])), "--hotkey", pubkey_to_ss58(hk),
                "--netuid", str(NETUID), "--amount-alpha", f"{alpha / RAO:.9f}", "-w", "seller", "-y",
                "--no-mev-shield", json_out=True)
    chk(bool(out.get("success")), "seller sent the alpha (native transfer_stake, same subnet: no pool trade)")
    blk, idx = (int(x_) for x_ in out["extrinsic_id"].split("-"))
    evidence = {"block_hash": out["block_hash"], "extrinsic_idx": idx}
    results["txs"].setdefault(flow, []).append({"name": "transfer_stake (seller)", "chain": "bittensor",
                                                "tx": out["extrinsic_id"], "block": blk, "gas": 0, "ok": True,
                                                "fee_tao": out.get("fee_tao")})
    say(f"  bittensor transfer_stake (seller): extrinsic {out['extrinsic_id']} fee {out.get('fee_tao')} TAO")
    http("POST", gateway_url(f"/orders/{o['id']}/delivered"), {"evidence": evidence})
    st, att = attest(o, evidence)
    chk(st == 200, "PLACEHOLDER validator checked the transfer_stake and signed")
    claim(o, payout, att["signature"], flow)
    o = wait_order(o["id"], {"settled"}, 30)
    fee = q["filler-a"] * FEE_BPS // 10_000
    after = {"seller": stake_of(hk, pub(seller), NETUID, blk), "filler": stake_of(hk, filler_mirror, NETUID, blk)}
    before = {"seller": stake_of(hk, pub(seller), NETUID, blk - 1), "filler": stake_of(hk, filler_mirror, NETUID, blk - 1)}
    chk(no_emission_in(blk, hk, ref_ck, NETUID), f"block {blk} had no emission on the hotkey (stake check is clean)")
    chk(abs(before["seller"] - after["seller"] - alpha) <= 1 and abs(after["filler"] - before["filler"] - alpha) <= 1,
        "the alpha moved from the seller's coldkey to filler-a's (blocks around the transfer, ±1 rao)")
    chk(usdc_of(payout.address) - s["seller_payout"] == q["filler-a"] - fee,
        "seller's payout address got the bid minus the 0.5% fee")
    chk(usdc_of(k["treasury"].address) - s["treasury"] == fee, "treasury got the fee")
    chk(s["filler-a"] - usdc_of(k["filler-a"].address) == q["filler-a"], "filler-a paid its bid")
    chk(usdc_of(dep["escrow"]) == s["escrow"], "nothing left in the escrow for this order")
    results["flows"][flow].update(order=o["id"], alpha=alpha / RAO, usdc_bid=q["filler-a"] / USDC,
                                  quotes={n: u / USDC for n, u in q.items()}, pool_reference_usdc=ref / USDC,
                                  fee_usdc=fee / USDC, seller_got_usdc=(q["filler-a"] - fee) / USDC)
    flow_timing(flow, o, b0, blk)
    return {"order": o, "signature": att["signature"], "fee": fee}


def scenario_match(k: dict, buyer_cold: bytes, buyer_hk: bytes) -> dict:
    section("C  match: a resting seller's alpha becomes a buyer's Gamma; the pool is not used")
    flow = "C_match"
    results["flows"][flow] = {}
    seller_evm, hk = k["seller_evm"], k["seller_hk"]
    spot = eth_call(ALPHA, "getAlphaPrice(uint16)", (NETUID,), ("uint256",)) // RAO  # rao of TAO per alpha
    limit = rao_to_usdc(spot) * 998 // 1_000  # the seller's limit: USDC units per alpha, 0.2% under spot
    x = 200 * USDC
    need = -(-(x * (10_000 - FEE_BPS) // 10_000) * RAO // limit)
    total = need * 3 // 2
    min_usdc = total * limit // RAO
    say(f"  spot {spot / RAO:.6f} TAO/alpha = {rao_to_usdc(spot) / USDC:,.2f} USD; seller offers "
        f"{total / RAO:.6f} alpha at no less than {limit / USDC:,.2f} USD/alpha")
    co = post_order({"kind": "cash_out", "alpha": total, "netuid": NETUID, "stake_hotkey": hx(hk),
                     "payout": seller_evm.address, "min_usdc": min_usdc, "deliver_from": "evm",
                     "seller_evm": seller_evm.address})
    co = wait_order(co["id"], {"resting", "awarded"}, 30)
    best_bid = history(co, "resting").get("best_filler_usdc") if co["status"] == "resting" else None
    chk(co["status"] == "resting" and (best_bid or 0) < min_usdc,
        f"fillers bid below the seller's limit ({(best_bid or 0) / USDC:,.2f} < {min_usdc / USDC:,.2f} USDC): "
        "the sell order rests")

    s = {n: usdc_of(k[n].address) for n in ("buyer3", "seller_evm", "treasury")}
    s["escrow"], s["deposit"] = usdc_of(dep["escrow"]), gamma_deposit(NETUID, buyer_hk)["balance"]
    b0 = BT.block_number()
    o = post_order({"kind": "pay_in", "usdc": x, "netuid": NETUID, "coldkey": hx(buyer_cold), "hotkey": hx(buyer_hk),
                    "buyer": k["buyer3"].address})
    o = wait_order(o["id"], {"awarded", "unfilled"}, 30)
    a = o["award"]
    say(f"  best filler quote {gamma_str(a['best_filler_gamma'])} Gamma; match {gamma_str(a['match_gamma'])} Gamma")
    chk(o["status"] == "awarded" and a["by"] == f"match:{co['id']}", "the gateway chose the match")
    chk(a["gamma_out"] > a["best_filler_gamma"], "the match gives the buyer more Gamma than the best filler quote")
    t = a["terms"]
    chk(t["kind"] == "gamma_burn" and t["c"] == addr32(seller_evm.address) and a["payee"] == seller_evm.address,
        "terms: Gamma from burned alpha, delivered by the seller, USDC to the seller")
    lock_usdc(o, k["buyer3"], flow)

    # The seller sees its match, checks the lock on Base, and delivers in one transaction.
    co = get_order(co["id"])
    mt = next(m for m in co["matches"] if m["pay_in"] == o["id"])
    o = get_order(o["id"])
    verify_lock_for(o, seller_evm.address)
    seller_mirror = pub(h160_to_ss58(seller_evm.address))
    rc = BT.tx(seller_evm, STAKING, "approve(address,uint256,uint256)", (dep["payin"], NETUID, mt["alpha"]))
    note_tx(flow, "approve alpha for PayIn (seller)", "bittensor", rc)
    wait_for_emission(hk, pub(k["seller_coldkey"]), NETUID)
    rc_d = BT.tx(seller_evm, dep["payin"], "payInWithStake(bytes32,bytes32,bytes32,uint64,uint64)",
                 (b32(t["a"]), b32(t["b"]), hk, mt["alpha"], t["amount"]))
    note_tx(flow, "payInWithStake (seller: burn alpha -> buyer's Gamma)", "bittensor", rc_d)
    chk(rc_d["status_ok"], "seller burned its alpha into the buyer's deposit in one transaction")
    evidence = {"evm_tx": rc_d["transactionHash"]}
    http("POST", gateway_url(f"/orders/{o['id']}/delivered"), {"evidence": evidence})
    st, att = attest(o, evidence)
    chk(st == 200 and att["delivery"]["burned_alpha"], "PLACEHOLDER validator checked the burn and signed")
    claim(o, seller_evm, att["signature"], flow)
    o = wait_order(o["id"], {"settled"}, 30)

    fee = x * FEE_BPS // 10_000
    got = gamma_deposit(NETUID, buyer_hk)["balance"] - s["deposit"]
    b = rc_d["block"]
    lost = stake_of(hk, seller_mirror, NETUID, b - 1) - stake_of(hk, seller_mirror, NETUID, b)
    _, burned, minted = logs_of(rc_d, PAID_IN_STAKE, ["bytes32", "uint64", "uint64"])[0]
    say(f"  asked {mt['alpha']:,} rao of alpha, PayIn received and burned {burned:,} -> {gamma_str(minted)} Gamma; "
        f"seller's stake fell by {lost:,} (blocks {b - 1} -> {b}); seller paid {(x - fee) / USDC:,.2f} USDC")
    chk(got == minted >= t["amount"], "buyer's deposit got the minted Gamma, at least the matched amount")
    chk(usdc_of(k["seller_evm"].address) - s["seller_evm"] == x - fee, "seller got 199.00 USDC (200 minus the fee)")
    chk(usdc_of(k["treasury"].address) - s["treasury"] == fee, "treasury got the 1.00 USDC fee")
    chk(usdc_of(k["buyer3"].address) - s["buyer3"] == -x, "buyer paid 200 USDC")
    chk(usdc_of(dep["escrow"]) == s["escrow"], "nothing left in the escrow for this order")
    chk(no_emission_in(b, hk, pub(k["seller_coldkey"]), NETUID),
        f"block {b} had no emission on the hotkey (stake check is clean)")
    chk(0 <= mt["alpha"] - burned <= 1 and 0 <= lost - burned <= 1,
        "seller's stake fell by the alpha burned, which is the alpha asked for up to 1 rao of stake rounding")
    payin_self = mapped_account(dep["payin"])
    chk(stake_of(hk, payin_self, NETUID) == 0
        and eth_call(dep["payin"], "poolBalance(uint16)", (NETUID,), ("uint64",)) == 0,
        "PayIn holds no alpha and no Gamma afterwards")
    delta = pool_deltas(NETUID, b)
    for blk in (b - 1, b, b + 1):
        say(f"  block {blk}{' (burn)' if blk == b else '       '}: TAO in pool {delta[blk]['tao_in']:+,} rao, "
            f"alpha in pool {delta[blk]['alpha_in']:+,}, volume {delta[blk]['volume']:+,}")
    chk(delta[b]["volume"] == delta[b - 1]["volume"] and delta[b]["tao_in"] == delta[b - 1]["tao_in"],
        "no trade in the subnet's pool (the burn block changed it like a normal block: emission only)")
    co = get_order(co["id"])
    chk(next(m for m in co["matches"] if m["pay_in"] == o["id"])["status"] == "settled"
        and co["remaining_alpha"] == total - mt["alpha"], "the sell order recorded the fill; the rest still rests")
    st, r = http("POST", gateway_url(f"/orders/{co['id']}/cancel"))
    chk(st == 200 and r["status"] == "cancelled", "seller withdraws the rest of its sell order")
    seller_price = (x - fee) * RAO // burned
    filler_bid = best_bid * RAO // total if best_bid else None
    results["flows"][flow].update(
        order=o["id"], sell_order=co["id"], usdc=x / USDC, alpha_burned=burned / RAO, gamma=got / RAO,
        best_filler_gamma=a["best_filler_gamma"] / RAO, match_gamma_quote=a["match_gamma"] / RAO,
        buyer_improvement_vs_best_filler_pct=round((got / a["best_filler_gamma"] - 1) * 100, 3),
        seller_usd_per_alpha=seller_price / USDC,
        best_filler_bid_usd_per_alpha=filler_bid / USDC if filler_bid else None,
        seller_improvement_vs_best_filler_pct=round((seller_price / filler_bid - 1) * 100, 3) if filler_bid else None,
        pool_deltas={str(k_): v for k_, v in delta.items()}, fee_usdc=fee / USDC)
    say(f"  buyer +{results['flows'][flow]['buyer_improvement_vs_best_filler_pct']}% Gamma vs the best filler; "
        f"seller +{results['flows'][flow]['seller_improvement_vs_best_filler_pct']}% USD/alpha vs the best filler bid")
    flow_timing(flow, o, b0, b)
    return {"order": o, "fee": fee}


def scenario_failure(k: dict, buyer_cold: bytes, buyer_hk: bytes, a_evidence: dict, b_signature: str) -> None:
    section("D  failure: a filler wins and never delivers; it cannot take the buyer's USDC")
    flow = "D_failure"
    results["flows"][flow] = {}
    fc = k["filler-c"]
    start("filler-c", PY, "services/filler.py", "--name", "filler-c", "--spread-bps", "-100", "--never-deliver")
    time.sleep(2)
    x = 100 * USDC
    s = {"buyer": usdc_of(k["buyer3"].address), "fc": usdc_of(fc.address), "escrow": usdc_of(dep["escrow"])}
    o = post_order({"kind": "pay_in", "usdc": x, "netuid": NETUID, "coldkey": hx(buyer_cold), "hotkey": hx(buyer_hk),
                    "buyer": k["buyer3"].address})
    o = wait_order(o["id"], {"awarded", "unfilled"}, 30)
    chk(o["status"] == "awarded" and o["award"]["by"] == "filler-c", "filler-c bids the most and wins the auction")
    lock_usdc(o, k["buyer3"], flow)
    o = get_order(o["id"])
    t = o["award"]["terms"]

    st, r = attest(o, {})
    chk(st == 409, f"no delivery: the validator refuses to sign ({r.get('error')})")
    st, r = attest(o, a_evidence)
    chk(st == 409, f"pointing at filler-a's earlier delivery: refused ({r.get('error')})")
    # Someone else delivers to the buyer's deposit after the award; filler-c tries to claim it.
    rao = rao_for_gamma(t["amount"], usdc_to_rao(x))
    rc = BT.tx(k["payer"], dep["payin"], "payIn(bytes32,bytes32,uint64)", (b32(t["a"]), b32(t["b"]), t["amount"]),
               value_wei=rao * WEI_PER_RAO)
    note_tx(flow, "payIn by another account (test)", "bittensor", rc)
    st, r = attest(o, {"evm_tx": rc["transactionHash"]})
    chk(rc["status_ok"] and st == 409, f"a delivery by someone else after the award: refused ({r.get('error')})")
    digest = BASE.call(dep["escrow"], "digest(bytes32)", (b32(o["escrow_id"]),), ("bytes32",))
    forged = Account.sign_message(encode_defunct(primitive=digest), fc.key).signature
    err = escrow_call_error(fc.address, "claim(bytes32,bytes)", (b32(o["escrow_id"]), bytes(forged)))
    chk(err == "BadSignature", f"claim with filler-c's own signature: reverts {err}")
    err = escrow_call_error(fc.address, "claim(bytes32,bytes)", (b32(o["escrow_id"]), b32(b_signature)))
    chk(err == "BadSignature", f"claim with a real attestation for another lock: reverts {err}")
    err = escrow_call_error(k["buyer3"].address, "refund(bytes32)", (b32(o["escrow_id"]),))
    chk(err == "DeadlineNotPassed", f"refund before the deadline: reverts {err}")
    rc = BASE.tx(fc, dep["escrow"], "claim(bytes32,bytes)", (b32(o["escrow_id"]), bytes(forged)), gas=200_000)
    note_tx(flow, "claim with a forged signature (filler-c)", "base", rc)
    chk(not rc["status_ok"], "the forged claim sent on-chain reverts")

    say(f"  anvil: advance time past the deadline (+{DEADLINE_S + 1} s)")
    BASE.rpc_result("evm_increaseTime", [DEADLINE_S + 1])
    BASE.rpc_result("evm_mine", [])
    rc = BASE.tx(k["buyer3"], dep["escrow"], "refund(bytes32)", (b32(o["escrow_id"]),))
    note_tx(flow, "refund (buyer, after the deadline)", "base", rc)
    st, r = http("POST", gateway_url(f"/orders/{o['id']}/settled"), {"tx": rc["transactionHash"]})
    chk(rc["status_ok"] and r.get("status") == "refunded", "refund after the deadline succeeds; the gateway records it")
    chk(usdc_of(k["buyer3"].address) == s["buyer"], "buyer has all 100 USDC back")
    chk(usdc_of(fc.address) == s["fc"], "filler-c got nothing")
    chk(usdc_of(dep["escrow"]) == s["escrow"], "nothing left in the escrow for this order")
    err = escrow_call_error(fc.address, "claim(bytes32,bytes)", (b32(o["escrow_id"]), bytes(forged)))
    chk(err == "AlreadySettled", f"claim after the refund: reverts {err}")
    stop("filler-c")
    results["flows"][flow].update(order=o["id"], usdc=x / USDC, refunded=True)


def scenario_fees(expected_fees: int) -> None:
    section("E  fee policy: one config value; fees are collected in USDC to the treasury")
    run = lambda env: subprocess.run([PY, "scripts/treasury.py"], cwd=ROOT, capture_output=True, text=True,
                                     env={**os.environ, **env})
    p = run({})
    out = json.loads(p.stdout)
    say(f"  {out}")
    chk(p.returncode == 0 and out["policy"] == "hold", "default policy is hold: the treasury keeps the USDC")
    chk(round(out["usdc"] * USDC) == expected_fees, f"treasury holds the fees of A, B and C ({expected_fees / USDC} USDC)")
    for policy, rc_want in (("buy_alpha", 3), ("buy_and_burn", 3), ("burn_everything", 1)):
        cfg = RUN / f"config-{policy}.json"
        cfg.write_text(json.dumps({**CONFIG, "fee_policy": policy}))
        p = run({"NOWDUS_CONFIG": str(cfg)})
        msg = (p.stdout + p.stderr).strip().splitlines()[-1]
        say(f"  fee_policy={policy}: exit {p.returncode}: {msg}")
        chk(p.returncode == rc_want, f"fee_policy={policy}: "
            + ("accepted; reports it needs the nowdus subnet" if rc_want == 3 else "rejected"))
    results["flows"]["E_fees"] = {"treasury_usdc": expected_fees / USDC, "policy": "hold"}


def main() -> int:
    RUN.mkdir(parents=True, exist_ok=True)
    stop_feed = threading.Event()

    def feeder():  # mints need a TAO/USD feed at most 300 blocks (~75 s) old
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
        hk_name = f"s3{secrets.token_hex(3)}"
        buyer_hk = pub(ensure_hotkey("buyer", hk_name))
        say(f"\n  buyer: Base {k['buyer3'].address}; Gamma to {ss58_of('buyer')} at buyer/{hk_name}")
        a = scenario_pay_in(k, buyer_cold, buyer_hk)
        b = scenario_cash_out(k)
        c = scenario_match(k, buyer_cold, buyer_hk)
        scenario_failure(k, buyer_cold, buyer_hk, a["evidence"], b["signature"])
        scenario_fees(a["fee"] + b["fee"] + c["fee"])
        ok = all(c_["ok"] for c_ in results["checks"])
        section("STEP 3 PASS" if ok else "STEP 3 FAIL")
    except CheckFailed as e:
        section(f"STEP 3 FAIL: {e}")
    finally:
        stop_feed.set()
        for n in list(procs):
            stop(n)
        results["deployment"] = dep
        (RUN / "step3.json").write_text(json.dumps(results, indent=1, default=str))
        for f in ("gateway-orders.json", "validator-attestations.jsonl"):
            if (ROOT / "runs" / f).exists():
                (RUN / f).write_bytes((ROOT / "runs" / f).read_bytes())
        say(f"  results: {RUN.relative_to(ROOT)}/step3.json, service logs in {RUN.relative_to(ROOT)}/")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
