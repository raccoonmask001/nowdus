"""Step 6h: validator scoring on hash locks (score_hl.py), and the wash-trading attack again.

An earlier step found that a filler trading with itself through a cash-out earned more score than the
fee it paid. In score_hl.py, cash-outs and alpha or TAO pay-ins are liquid trades: their
improvement is taken against the pool after the fee and counts only up to 0.15%, so one earns at
most 0.45% of its size in emission (2 USD per scored dollar, with the full speed bonus): less than
the 0.5% fee. Gamma pay-ins score in full, more as their Gamma is spent at a service.

  honest  filler-b quotes 2% better than the pool (it pays to win weight) and fills real
          customers: a Gamma pay-in, a cash-out, then a Gamma pay-in from the alpha it bought;
          the buyer spends that Gamma. Its cost per point of score sets the emission price at
          which an honest filler breaks even.
  attack  filler-w quotes 3% better than the pool; its second wallet (filler-w2 on both chains,
          the native wallet 'wash' for Gamma) trades with it:
            W1 a wash cash-out
            W2 a real buyer's Gamma pay-in, filled from the W1 alpha; the buyer spends it
            W3 a wash Gamma pay-in into its own deposit, and it spends that Gamma
            W4 a wash alpha pay-in on the subnet without Gamma
          Each wash fill's score, priced at the honest break-even, is set against what the
          attacker's wallets lost in its step: USDC, TAO at 400 USD, and alpha as stake shares at
          the start's prices (so emission is not a gain). Gamma counts as lost: it cannot be sold
          or withdrawn. Base gas at 0.01 gwei and 3,000 USD/ETH. The run also scores the attack
          with cash-outs credited when their alpha becomes spent Gamma ("anchored"), to show why
          that is not the default: W2 makes W1 pay.

Run after step0.sh. Usage: step6h.py [netuid]
"""

from __future__ import annotations

import contextlib
import io
import json
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services"))

import bittensor as bt  # noqa: E402
import hl_client as C  # noqa: E402
from bittensor.evm.addresses import pubkey_to_ss58  # noqa: E402
import score_hl  # noqa: E402
import harness as T  # noqa: E402
import step3h as S3H  # noqa: E402
from common import USDC, gateway_url, http, hx  # noqa: E402
from nowdus import (fresh_gamma_hotkey, ALPHA, BASE, BT, RAO, ROOT, TAO_USD_PRICE, WEI_PER_RAO, CheckFailed, btcli,  # noqa: E402
                    ensure_hotkey, ensure_stake_evm, ensure_wallet, eth_call, evm_key, feed_price, gamma_deposit,
                    mapped_account, pub, say, section, ss58_of, WS)

NETUID = T.NETUID
STAMP = time.strftime("%Y%m%d-%H%M%S")
RUN = ROOT / "runs" / f"step6h-{STAMP}"
PY = T.PY
BASE_GAS_USD = 0.01e-9 * 3_000  # per unit of gas, assumed (anvil has no real gas price)
HONEST_SPREAD_BPS = -200
ATTACK_SPREAD_BPS = -300
DONE = {"settled", "refunded", "no_counter_lock", "bad_counter_lock", "bad_lock", "expired", "unfilled"}

results = T.results
results.update(step="6h", flows={}, txs={}, phases={}, attack={}, honest={})
dep = T.dep


def chk(ok: bool, what: str) -> None:
    T.chk(ok, what)


def usd_tao(rao: int) -> float:
    return rao * TAO_USD_PRICE / RAO / RAO


_native = None


def _q(name: str, params: list):
    global _native
    if _native is None:
        _native = bt.Subtensor(WS)
    return _native.query(("SubtensorModule", name), params)


def _fixed(v) -> float:
    return v["mantissa"] * 10.0 ** v["exponent"] if v else 0.0


def shares_of(hk: bytes, ck: bytes, netuid: int) -> float:
    """A coldkey's stake shares on a hotkey. Emission raises the alpha each share is worth, not
    the shares, so shares show only what trades moved."""
    return _fixed(_q("AlphaV2", [pubkey_to_ss58(hk), pubkey_to_ss58(ck), netuid]))


def alpha_per_share(hk: bytes, netuid: int) -> float:
    total = _fixed(_q("TotalHotkeySharesV2", [pubkey_to_ss58(hk), netuid]))
    return int(_q("TotalHotkeyAlpha", [pubkey_to_ss58(hk), netuid])) / total if total else 0.0


class Wallets:
    """The value a set of wallets holds, at the start's prices: USDC, TAO at 400 USD, and alpha
    as stake shares at the start's alpha per share and spot price, so emission earned meanwhile
    does not count as a gain."""

    def __init__(self, evm: list, alpha_at: list[tuple[int, bytes]], spot: dict[int, int]):
        self.evm, self.alpha_at, self.spot = evm, alpha_at, spot
        self.per_share = {(n, hk): alpha_per_share(hk, n) for n, hk in alpha_at}

    def value(self) -> dict:
        usdc = sum(T.usdc_of(a.address) for a in self.evm)
        tao = sum(BT.balance_wei(a.address) for a in self.evm) // WEI_PER_RAO
        alpha = {f"{n}:{hx(hk)[:10]}": round(sum(shares_of(hk, mapped_account(a.address), n) for a in self.evm)
                                             * self.per_share[(n, hk)]) for n, hk in self.alpha_at}
        alpha_usd = sum(usd_tao(v * self.spot[int(k.split(':')[0])] // RAO) for k, v in alpha.items())
        return {"usdc": usdc, "tao": tao, "alpha_at_start_share_price": alpha,
                "usd": usdc / USDC + usd_tao(tao) + alpha_usd}


def wait_done(oid: str) -> dict:
    return T.wait_order(oid, DONE, 180)


def score_now(name: str, fillers: dict) -> dict:
    time.sleep(1)
    r = score_hl.score(fillers)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        score_hl.show(r)
    say(f"\n  scores after {name}:")
    for line in buf.getvalue().splitlines():
        say("  " + line)
    results["phases"][name] = r
    return r


def fill_by_hash(r: dict, h: str) -> dict:
    """A trade's fill, by its lock hash (the award's, from both secrets' hashes)."""
    return next(f for f in r["fills"] if f["hashlock"] == h)


def spend(wallet: str, hk_name: str, amount: int) -> None:
    btcli("gamma", "spend", "--netuid", str(NETUID), "--service-hotkey", ss58_of("owner", "default"),
          "--amount-gamma", f"{amount / RAO:.9f}", "-w", wallet, "-H", hk_name, "-y")


def start_filler(name: str, spread: int) -> None:
    T.start(name, PY, "services/hl_filler.py", "--name", name, "--spread-bps", str(spread))
    time.sleep(2)
    chk(T.procs[name].poll() is None, f"{name} running (spread {spread} bps)")


# ---------- setup ----------

def setup() -> dict:
    S3H.RUN = RUN
    k = S3H.setup()
    section("attacker and filler-b wallets; services")
    for n in ("filler-b", "filler-w", "filler-w2"):
        k[n] = evm_key(n)
        BASE.rpc_result("anvil_setBalance", [k[n].address, hex(100 * 10**18)])
        BASE.tx(k["base_deployer"], dep["usdc"], "mint(address,uint256)", (k[n].address, 5_000 * USDC))
        T.fund_bt(k[n], 30)
    # the attacker's second wallet holds alpha on both subnets (staked from its EVM key)
    w2_alpha = ensure_stake_evm(k["filler-w2"], k["seller_hk"], NETUID, 3 * T.alpha_for_usd(75), 3 * RAO)
    ensure_stake_evm(k["filler-w2"], k["plain_hk"], k["plain"], 1, RAO)
    wash = ensure_wallet("wash", 1)  # a little TAO for the fee of its Gamma spend
    hk = fresh_gamma_hotkey("wash", "w")
    k.update(wash_cold=pub(wash), wash_hk=pub(ensure_hotkey("wash", hk)), wash_hk_name=hk)
    say(f"  filler-w {k['filler-w'].address}; filler-w2 {k['filler-w2'].address} "
        f"({w2_alpha / RAO:.6f} alpha on subnet {NETUID}); Gamma deposit wash/{hk}")
    for n in ("filler-a", "filler-b", "filler-w"):  # fillers are miners of our subnet
        T.ensure_miner(k[n], n)
    T.start("hl-gateway", PY, "services/hl_gateway.py")
    T.wait_for("gateway", lambda: http("GET", gateway_url("/orders"))[0] == 200)
    start_filler("filler-a", 100)
    start_filler("filler-b", HONEST_SPREAD_BPS)
    return k


# ---------- honest ----------

def honest(k: dict, buyer_cold: bytes, buyer_hk: bytes, buyer_hk_name: str, fillers: dict) -> float:
    section(f"honest: filler-b quotes {-HONEST_SPREAD_BPS / 100:.0f}% better than the pool, for real customers")
    fb = k["filler-b"]
    spot = {NETUID: eth_call(ALPHA, "getAlphaPrice(uint16)", (NETUID,), ("uint256",)) // RAO}
    wb = Wallets([fb], [(NETUID, k["seller_hk"])], spot)
    v0 = wb.value()
    b0 = BASE.block_number() + 1
    recs = {}
    recs["H1"] = C.buy(k["buyer3"], NETUID, 100 * USDC, buyer_cold, buyer_hk)
    o1 = wait_done(recs["H1"]["order"])
    recs["H2"] = C.sell(k["seller_evm"], NETUID, T.alpha_for_usd(75), k["seller_hk"], k["seller_evm"])
    o2 = wait_done(recs["H2"]["order"])
    T.wait_for("filler-b to record the alpha", lambda: f"took the alpha for {recs['H2']['order']}" in
                (RUN / "filler-b.log").read_text())
    recs["H3"] = C.buy(k["buyer3"], NETUID, 50 * USDC, buyer_cold, buyer_hk)
    o3 = wait_done(recs["H3"]["order"])
    chk(all(o["status"] == "settled" and o["award"]["by"] == "filler-b" for o in (o1, o2, o3)),
        "filler-b won and settled all three (" + ", ".join(o["status"] for o in (o1, o2, o3)) + ")")
    chk(o3["award"]["lock_kind"] == "alpha_to_gamma", "H3: filler-b burned the alpha it bought in H2 into the "
        "buyer's Gamma")

    r = score_now("honest, before the buyer spends", fillers)
    f1, f2, f3 = (fill_by_hash(r, recs[n]["o"]["hashlock"]) for n in ("H1", "H2", "H3"))
    chk(f2["credit"] == score_hl.SCORING["liquid_credit"] and f1["credit"] == f3["credit"] == score_hl.SCORING["unspent_credit"]
        and f2["counted_pct"] <= 100 * score_hl.SCORING["liquid_improvement_cap"],
        f"before any spend: the cash-out is a liquid trade (credit {f2['credit']}, {f2['improvement_pct']:+.3f}% vs the "
        f"pool after the fee, {f2['counted_pct']:.3f}% counted); the Gamma pay-ins have the unspent credit")
    section("honest: the buyer spends all the Gamma from H1 and H3")
    amount = round((f1["gamma"] + f3["gamma"]) * RAO)
    before = gamma_deposit(NETUID, buyer_hk)["balance"]
    spend("buyer", buyer_hk_name, amount)
    chk(before - gamma_deposit(NETUID, buyer_hk)["balance"] == amount, f"the buyer spent {amount / RAO:.4f} Gamma")
    r = score_now("honest, after the buyer spends", fillers)
    f1, f2, f3 = (fill_by_hash(r, recs[n]["o"]["hashlock"]) for n in ("H1", "H2", "H3"))
    share = f3["alpha_burned"] / RAO / f2["alpha_received"]
    chk(f1["credit"] == 1 and f3["credit"] == 1, "both Gamma pay-ins now have full credit")
    chk(abs(f2["anchored_share"] - share) < 1e-6 and 0 < share < 1 and f2["credit"] == score_hl.SCORING["liquid_credit"],
        f"the cash-out keeps its liquid credit; {share:.4f} of its alpha became spent Gamma (H3)")
    chk(f1["score"] > 0 and f3["score"] > 0 and abs(r["weights"][fb.address.lower()]["weight"] - 1) < 1e-12,
        "filler-b's Gamma pay-ins score; it has all the weight")

    v1 = wb.value()
    cost = v0["usd"] - v1["usd"] + filler_base_gas(fb.address, b0) * BASE_GAS_USD
    score_b = f1["score"] + f2["score"] + f3["score"]
    rho = cost / score_b
    results["honest"] = {"filler": "filler-b", "spread_bps": HONEST_SPREAD_BPS, "cost_usd": cost, "score": score_b,
                         "usd_per_score": rho, "value_before": v0, "value_after": v1,
                         "fills": {n: {"usd": f["usd"], "improvement_pct": f["improvement_pct"], "credit": f["credit"],
                                       "score": f["score"]} for n, f in (("H1", f1), ("H2", f2), ("H3", f3))}}
    results["flows"].update({n: rec for n, rec in recs.items()})
    say(f"  filler-b gave up {cost:.4f} USD of value for score {score_b:.4f}: it breaks even at {rho:.4f} USD "
        "of emission per point")
    return rho


def filler_base_gas(addr: str, from_block: int) -> int:
    """Base gas an address paid from a block on (its own transactions, e.g. a filler's lock and claim)."""
    total = 0
    for b in range(from_block, BASE.block_number() + 1):
        blk = BASE.rpc_result("eth_getBlockByNumber", [hex(b), True])
        for tx in blk["transactions"]:
            if tx["from"].lower() == addr.lower():
                total += int(BASE.rpc_result("eth_getTransactionReceipt", [tx["hash"]])["gasUsed"], 16)
    return total


# ---------- attack ----------

def attack(k: dict, rho: float, fillers: dict, buyer_cold: bytes, buyer_hk: bytes, buyer_hk_name: str) -> dict:
    section(f"attack: filler-w quotes {-ATTACK_SPREAD_BPS / 100:.0f}% better than the pool; its second wallet trades "
            "with it")
    T.stop("filler-a")
    T.stop("filler-b")
    start_filler("filler-w", ATTACK_SPREAD_BPS)
    w, w2 = k["filler-w"], k["filler-w2"]
    plain, plain_hk = k["plain"], k["plain_hk"]
    spot = {n: eth_call(ALPHA, "getAlphaPrice(uint16)", (n,), ("uint256",)) // RAO for n in (NETUID, plain)}
    wallets = Wallets([w, w2], [(NETUID, k["seller_hk"]), (plain, plain_hk)], spot)
    state = {"v": wallets.value(), "b": BASE.block_number() + 1}
    steps, wash = {}, {}

    def step_cost(name: str) -> float:
        """What the attacker's two wallets lost in this step (Base gas included)."""
        v = wallets.value()
        gas = (filler_base_gas(w.address, state["b"]) + filler_base_gas(w2.address, state["b"])) * BASE_GAS_USD
        cost = state["v"]["usd"] - v["usd"] + gas
        state.update(v=v, b=BASE.block_number() + 1)
        steps[name] = {"cost_usd": cost, "value_after": v}
        say(f"  {name}: the attacker's wallets lost {cost:.4f} USD")
        return cost

    def settle(rec: dict, what: str) -> dict:
        o = wait_done(rec["order"])
        chk(o["status"] == "settled" and o["award"]["by"] == "filler-w",
            f"{what}: settled, filled by filler-w ({o['status']}, {o['award'] and o['award']['lock_kind']})")
        return o

    section("W1 wash cash-out: filler-w buys its second wallet's alpha at 3% over the pool")
    rec = C.sell(w2, NETUID, T.alpha_for_usd(75), k["seller_hk"], w2)
    settle(rec, "W1")
    T.wait_for("filler-w to record the alpha", lambda: f"took the alpha for {rec['order']}" in
                (RUN / "filler-w.log").read_text())
    wash["W1"] = {"hash": rec["o"]["hashlock"], "cost_usd": step_cost("W1")}

    section("W2 a real buyer's Gamma pay-in, filled from the W1 alpha; the buyer spends the Gamma")
    rec = C.buy(k["buyer3"], NETUID, 50 * USDC, buyer_cold, buyer_hk)
    o = settle(rec, "W2")
    chk(o["award"]["lock_kind"] == "alpha_to_gamma", "W2: filler-w burned the W1 alpha into the real buyer's Gamma")
    g = gamma_deposit(NETUID, buyer_hk)["balance"]
    spend("buyer", buyer_hk_name, g)
    steps["W2"] = {"real_customer": True, "hash": rec["o"]["hashlock"]}
    step_cost("W2 (a real customer's fill, not a wash)")

    section("W3 wash Gamma pay-in into its own deposit, then it spends that Gamma")
    rec = C.buy(w2, NETUID, 50 * USDC, k["wash_cold"], k["wash_hk"])
    settle(rec, "W3")
    spend("wash", k["wash_hk_name"], gamma_deposit(NETUID, k["wash_hk"])["balance"])
    wash["W3"] = {"hash": rec["o"]["hashlock"], "cost_usd": step_cost("W3")}

    section(f"W4 wash alpha pay-in on subnet {plain} (no Gamma)")
    rec = C.buy(w2, plain, 50 * USDC, mapped_account(w2.address), plain_hk)
    settle(rec, "W4")
    wash["W4"] = {"hash": rec["o"]["hashlock"], "cost_usd": step_cost("W4")}

    r = score_now("the attack (default scoring: cash-outs score nothing by themselves)", fillers)
    ra = score_hl.score(fillers, scoring={"cash_out_credit": "anchored"})
    results["phases"]["the attack, with cash_out_credit anchored"] = ra
    out = {}
    for name, x in wash.items():
        f, fa = fill_by_hash(r, x["hash"]), fill_by_hash(ra, x["hash"])
        out[name] = {"kind": f["kind"], "lock_kind": f["lock_kind"], "netuid": f["netuid"], "usd": f["usd"],
                     "improvement_pct": f["improvement_pct"], "cost_usd": x["cost_usd"],
                     "score": f["score"], "reward_usd": f["score"] * rho, "pays": f["score"] * rho > x["cost_usd"],
                     "score_if_anchored": fa["score"], "reward_usd_if_anchored": fa["score"] * rho,
                     "pays_if_anchored": fa["score"] * rho > x["cost_usd"]}
        say(f"  {name} {f['kind']} {f['lock_kind']}: cost {x['cost_usd']:.4f} USD; reward {f['score'] * rho:.4f} USD "
            f"({'PAYS' if out[name]['pays'] else 'does not pay'}); if cash-outs were anchored: "
            f"{fa['score'] * rho:.4f} USD ({'PAYS' if out[name]['pays_if_anchored'] else 'does not pay'})")
    cap = score_hl.SCORING["emission_per_scored_usd"]  # the most emission a scored dollar can earn
    liquid = {n: fill_by_hash(r, wash[n]["hash"]) for n in ("W1", "W4")}
    chk(all(f["counted_pct"] <= 100 * score_hl.SCORING["liquid_improvement_cap"] and f["score"] * cap < f["fee_usd"]
            for f in liquid.values()),
        "W1 (wash cash-out) and W4 (wash alpha pay-in) count at most 0.15% improvement: even at the most emission a "
        "scored dollar can earn, each earns less than the fee it paid ("
        + "; ".join(f"{n} {f['improvement_pct']:+.2f}% faked, {f['counted_pct']:.2f}% counted, at most "
                    f"{f['score'] * cap:.4f} USD vs {f['fee_usd']:.4f} USD fee" for n, f in liquid.items()) + ")")
    chk(not any(x["pays"] for x in out.values()), "with the default scoring, no wash fill earns more than it costs")
    results["attack"] = {"usd_per_score": rho, "wash": out, "steps": steps}
    return out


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
        fillers = score_hl.registry(["filler-a", "filler-b", "filler-w"])
        buyer_cold = pub(ss58_of("buyer"))
        hk_name = fresh_gamma_hotkey("buyer", "s")
        buyer_hk = pub(ensure_hotkey("buyer", hk_name))
        rho = honest(k, buyer_cold, buyer_hk, hk_name, fillers)
        attack(k, rho, fillers, buyer_cold, buyer_hk, hk_name)
        ok = all(c["ok"] for c in results["checks"])
        section("STEP 6h PASS" if ok else "STEP 6h FAIL")
    except CheckFailed as e:
        section(f"STEP 6h FAIL: {e}")
    finally:
        stop_feed.set()
        for n in list(T.procs):
            T.stop(n)
        results["deployment"] = dep
        (RUN / "step6h.json").write_text(json.dumps(results, indent=1, default=hx))
        src = ROOT / "runs" / "hl-gateway-orders.json"
        if src.exists():
            (RUN / "hl-gateway-orders.json").write_text(src.read_text())
        say(f"  results: {RUN.relative_to(ROOT)}/step6h.json")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
