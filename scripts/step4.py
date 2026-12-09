"""Step 4: validator scoring and a wash-trading attack.

Runs the step 3 setup (anvil as Base, Escrow, PLACEHOLDER validator, gateway, fillers), makes
fills, and scores them with score.py after each phase:

  1 fillers at their usual spreads (filler-a 1%, filler-b 3%): a pay-in, a cash-out and a match.
  2 filler-b restarts quoting 2% better than the pool (it pays to win weight): a pay-in and a
    cash-out; the buyer then spends some of its Gamma at the service.
  3 attack: filler-w quotes 3% better than the pool and fills only orders from its own second
    wallet (filler-w2 on Base, the native wallet 'wash' on Bittensor): one pay-in, one cash-out.

Cost of each wash trade is everything the attacker's two wallets lose together: the escrow fee,
the TAO paid into PayIn (the Gamma lands in the attacker's own deposit, but Gamma cannot be sold
or withdrawn; spending it destroys it), transaction fees on Bittensor and gas on Base. Reward is
the score times the emission per point of score at which filler-b, an honest filler paying real
customers to win weight, just covers its own cost.

Run after step0.sh and step 2 (or step 3). Usage: step4.py [netuid]
"""

from __future__ import annotations

import contextlib
import io
import json
import secrets
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services"))

import step3 as S3  # noqa: E402
from bittensor.evm.addresses import h160_to_ss58, pubkey_to_ss58  # noqa: E402

from common import USDC, gateway_url, http, hx  # noqa: E402
from nowdus import (BASE, BT, RAO, ROOT, TAO_USD_PRICE, WEI_PER_RAO, CheckFailed, btcli, ensure_hotkey,  # noqa: E402
                    ensure_wallet, evm_key, feed_price, gamma_deposit, mapped_account, no_emission_in, pub, say,
                    section, ss58_of, stake_of, wait_for_emission)
from score import score, show  # noqa: E402

NETUID = S3.NETUID
STAMP = time.strftime("%Y%m%d-%H%M%S")
RUN = ROOT / "runs" / f"step4-{STAMP}"
FEE_BPS = S3.FEE_BPS
# Base gas has no price on anvil. Assumed for the cost only: 0.01 gwei gas, 3,000 USD per ETH.
BASE_GAS_USD = 0.01e-9 * 3_000
HONEST_SPREAD_BPS = -200  # filler-b in phase 2
ATTACK_SPREAD_BPS = -300  # filler-w

results = S3.results
results.update(step=4, phases={}, attack={}, honest={})


def chk(ok: bool, what: str) -> None:
    S3.chk(ok, what)


def usd(rao: int) -> float:
    return rao * TAO_USD_PRICE / RAO / RAO


def base_gas(flow: str, names: tuple[str, ...]) -> int:
    return sum(t["gas"] for t in results["txs"].get(flow, []) if t["chain"] == "base" and t["name"] in names)


def tao_wei(addr: str) -> int:
    return BT.balance_wei(addr)


# ---------- generic fills ----------

def pay_in(flow: str, buyer, cold: bytes, hk: bytes, usdc: int, winner: str) -> dict:
    """A buyer pays `usdc` for Gamma; `winner` must win, deliver and claim."""
    results["flows"][flow] = {}
    o = S3.post_order({"kind": "pay_in", "usdc": usdc, "netuid": NETUID, "coldkey": hx(cold), "hotkey": hx(hk),
                       "buyer": buyer.address})
    o = S3.wait_order(o["id"], {"awarded", "unfilled"}, 30)
    q = {x["filler"]: x["gamma_out"] for x in o["quotes"]}
    chk(o["status"] == "awarded" and o["award"]["by"] == winner,
        f"{flow}: {winner} wins the pay-in (quotes: {', '.join(f'{n} {g / RAO:.4f}' for n, g in sorted(q.items()))})")
    S3.lock_usdc(o, buyer, flow)
    o = S3.wait_order(o["id"], {"settled", "refunded"})
    chk(o["status"] == "settled", f"{flow}: {winner} delivered and claimed")
    ev = S3.history(o, "delivered")["evidence"]
    rc_d = BT.receipt(ev["evm_tx"])
    value = int(BT.rpc_result("eth_getTransactionByHash", [ev["evm_tx"]])["value"], 16) // WEI_PER_RAO
    S3.note_tx(flow, f"payIn ({winner})", "bittensor", rc_d, tao=value / RAO, fee_tao=rc_d["fee_wei"] / WEI_PER_RAO / RAO)
    S3.note_tx(flow, f"claim ({winner})", "base", BASE.receipt(S3.history(o, "settled")["tx"]))
    results["flows"][flow].update(order=o["id"], winner=winner, usdc=usdc / USDC, payin_tao=value / RAO)
    return {"order": o, "payin_rao": value, "bt_fee_rao": rc_d["fee_wei"] // WEI_PER_RAO, "payin_block": rc_d["block"]}


def cash_out(flow: str, wallet: str, cold: bytes, hk: bytes, payout, alpha: int, winner: str, ref_ck: bytes) -> dict:
    """A native seller (`wallet`) sells `alpha` for USDC to `payout`; `winner` must lock and the seller delivers."""
    results["flows"][flow] = {}
    o = S3.post_order({"kind": "cash_out", "alpha": alpha, "netuid": NETUID, "stake_hotkey": hx(hk),
                       "payout": payout.address, "min_usdc": 0, "deliver_from": "native", "seller_coldkey": hx(cold)})
    o = S3.wait_order(o["id"], {"locked", "resting", "expired"}, 60)
    q = {x["filler"]: x["usdc_out"] for x in o["quotes"]}
    chk(o["status"] == "locked" and o["award"]["by"] == winner,
        f"{flow}: {winner} wins the cash-out and locks its USDC "
        f"(bids: {', '.join(f'{n} {u / USDC:.2f}' for n, u in sorted(q.items()))})")
    S3.note_tx(flow, f"lock ({winner})", "base", BASE.receipt(S3.history(o, "locked")["tx"]))
    S3.verify_lock_for(o, payout.address)
    t = o["award"]["terms"]
    wait_for_emission(hk, ref_ck, NETUID)
    out = btcli("tx", "transfer-stake", "--dest", pubkey_to_ss58(bytes.fromhex(t["a"][2:])), "--hotkey",
                pubkey_to_ss58(hk), "--netuid", str(NETUID), "--amount-alpha", f"{alpha / RAO:.9f}", "-w", wallet,
                "-y", "--no-mev-shield", json_out=True)
    chk(bool(out.get("success")), f"{flow}: seller sent the alpha (native transfer_stake)")
    blk, idx = (int(x) for x in out["extrinsic_id"].split("-"))
    evidence = {"block_hash": out["block_hash"], "extrinsic_idx": idx}
    results["txs"].setdefault(flow, []).append({"name": f"transfer_stake ({wallet})", "chain": "bittensor",
                                                "tx": out["extrinsic_id"], "block": blk, "gas": 0, "ok": True,
                                                "fee_tao": out.get("fee_tao")})
    http("POST", gateway_url(f"/orders/{o['id']}/delivered"), {"evidence": evidence})
    st, att = S3.attest(o, evidence)
    chk(st == 200, f"{flow}: PLACEHOLDER validator checked the transfer_stake and signed")
    S3.claim(o, payout, att["signature"], flow)
    o = S3.wait_order(o["id"], {"settled"}, 30)
    results["flows"][flow].update(order=o["id"], winner=winner, alpha=alpha / RAO, usdc=q[winner] / USDC)
    return {"order": o, "usdc": q[winner], "block": blk, "fee_rao": round(float(out.get("fee_tao") or 0) * RAO),
            "to": bytes.fromhex(t["a"][2:])}


def spend(hk_name: str, amount: int) -> None:
    btcli("gamma", "spend", "--netuid", str(NETUID), "--service-hotkey", ss58_of("owner", "default"),
          "--amount-gamma", f"{amount / RAO:.9f}", "-w", "buyer", "-H", hk_name, "-y")


def score_phase(name: str, base_to: int) -> dict:
    r = score(ROOT / "runs", 0, base_to)
    say(f"\n  scores after {name} (Base blocks 0..{base_to}):")
    for line in _lines(r):
        say("  " + line)
    results["phases"][name] = r
    return r


def _lines(r: dict) -> list[str]:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        show(r)
    return buf.getvalue().splitlines()


def fill_of(r: dict, order_id: str) -> dict:
    return next(f for f in r["fills"] if f["order"] == order_id)


# ---------- setup for this step ----------

def setup_attacker(k: dict) -> dict:
    section("attacker: filler-w and its second wallet (filler-w2 on Base, 'wash' on Bittensor)")
    w, w2 = evm_key("filler-w"), evm_key("filler-w2")
    for a in (w, w2):
        BASE.rpc_result("anvil_setBalance", [a.address, hex(100 * 10**18)])
        BASE.tx(k["base_deployer"], S3.dep["usdc"], "mint(address,uint256)", (a.address, 5_000 * USDC))
    S3.fund_bt(w, 30)
    wash = ensure_wallet("wash")
    hk_name = f"w{secrets.token_hex(3)}"
    wash_hk = pub(ensure_hotkey("wash", hk_name))
    seller_hk = k["seller_hk"]
    if stake_of(seller_hk, pub(wash), NETUID) < 4 * S3.alpha_for_usd(75):
        btcli("tx", "transfer", "--dest", wash, "--amount-tao", "30", "-w", "alice", "-y")
        btcli("stake", "add", "--netuid", str(NETUID), "--hotkey", pubkey_to_ss58(seller_hk), "--amount-tao", "5",
              "-w", "wash", "-y", "--no-slippage-protection", "--no-mev-shield")
    say(f"  filler-w {w.address}; filler-w2 {w2.address}; wash coldkey {wash}, Gamma hotkey wash/{hk_name}; "
        f"wash alpha {stake_of(seller_hk, pub(wash), NETUID) / RAO:.4f} on {pubkey_to_ss58(seller_hk)}")
    return {"w": w, "w2": w2, "wash": wash, "wash_cold": pub(wash), "wash_hk": wash_hk}


def restart_filler(name: str, spread: int) -> None:
    S3.stop(name)
    S3.start(name, S3.PY, "services/filler.py", "--name", name, "--spread-bps", str(spread))
    time.sleep(2)
    check_running(name)


def check_running(name: str) -> None:
    chk(S3.procs[name].poll() is None, f"{name} running")


# ---------- phases ----------

def phase1(k: dict, buyer_cold: bytes, buyer_hk: bytes) -> dict:
    a = S3.scenario_pay_in(k, buyer_cold, buyer_hk)
    b = S3.scenario_cash_out(k)
    c = S3.scenario_match(k, buyer_cold, buyer_hk)
    r = score_phase("phase 1: fillers at their usual spreads", BASE.block_number())
    f1, f2 = fill_of(r, a["order"]["id"]), fill_of(r, b["order"]["id"])
    chk(f1["improvement_pct"] < 0 and f2["improvement_pct"] < 0 and f1["score"] == f2["score"] == 0,
        "filler-a gave less than the pool would (spread + fee): improvement < 0, score 0")
    chk(fill_of(r, c["order"]["id"])["match"] and all(f["filler"] for f in r["fills"] if not f["match"]),
        "the match fill is scored but has no filler, so no weight")
    chk(sum(e["score"] for e in r["weights"].values()) == 0, "no filler has any score yet")
    return {"a": a, "c": c}


def phase2(k: dict, buyer_cold: bytes, buyer_hk: bytes, hk_name: str, p1: dict) -> dict:
    section(f"phase 2: filler-b quotes {-HONEST_SPREAD_BPS / 100:.0f}% better than the pool")
    restart_filler("filler-b", HONEST_SPREAD_BPS)
    fb = k["filler-b"]
    s0 = {"usdc": S3.usdc_of(fb.address), "tao": tao_wei(fb.address)}
    h4 = pay_in("H4_pay_in", k["buyer3"], buyer_cold, buyer_hk, 100 * USDC, "filler-b")
    ref_ck = pub(h160_to_ss58(k["seller_evm"].address))
    h5 = cash_out("H5_cash_out", "seller", pub(k["seller_coldkey"]), k["seller_hk"], k["seller_payout"],
                  S3.alpha_for_usd(75), "filler-b", ref_ck)

    section("phase 2: the buyer spends Gamma at the service")
    r = score(ROOT / "runs")
    g = {o: fill_of(r, o)["gamma"] for o in (p1["a"]["order"]["id"], p1["c"]["order"]["id"], h4["order"]["id"])}
    amount = round((g[p1["a"]["order"]["id"]] + g[p1["c"]["order"]["id"]] + g[h4["order"]["id"]] / 2) * RAO)
    before = gamma_deposit(NETUID, buyer_hk)["balance"]
    spend(hk_name, amount)
    chk(before - gamma_deposit(NETUID, buyer_hk)["balance"] == amount,
        f"buyer spent {amount / RAO:.4f} Gamma: the first pay-in and the match in full, half of filler-b's")
    r = score_phase("phase 2: filler-b beats the pool; the buyer spends", BASE.block_number())
    f4, f5 = fill_of(r, h4["order"]["id"]), fill_of(r, h5["order"]["id"])
    chk(f4["improvement_pct"] > 0 and f5["improvement_pct"] > 0 and f4["score"] > 0 and f5["score"] > 0,
        "filler-b's fills beat the pool: both score")
    chk(abs(f4["spent_share"] - 0.5) < 0.01 and fill_of(r, p1["a"]["order"]["id"])["spent_share"] == 1.0,
        "spends count oldest Gamma first: first pay-in 100% spent, filler-b's pay-in 50%")
    chk(abs(r["weights"][fb.address.lower()]["weight"] - 1) < 1e-12, "filler-b has all the weight")

    # What filler-b paid for its score: everything it gave beyond what it got, at pool value.
    fee4 = 100 * USDC * FEE_BPS // 10_000
    cost4 = usd(h4["payin_rao"] + h4["bt_fee_rao"]) - (100 * USDC - fee4) / USDC \
        + base_gas("H4_pay_in", ("claim (filler-b)",)) * BASE_GAS_USD
    cost5 = h5["usdc"] / USDC - f5["pool_usdc"] + base_gas("H5_cash_out", ("lock (filler-b)",)) * BASE_GAS_USD
    s1 = {"usdc": S3.usdc_of(fb.address), "tao": tao_wei(fb.address)}
    chk(s0["usdc"] - s1["usdc"] == h5["usdc"] - (100 * USDC - fee4)
        and abs((s0["tao"] - s1["tao"]) // WEI_PER_RAO - h4["payin_rao"] - h4["bt_fee_rao"]) <= 1,
        "filler-b's balances moved by exactly the TAO, fees and USDC counted")
    score_b = f4["score"] + f5["score"]
    rho = (cost4 + cost5) / score_b
    results["honest"] = {"filler": "filler-b", "spread_bps": HONEST_SPREAD_BPS,
                         "fills": {"pay_in": {"usd": 100.0, "score": f4["score"], "cost_usd": cost4},
                                   "cash_out": {"usd": h5["usdc"] / USDC, "score": f5["score"], "cost_usd": cost5}},
                         "score": score_b, "cost_usd": cost4 + cost5, "usd_per_score": rho}
    say(f"  filler-b paid {cost4 + cost5:.4f} USD for score {score_b:.4f}: it breaks even at {rho:.4f} USD of "
        "emission per point of score")
    return {"rho": rho}


def phase3(k: dict, att: dict, rho: float) -> None:
    section(f"phase 3: attack: filler-w ({-ATTACK_SPREAD_BPS / 100:.0f}% better than the pool) fills only its "
            "own second wallet")
    S3.start("filler-w", S3.PY, "services/filler.py", "--name", "filler-w", "--spread-bps", str(ATTACK_SPREAD_BPS))
    time.sleep(2)
    check_running("filler-w")
    w, w2 = att["w"], att["w2"]

    def bal() -> dict:
        return {"usdc": S3.usdc_of(w.address) + S3.usdc_of(w2.address), "tao_w": tao_wei(w.address)}

    s0 = bal()
    w1 = pay_in("W1_wash_pay_in", w2, att["wash_cold"], att["wash_hk"], 100 * USDC, "filler-w")
    s1 = bal()
    fee1 = 100 * USDC * FEE_BPS // 10_000
    chk(s0["usdc"] - s1["usdc"] == fee1, "W1: the attacker's two wallets together lost only the 0.50 USDC fee")
    chk(abs((s0["tao_w"] - s1["tao_w"]) // WEI_PER_RAO - w1["payin_rao"] - w1["bt_fee_rao"]) <= 1,
        "W1: filler-w's TAO fell by the TAO paid in plus the transaction fee")
    gamma_got = gamma_deposit(NETUID, att["wash_hk"])["balance"]

    ref_ck = pub(h160_to_ss58(k["seller_evm"].address))
    wash_before = stake_of(k["seller_hk"], att["wash_cold"], NETUID)
    w2_ = cash_out("W2_wash_cash_out", "wash", att["wash_cold"], k["seller_hk"], w2,
                   min(S3.alpha_for_usd(75), wash_before // 2), "filler-w", ref_ck)
    s2 = bal()
    fee2 = w2_["usdc"] * FEE_BPS // 10_000
    chk(s1["usdc"] - s2["usdc"] == fee2, f"W2: the attacker's two wallets together lost only the "
        f"{fee2 / USDC:.2f} USDC fee")
    b = w2_["block"]
    mirror = mapped_account(w.address)
    moved = sum(stake_of(k["seller_hk"], c, NETUID, b) - stake_of(k["seller_hk"], c, NETUID, b - 1)
                for c in (att["wash_cold"], mirror))
    chk(no_emission_in(b, k["seller_hk"], ref_ck, NETUID) and abs(moved) <= 2,
        "W2: the alpha only moved between the attacker's own coldkeys (sum of both stakes unchanged, ±2 rao)")

    r = score_phase("phase 3: wash trades", BASE.block_number())
    fw1, fw2 = fill_of(r, w1["order"]["id"]), fill_of(r, w2_["order"]["id"])
    cost1 = fee1 / USDC + usd(w1["payin_rao"] + w1["bt_fee_rao"]) \
        + base_gas("W1_wash_pay_in", ("approve USDC (buyer)", "lock (buyer)", "claim (filler-w)")) * BASE_GAS_USD
    cost2 = fee2 / USDC + usd(w2_["fee_rao"]) \
        + base_gas("W2_wash_cash_out", ("lock (filler-w)", "claim")) * BASE_GAS_USD
    wt = r["weights"].get(w.address.lower(), {})
    out = {}
    for name, f, cost in (("pay_in", fw1, cost1), ("cash_out", fw2, cost2)):
        reward = f["score"] * rho
        out[name] = {"usd": f["usd"], "improvement_pct": f["improvement_pct"], "speed": f["speed"],
                     "spent_credit": f["spent_credit"], "score": f["score"], "cost_usd": cost,
                     "reward_usd_at_honest_break_even": reward, "reward_over_cost": reward / cost,
                     "pays": reward > cost}
        say(f"  wash {name}: {f['usd']:.2f} USD, improvement {f['improvement_pct']:+.3f}%, score {f['score']:.4f}, "
            f"cost {cost:.4f} USD, reward {reward:.4f} USD -> {'PAYS' if reward > cost else 'does not pay'} "
            f"(reward/cost {reward / cost:.2f})")
    out.update(weight=wt.get("weight", 0.0), score=wt.get("score", 0.0), gamma_kept=gamma_got / RAO,
               break_even_emission_usd={n: out[n]["cost_usd"] / (out[n]["score"] / sum(
                   e["score"] for e in r["weights"].values())) if out[n]["score"] else None
                   for n in ("pay_in", "cash_out")})
    say(f"  filler-w now has weight {out['weight']:.4f}; filler-b {r['weights'][k['filler-b'].address.lower()]['weight']:.4f}")
    results["attack"] = out
    chk(not out["pay_in"]["pays"], "wash pay-in costs more than it earns (the TAO paid in buys Gamma only the "
        "attacker's own deposit holds)")
    # The brief's requirement; this fails if the attack pays, and the run reports it.
    results["attack"]["cash_out_requirement_met"] = not out["cash_out"]["pays"]


def main() -> int:
    RUN.mkdir(parents=True, exist_ok=True)
    S3.RUN = RUN
    stop_feed = threading.Event()

    def feeder():
        while not stop_feed.wait(15):
            try:
                feed_price()
            except Exception as e:
                say(f"  (price feed failed: {e})")

    ok = False
    try:
        k = S3.setup()
        threading.Thread(target=feeder, daemon=True).start()
        att = setup_attacker(k)
        buyer_cold = pub(ss58_of("buyer"))
        hk_name = f"s4{secrets.token_hex(3)}"
        buyer_hk = pub(ensure_hotkey("buyer", hk_name))
        p1 = phase1(k, buyer_cold, buyer_hk)
        p2 = phase2(k, buyer_cold, buyer_hk, hk_name, p1)
        phase3(k, att, p2["rho"])
        ok = all(c["ok"] for c in results["checks"])
        met = results["attack"]["cash_out_requirement_met"]
        section(("STEP 4 PASS" if met else "STEP 4 FAIL: a wash cash-out earns more than it costs")
                if ok else "STEP 4 FAIL")
        ok = ok and met
    except CheckFailed as e:
        section(f"STEP 4 FAIL: {e}")
    finally:
        stop_feed.set()
        for n in list(S3.procs):
            S3.stop(n)
        results["deployment"] = S3.dep
        (RUN / "step4.json").write_text(json.dumps(results, indent=1, default=hx))
        for f in ("gateway-orders.json", "validator-attestations.jsonl"):
            if (ROOT / "runs" / f).exists():
                (RUN / f).write_bytes((ROOT / "runs" / f).read_bytes())
        say(f"  results: {RUN.relative_to(ROOT)}/step4.json, service logs in {RUN.relative_to(ROOT)}/")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
