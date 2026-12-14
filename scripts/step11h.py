"""Step 11h: the treasury (services/treasury.py) and standing sales (agent.py autosell).

  F1  trades: a 4,900 USD Gamma buy on the service subnet, an alpha buy on the subnet without
      Gamma, and a TAO buy; each pays the fee into the escrow
  F2  collect: another key sends the escrow's fees on, and they reach only the treasury (its own
      key can stay offline)
  F3  buy and burn: all of the fees buy our subnet's alpha through nowdus itself, and the
      treasury burns it
  F4  a standing sale: `autosell --keep` sells the seller key's alpha above what it keeps; run
      again, it has nothing left worth selling
  F5  a standing sale from a native wallet: `autosell --from-wallet` moves the wallet's alpha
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
import step3h as S3H  # noqa: E402
import treasury as TR  # noqa: E402
from common import CONFIG, USDC, gateway_url, http, hx  # noqa: E402
from nowdus import (BASE, EVM_KEYS, OUTSIDE, RAO, ROOT, CheckFailed, ensure_hotkey, feed_price, fresh_gamma_hotkey,  # noqa: E402
                    mapped_account, pub, say, section, ss58_of, stake_of)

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
    TR.TREASURY.update(min_buy_usd=1.0)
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
    T.start("filler-a", PY, "services/hl_filler.py", "--name", "filler-a", "--spread-bps", "20")
    time.sleep(2)
    chk(T.procs["filler-a"].poll() is None, "filler-a running")
    return k


def escrow_fees() -> int:
    return BASE.call(dep["escrow"], "fees(address)", (dep["usdc"],), ("uint256",))


def f1(k: dict) -> dict:
    section("F1 trades that pay the fee")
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
    bps = CONFIG["escrow"]["fee_bps"]
    chk(fee == (5_050 * USDC) * bps // 10_000,
        f"the escrow holds {fee / USDC:.4f} USDC of fees ({bps / 100:.2f}% of 5,050)")
    results["flows"]["trades"] = {n: {kk: r.get(kk) for kk in ("order", "status", "delivered")} for n, r in trades.items()}
    return trades


def f2(k: dict, key) -> int:
    section("F2 collect: another key sends the fees on; only the treasury gets them")
    fee = escrow_fees()
    other = k["outsider"]
    before, other0 = T.usdc_of(key.address), T.usdc_of(other.address)
    r = TR.collect(other)
    results["treasury"]["collect"] = r
    got = T.usdc_of(key.address) - before
    chk(got == fee and escrow_fees() == 0 and T.usdc_of(other.address) == other0,
        f"the outsider sent them; the treasury got {got / USDC:.2f} USDC, the outsider nothing, and the escrow keeps none")
    return got


def f3(key, fees: float) -> None:
    section("F3 buy and burn: all of the fees buy our subnet's alpha, then the treasury burns it")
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
    chk(sum(x["usd"] for x in b) >= fees - 0.01 and left < 0.1,
        f"it spent all {fees:.2f} USD of fees; {left:.4f} USD left")


def f4(k: dict) -> None:
    section("F4 a standing sale: autosell sells the alpha above what the key keeps")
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
    # no_quote_at_limit: the emission since can be worth more than the fillers hold at a localnet's alpha price
    chk(code == 0 and j.get("status") in ("nothing_to_sell", "below_min_usd", "claimed", "no_quote_at_limit")
        and left >= units9(keep),
        f"again: {j.get('status')}, selling only the emission since ({j.get('sold', 0)} alpha); the key still holds "
        f"{left / RAO:.9f}, at least the {keep} it keeps")


def f5(k: dict) -> None:
    section("F5 a standing sale from a native wallet: autosell --from-wallet")
    hk = k["seller_hk"]
    cold = pub(k["seller_coldkey"])
    native = stake_of(hk, cold, NETUID)
    sell = min(T.alpha_for_usd(100), native // 2)
    keep = f"{(native - sell) / RAO:.9f}"
    usdc0 = T.usdc_of(k["seller_evm"].address)
    code, j = agent("seller_evm", "autosell", "--netuid", str(NETUID), "--stake-hotkey", hx(hk), "--keep", keep,
                    "--max", f"{sell / RAO:.9f}",  # not the emission since: a localnet's alpha is dear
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
        f1(k)
        fees = f2(k, key) / USDC
        f3(key, fees)
        f4(k)
        f5(k)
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
