"""Step 11h: the treasury (services/treasury.py) and standing sales (agent.py autosell).

  F1  the limit: a subnet owner that also mines can't profit from trading with itself, so the
      most emission plus the owner's share must stay under the fee (scoring.check_cap)
  F2  trades: a 4,900 USD Gamma buy on the service subnet, an alpha buy on the subnet without Gamma, and a
      TAO buy; each pays the fee into the escrow
  F3  collect: the escrow's fees go to the treasury
  F4  shares: the owners of the service subnet and of the subnet without Gamma are owed 8% of
      their trades' fees; the TAO buy earns no share
  F5  pay: the service subnet's owner, owed more than the minimum, is paid in TAO the treasury buys
      through nowdus itself; the other owner, owed less, stays owed
  F6  buy and burn: the rest of the fees buys our subnet's alpha through nowdus itself, and the
      treasury burns it
  F7  a standing sale: `autosell --keep` sells the seller key's alpha above what it keeps; run
      again, it has nothing left worth selling
  F8  a standing sale from a native wallet: `autosell --from-wallet` moves the wallet's alpha
      above what it keeps to the key with btcli, then sells exactly that

Run after step0.sh. Usage: step11h.py [netuid]
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services"))

import harness as T  # noqa: E402
import hl_client as C  # noqa: E402
import scoring  # noqa: E402
import step3h as S3H  # noqa: E402
import treasury as TR  # noqa: E402
from common import USDC, gateway_url, http, hx  # noqa: E402
from nowdus import (BASE, EVM_KEYS, OUTSIDE, RAO, ROOT, CheckFailed, ensure_hotkey, feed_price, fresh_gamma_hotkey,  # noqa: E402
                    mapped_account, pub, say, section, ss58_encode, ss58_of, stake_of)

NETUID = T.NETUID
STAMP = time.strftime("%Y%m%d-%H%M%S")
RUN = ROOT / "runs" / f"step11h-{STAMP}"
PY = T.PY
STATE = RUN / "agent-trades"

results = T.results
results.update(step="11h", flows={}, treasury={}, cli={})
dep = T.dep


def chk(ok: bool, what: str) -> None:
    T.chk(ok, what)


def agent(key: str, *args: str, name: str) -> tuple[int, dict]:
    p = subprocess.run([PY, "services/agent.py", "--key-file", str(EVM_KEYS / f"{key}.key"), "--state", str(STATE),
                        *args], cwd=ROOT, capture_output=True, text=True, timeout=600)
    (RUN / f"agent-{name}.log").write_text(f"$ agent {' '.join(args)}\n{p.stdout}\n{p.stderr}")
    try:
        j = json.loads(p.stdout)
    except ValueError:
        j = {}
    results["cli"][name] = {"args": list(args), "code": p.returncode, "out": j}
    return p.returncode, j


def setup() -> dict:
    S3H.RUN = RUN
    k = S3H.setup()
    TR.LEDGER = RUN / "treasury" / "ledger.json"
    TR.A.STATE = RUN / "treasury" / "trades"
    TR.TREASURY.update(min_payout_usd=0.2, min_buy_usd=1.0, settle_blocks=0)
    TR.POLICY = "buy_and_burn"
    # a little of each chain's own coin for gas, under the reserve (so none of it is spent); TAO for the burn
    for c in OUTSIDE.values():
        c.rpc_result("anvil_setBalance", [k["treasury"].address, hex(10**15)])
    T.fund_bt(k["treasury"], 2)
    T.ensure_miner(k["filler-a"], "filler-a")
    section("services: the gateway, a keeper and filler-a")
    T.start("hl-gateway", PY, "services/hl_gateway.py")
    T.start("keeper", PY, "services/keeper.py")
    T.wait_for("gateway", lambda: http("GET", gateway_url("/orders"))[0] == 200)
    T.start("filler-a", PY, "services/hl_filler.py", "--name", "filler-a", "--spread-bps", "-15")
    time.sleep(2)
    chk(T.procs["filler-a"].poll() is None, "filler-a running")
    return k


def f1() -> None:
    section("F1 the owner's share stays under what the fee leaves")
    sc = scoring.SCORING
    scoring.check_cap(sc, {"base": 50}, 0.08)
    try:
        scoring.check_cap(sc, {"base": 50}, 0.10)
        refused = False
    except ValueError:
        refused = True
    chk(refused, "8% of the fee is accepted (0.45% + 0.04% < 0.5%); 10% is refused (0.45% + 0.05% is not under 0.5%)")


def escrow_fees() -> int:
    return BASE.call(dep["escrow"], "fees(address)", (dep["usdc"],), ("uint256",))


def f2(k: dict) -> dict:
    section("F2 trades that pay the fee")
    buyer_cold = pub(ss58_of("buyer"))
    buyer_hk = pub(ensure_hotkey("buyer", fresh_gamma_hotkey("buyer", "t")))
    fee0 = escrow_fees()
    trades = {
        "gamma": C.buy(k["buyer3"], NETUID, 4_900 * USDC, buyer_cold, buyer_hk, "gamma"),
        "alpha": C.buy(k["buyer3"], k["plain"], 100 * USDC, buyer_cold, k["plain_hk"], "alpha"),
        "tao": C.buy(k["buyer3"], NETUID, 50 * USDC, buyer_cold, None, "tao"),
    }
    chk(all(r["status"] == "delivered" for r in trades.values()),
        "a 4,900 USDC Gamma buy, a 100 USDC alpha buy (subnet without Gamma) and a 50 USDC TAO buy delivered ("
        + ", ".join(f"{n} {r['status']}" for n, r in trades.items()) + ")")
    fee = escrow_fees() - fee0
    chk(fee == (5_050 * USDC) * 50 // 10_000, f"the escrow holds {fee / USDC:.2f} USDC of fees (0.5% of 5,050)")
    results["flows"]["trades"] = {n: {kk: r.get(kk) for kk in ("order", "status", "delivered")} for n, r in trades.items()}
    return trades


def f3(key) -> int:
    section("F3 collect: the fees go to the treasury")
    fee = escrow_fees()
    before = T.usdc_of(key.address)
    r = TR.collect(key)
    results["treasury"]["collect"] = r
    got = T.usdc_of(key.address) - before
    chk(got == fee and escrow_fees() == 0, f"the treasury got {got / USDC:.2f} USDC; the escrow keeps none")
    return got


def f4(k: dict) -> dict:
    section("F4 shares: 8% of each subnet buy's fee to that subnet's owner")
    r = TR.shares()
    results["treasury"]["shares"] = r
    led = TR.load_ledger()
    owed = led["owed_usd"]
    want = {str(NETUID): 24.5 * 0.08, str(k["plain"]): 0.5 * 0.08}
    chk(all(abs(owed.get(n, 0) - v) < 1e-6 for n, v in want.items()) and len(owed) == 2,
        f"owed: subnet {NETUID} {owed.get(str(NETUID), 0):.4f} USD (8% of 24.50), subnet {k['plain']} "
        f"{owed.get(str(k['plain']), 0):.4f} USD (8% of 0.50); the TAO buy earns no share")
    r2 = TR.shares()
    chk(not r2["counted"] and TR.load_ledger()["owed_usd"] == owed, "counting again adds nothing")
    return owed


def f5(key, k: dict) -> None:
    section("F5 pay: the owner owed more than the minimum gets TAO")
    owner = TR.owner_of(NETUID)
    free0 = tao_free(owner)
    r = TR.pay(key)
    results["treasury"]["pay"] = r
    paid = [p for p in r["paid"] if p["netuid"] == NETUID]
    free1 = tao_free(owner)
    led = TR.load_ledger()
    chk(len(paid) == 1 and paid[0]["status"] == "delivered" and free1 > free0 and led["owed_usd"][str(NETUID)] < 1e-6,
        f"subnet {NETUID}'s owner got {(free1 - free0) / RAO:.6f} TAO for {paid[0]['usd'] if paid else 0:.2f} USD; "
        "nothing left owed")
    chk(not any(p["netuid"] == k["plain"] for p in r["paid"]) and led["owed_usd"][str(k["plain"])] > 0,
        f"subnet {k['plain']}'s owner, owed {led['owed_usd'][str(k['plain'])]:.4f} USD (under the 0.20 minimum), waits")


def tao_free(coldkey: bytes) -> int:
    return S3H.tao_free(ss58_encode(coldkey))


def f6(key) -> None:
    section("F6 buy and burn: the rest buys our subnet's alpha, then the treasury burns it")
    hk, ck = TR.our_hotkey(), mapped_account(key.address)
    before = stake_of(hk, ck, TR.OURS)
    r = TR.buy(key)
    results["treasury"]["buy"] = r
    b = r["bought"]
    chk(b and all(x["status"] == "delivered" and x["burned"] for x in b),
        f"bought {sum(x['alpha'] for x in b):.9f} alpha of subnet {TR.OURS} for {sum(x['usd'] for x in b):.2f} USD "
        "and burned it (" + ", ".join(f"{x['status']}, burned {x.get('burned')}" for x in b) + ")")
    chk(stake_of(hk, ck, TR.OURS) <= before, "the treasury holds no more alpha than before")
    left = sum(h["spendable_usd6"] for h in TR.holdings(TR.H.deployment(), key.address)) / 10**6
    owed = sum(TR.load_ledger()["owed_usd"].values())
    chk(left >= owed - 1e-6 and left < owed + 0.2, f"left: {left:.4f} USD, what owners are still owed ({owed:.4f})")


def f7(k: dict) -> None:
    section("F7 a standing sale: autosell sells the alpha above what the key keeps")
    hk = k["seller_hk"]
    held = stake_of(hk, mapped_account(k["seller_evm"].address), NETUID)
    sell = T.alpha_for_usd(100)
    keep = f"{(held - sell) / RAO:.9f}"
    usdc0 = T.usdc_of(k["seller_evm"].address)
    code, j = agent("seller_evm", "autosell", "--netuid", str(NETUID), "--stake-hotkey", hx(hk), "--keep", keep,
                    "--min-usd", "5", "--once", name="autosell")
    got = T.usdc_of(k["seller_evm"].address) - usdc0
    chk(code == 0 and j.get("status") == "claimed" and got > 0,
        f"sold {j.get('sold')} alpha (above {keep}) for {got / USDC:.2f} USDC ({j.get('status')}, at least "
        f"{j.get('min_amount')})")
    code, j = agent("seller_evm", "autosell", "--netuid", str(NETUID), "--stake-hotkey", hx(hk), "--keep", keep,
                    "--min-usd", "5", "--once", name="autosell-again")
    left = stake_of(hk, mapped_account(k["seller_evm"].address), NETUID)
    chk(code == 0 and j.get("status") in ("nothing_to_sell", "below_min_usd", "claimed") and left >= units9(keep),
        f"again: {j.get('status')}, selling only the emission since ({j.get('sold', 0)} alpha); the key still holds "
        f"{left / RAO:.9f}, at least the {keep} it keeps")


def f8(k: dict) -> None:
    section("F8 a standing sale from a native wallet: autosell --from-wallet")
    hk = k["seller_hk"]
    cold = pub(k["seller_coldkey"])
    native = stake_of(hk, cold, NETUID)
    sell = min(T.alpha_for_usd(100), native // 2)
    keep = f"{(native - sell) / RAO:.9f}"
    usdc0 = T.usdc_of(k["seller_evm"].address)
    code, j = agent("seller_evm", "autosell", "--netuid", str(NETUID), "--stake-hotkey", hx(hk), "--keep", keep,
                    "--from-wallet", "seller", "--btcli-arg=--no-mev-shield", "--min-usd", "1", "--once",
                    name="autosell-wallet")
    got = T.usdc_of(k["seller_evm"].address) - usdc0
    moved = (j.get("move") or {}).get("moved_alpha", 0)
    chk(code == 0 and j.get("status") == "claimed" and moved > 0 and abs(j.get("sold", 0) - moved) < 1e-9 and got > 0,
        f"moved {moved} alpha from the wallet 'seller' (above {keep}) and sold exactly that for {got / USDC:.2f} USDC "
        f"({j.get('status')}{', ' + str(j.get('move', {}).get('error')) if j.get('move') and not j['move']['ok'] else ''})")
    chk(stake_of(hk, cold, NETUID) >= units9(keep), "the wallet keeps what it asked to keep")


def units9(x: str) -> int:
    return int(round(float(x) * RAO))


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
        key = TR.load_key(None)
        chk(key.address == k["treasury"].address, f"the treasury key {key.address} is the escrow's treasury")
        f1()
        f2(k)
        f3(key)
        f4(k)
        f5(key, k)
        f6(key)
        f7(k)
        f8(k)
        ok = all(c["ok"] for c in results["checks"])
        section("STEP 11h PASS" if ok else "STEP 11h FAIL")
    except CheckFailed as e:
        section(f"STEP 11h FAIL: {e}")
    finally:
        stop_feed.set()
        for n in list(T.procs):
            T.stop(n)
        results["deployment"] = dep
        (RUN / "step11h.json").write_text(json.dumps(results, indent=1, default=hx))
        say(f"  results: {RUN.relative_to(ROOT)}/step11h.json")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
