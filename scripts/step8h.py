"""Step 8h: our subnet's miners and validators, end to end on the local chains.

  V1  a filler registers itself: filler-c starts with --register and its own hotkey, gets a
      miner UID on our subnet from its EVM key, and quotes once it has one
  V2  trades, all in one epoch of our subnet: Gamma pay-ins through the gateway on the service
      subnet: filler-a wins the first, filler-c (a better price) the next two; part of the first
      buyer's Gamma is spent at the service, which changes no score
  V3  once that epoch ends, two validators, the validator wallet's hotkey and the subnet owner's,
      score it (services/validator.py --once): each miner UID's weight is its share of the
      scores, the same at both; both rows are revealed on chain (commit-reveal) and read back.
      The local pools price alpha at thousands of TAO, so the emission cap would burn nearly all
      of it here: these validators run with the cap off, and the cap is checked on the same
      epoch without setting it (each scored dollar earns at most 2 dollars; the owner's UID gets
      the rest)
  V4  after an epoch, filler-a's and filler-c's UIDs earn incentive in proportion to the weights
  V5  idle: an epoch with no trade puts the weight on the subnet owner's UID; both validators set
      it, and the chain burns the miners' incentive (MinerBurned 1, RecycleOrBurn Burn)

Run after step0.sh (which runs subnet_setup.py). Usage: step8h.py [netuid]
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

import bittensor as bt  # noqa: E402
import harness as T  # noqa: E402
import hl_client as C  # noqa: E402
import identity  # noqa: E402
import step3h as S3H  # noqa: E402
from common import STATE_DIR, USDC, gateway_url, http, hx  # noqa: E402
from nowdus import (fresh_gamma_hotkey, BT, CHAIN_CONFIG, OUTSIDE, RAO, ROOT, WS, CheckFailed, btcli, ensure_hotkey, ensure_wallet,  # noqa: E402
                    evm_key, feed_price, gamma_deposit, mapped_account, pub, say, section, ss58_of)

NETUID = T.NETUID  # the service subnet the customers buy Gamma on
OURS = identity.NETUID  # our subnet: fillers are its miners
STAMP = time.strftime("%Y%m%d-%H%M%S")
RUN = ROOT / "runs" / f"step8h-{STAMP}"
PY = T.PY
DONE = {"settled", "refunded", "no_counter_lock", "bad_counter_lock", "bad_lock", "expired", "unfilled"}
SUBNET = json.loads(identity.SUBNET_FILE.read_text()) if identity.SUBNET_FILE.exists() else {}
VALIDATORS = {"validator": ("validator", "default"), "validator-owner": ("nowdus", "default")}

results = T.results
results.update(step="8h", our_netuid=OURS, flows={}, txs={}, validators={})
dep = T.dep


def chk(ok: bool, what: str) -> None:
    T.chk(ok, what)


def chain():
    return bt.Subtensor(WS)


def uid_of_hotkey(s, ss58: str):
    u = s.query(("SubtensorModule", "Uids"), [OURS, ss58])
    return None if u is None else int(str(u))


def weight_rows(s) -> dict[int, dict[int, float]]:
    out = {}
    for uid, row in s.query_map(("SubtensorModule", "Weights"), [OURS]):
        pairs = [(int(str(t)), int(str(v))) for t, v in (row or [])]
        total = sum(v for _, v in pairs)
        out[int(str(uid))] = {t: v / total for t, v in pairs} if total else {}
    return out


def close(a: dict[int, float], b: dict[int, float], tol: float = 1e-3) -> bool:
    return set(a) == set(b) and all(abs(a[u] - b[u]) <= tol for u in a)


def epoch_s() -> float:
    """About how long an epoch of our subnet takes, in seconds, with room to spare."""
    tempo = int(str(chain().query(("SubtensorModule", "Tempo"), [OURS])))
    return (tempo + 1) * 0.6


def buy(k: dict, usd: int, cold: bytes, hk: bytes) -> tuple[dict, dict]:
    rec = C.buy(k["buyer3"], NETUID, usd * USDC, cold, hk)
    return rec, T.wait_order(rec["order"], DONE, 180)


# ---------- setup ----------

def setup() -> dict:
    S3H.RUN = RUN
    k = S3H.setup()  # an anvil per chain, mock coins, HashEscrows, HashPayIn, filler-a's funds
    section("filler-c's funds; services")
    k["filler-c"] = evm_key("filler-c")
    for chain_name, c in CHAIN_CONFIG.items():
        OUTSIDE[chain_name].rpc_result("anvil_setBalance", [k["filler-c"].address, hex(100 * 10**18)])
        for sym, decimals in c["tokens"].items():
            OUTSIDE[chain_name].tx(k["base_deployer"], dep["chains"][chain_name]["tokens"][sym],
                                   "mint(address,uint256)", (k["filler-c"].address, 5_000 * 10**decimals))
    T.fund_bt(k["filler-c"], 30)
    k["uid_a"] = T.ensure_miner(k["filler-a"], "filler-a")
    T.start("hl-gateway", PY, "services/hl_gateway.py")
    T.start("keeper", PY, "services/keeper.py")
    T.wait_for("gateway", lambda: http("GET", gateway_url("/orders"))[0] == 200)
    T.start("filler-a", PY, "services/hl_filler.py", "--name", "filler-a", "--spread-bps", "-100")
    time.sleep(2)
    chk(T.procs["filler-a"].poll() is None, "filler-a running (spread -100 bps)")
    return k


# ---------- V1, V2 ----------

def v1_v2(k: dict) -> dict:
    cold = pub(ss58_of("buyer"))
    hks = {}
    for n in ("1", "2"):
        name = fresh_gamma_hotkey("buyer", f"v{n}")
        hks[n] = (name, pub(ensure_hotkey("buyer", name)))

    section("V2 a Gamma pay-in that filler-a wins (filler-c is not running yet)")
    import validator as V
    e0 = V.last_epoch(chain())
    T.wait_for("an epoch of our subnet to start, so the trades fit in one", lambda: V.last_epoch(chain()) > e0,
               epoch_s() * 1.5)
    k["epoch_start"] = V.last_epoch(chain())
    say(f"  an epoch of subnet {OURS} started at block {k['epoch_start']}")
    rec1, o1 = buy(k, 100, cold, hks["1"][1])
    chk(o1["status"] == "settled" and o1["award"]["by"] == "filler-a", f"T1 settled by filler-a ({o1['status']})")
    got1 = gamma_deposit(NETUID, hks["1"][1])["balance"]
    spend = got1 * 6 // 10
    btcli("gamma", "spend", "--netuid", str(NETUID), "--service-hotkey", ss58_of("owner", "default"),
          "--amount-gamma", f"{spend / RAO:.9f}", "-w", "buyer", "-H", hks["1"][0], "-y")
    say(f"  the buyer spent {spend / RAO:.4f} of T1's {got1 / RAO:.4f} Gamma at the service")

    section("V1 filler-c registers itself on our subnet, then quotes")
    ensure_wallet("miners")
    hk_c = ensure_hotkey("miners", "filler-c")
    before = identity.uid_of(k["filler-c"].address)
    T.start("filler-c", PY, "services/hl_filler.py", "--name", "filler-c", "--spread-bps", "-200",
            "--register", "--hotkey", "miners/filler-c")
    T.wait_for("filler-c's miner UID", lambda: identity.uid_of(k["filler-c"].address) is not None, 60)
    uid_c = identity.uid_of(k["filler-c"].address)
    s = chain()
    chk(uid_of_hotkey(s, hk_c) == uid_c, f"filler-c has UID {uid_c} on subnet {OURS} under its own hotkey "
        f"{hk_c} (" + ("registered just now)" if before is None else "registered in an earlier run)"))
    if before is None:
        T.wait_for("filler-c's registration log", lambda: "registered on subnet" in (RUN / "filler-c.log").read_text())
    k["uid_c"] = uid_c

    section("V2 two Gamma pay-ins that filler-c wins with its better price")
    rec2, o2 = buy(k, 60, cold, hks["2"][1])
    rec3, o3 = buy(k, 40, cold, hks["2"][1])
    for i, o in ((2, o2), (3, o3)):
        q = {x["filler"]: x.get("uid") for x in o["quotes"]}
        chk(o["status"] == "settled" and o["award"]["by"] == "filler-c" and q.get("filler-c") == uid_c,
            f"T{i} settled by filler-c, which quoted as UID {q.get('filler-c')} ({o['status']})")
    k["last_trade_block"] = BT.block_number()
    for i, (rec, o) in enumerate(((rec1, o1), (rec2, o2), (rec3, o3)), 1):
        results["last_trade_block"] = k["last_trade_block"]
        results["flows"][f"T{i}"] = {"order": o["id"], "status": o["status"], "by": o["award"]["by"],
                                     "usd": o["amount"] / USDC if "amount" in o else None, "hashlock": o.get("hashlock")}
    return {"uid_a": k["uid_a"], "uid_c": uid_c, "h1": o1["hashlock"], "spent1": spend / got1}


# ---------- V3, V4 ----------

def run_validator(name: str, wallet: str, hotkey: str, *extra: str) -> dict:
    # The cap off: local alpha is priced so high that the cap would leave the miners nothing to earn.
    p = subprocess.run([PY, "services/validator.py", "--name", name, "--wallet", wallet, "--hotkey", hotkey,
                        "--once", "--emission-per-scored-usd", "1e30", *extra], cwd=ROOT, capture_output=True,
                       text=True, timeout=300)
    (RUN / f"{name}.log").write_text(p.stdout + p.stderr)
    for line in p.stdout.splitlines():
        say(f"  {line}")
    return json.loads((STATE_DIR / f"{name}-state.json").read_text())


def v3_v4(k: dict, uids: dict) -> None:
    section("V3 two validators score the chains and set weights (commit-reveal)")
    s = chain()
    vuids = {n: uid_of_hotkey(s, ss58_of(w, h)) for n, (w, h) in VALIDATORS.items()}
    chk(all(u is not None for u in vuids.values()), f"both validators have UIDs on subnet {OURS}: {vuids}")
    import validator as V
    start, last = k["epoch_start"], k["last_trade_block"]  # every trade's Bittensor lock is in [start, last]
    T.wait_for("the epoch of the trades to end", lambda: V.last_epoch(chain()) > last, epoch_s() * 1.5)
    end = min(V.epochs_since(last))  # the first epoch after the last trade: the trades' epoch ends there
    lo, hi = V.epoch_window(chain(), end)
    chk(lo <= start and last <= hi, f"every trade is in the epoch of blocks {lo}-{hi} (trades in blocks {start}-{last})")
    states = {}
    for n, (w, h) in VALIDATORS.items():
        for _ in range(12):  # a validator that set weights moments ago waits out the rate limit
            st = run_validator(n, w, h, "--epoch-end", str(end))
            if st["set"]["ok"] or "rate" not in st["set"]["message"].lower():
                break
            time.sleep(10)
        states[n] = st
        results["validators"][n] = st
    a, c = uids["uid_a"], uids["uid_c"]
    for n, st in states.items():
        w = {int(u): x for u, x in st["weights"].items()}
        chk(st["set"]["ok"], f"{n} set its weights ({st['set']['message']})")
        chk(set(w) == {a, c} and all(x > 0 for x in w.values()) and abs(sum(w.values()) - 1) < 1e-9,
            f"{n}: weights on filler-a's UID {a} and filler-c's UID {c} only: "
            + ", ".join(f"UID {u} {x:.4f}" for u, x in sorted(w.items())))
        sc = {int(u): x for u, x in st["scores"].items()}
        chk(close(w, {u: sc[u] / sum(sc.values()) for u in sc}, 1e-12), f"{n}: each weight is the UID's share of the scores")
    wv = {int(u): x for u, x in states["validator"]["weights"].items()}
    wo = {int(u): x for u, x in states["validator-owner"]["weights"].items()}
    chk(close(wv, wo, 1e-9) and states["validator"]["to"] == states["validator-owner"]["to"] == hi,
        f"both validators set the same weights (same chains, same epoch: blocks {lo}-{hi})")
    # The cap, on the same epoch: each scored dollar earns at most 2 dollars; the owner's UID gets the rest.
    V.EMISSION_PER_USD = 2.0
    capped, owner = V.round_weights((lo, hi)), V.owner_uid()
    total, emission = sum(capped["scores"].values()), V.miner_emission_usd(hi)
    paid = min(1.0, 2.0 * total / emission) if emission > 0 else 1.0
    cw = {int(u): x for u, x in capped["weights"].items()}
    want = {u: x * paid for u, x in wv.items()}
    if paid < 1:
        want[owner] = want.get(owner, 0.0) + 1 - paid
    chk(abs(capped["paid_share"] - paid) < 1e-12 and close(cw, want, 1e-9),
        f"with the cap, the scores ({total:.4f} USD) earn {paid:.3g} of the epoch's miner emission "
        f"({emission:,.2f} USD at the local pool's price): miners keep their shares of that, and the owner's "
        f"UID {owner} gets {1 - paid:.6f}, burned")
    # The weights again, by hand from each fill's parts: size x improvement (up to the cap) x speed.
    import scoring
    r = scoring.score(None, bt_to=states["validator"]["to"], bt_from=states["validator"]["from"])
    cap = scoring.SCORING["improvement_cap"]
    miners, by = identity.miners(), {}
    for f in r["fills"]:
        uid = miners.get(mapped_account(f["filler"]))
        part = f["usd"] * min(max(f["improvement_pct"] / 100, 0), cap) * f["speed"] if f["fee_paid"] else 0.0
        by[uid] = by.get(uid, 0.0) + part
        say(f"  fill {f['hashlock'][:10]}: UID {uid} {f['usd']:.2f} USD, {f['improvement_pct']:+.3f}% vs the pool, "
            f"speed {f['speed']:.3f}")
    chk(close({u: x / sum(by.values()) for u, x in by.items()}, wv, 1e-3),
        "the weights are size x improvement (up to 0.15%) x speed, summed per UID and normalized")
    f1 = next(f for f in r["fills"] if f["hashlock"] == uids["h1"])
    chk(f1["score"] > 0 and f1["counted_pct"] == round(100 * cap, 4),
        f"T1 counts in full ({f1['counted_pct']:.3f}% of its {f1['improvement_pct']:+.3f}%), whether or not its "
        f"Gamma is spent: the buyer spent {uids['spent1']:.0%} of it")

    def revealed() -> bool:
        rows = weight_rows(chain())
        return all(close(rows.get(u, {}), wv) for u in vuids.values())
    T.wait_for("both weight rows revealed on chain", revealed, epoch_s() * 3)
    rows = weight_rows(chain())
    chk(True, "on chain: " + "; ".join(f"validator UID {u} -> " + ", ".join(f"UID {t} {x:.4f}" for t, x in
                                                                              sorted(rows[u].items())) for u in vuids.values()))

    section("V4 after an epoch, the miners earn incentive in proportion to the weights")

    def incentive() -> list[int]:
        return [int(str(x)) for x in chain().query(("SubtensorModule", "Incentive"), [OURS])]

    def earning() -> bool:
        inc = incentive()
        return len(inc) > max(a, c) and inc[a] > 0 and inc[c] > 0
    T.wait_for("incentive on both miner UIDs", earning, epoch_s() * 3)
    inc = incentive()
    share = inc[c] / (inc[a] + inc[c])
    results["incentive"] = {"vector": inc, "share_c": share, "weight_c": wv[c]}
    chk(abs(share - wv[c]) < 0.02, f"filler-c's share of the miners' incentive {share:.4f} ~ its weight {wv[c]:.4f} "
        f"(incentive {inc})")


# ---------- V5 ----------

def v5_idle() -> None:
    section("V5 idle: an epoch with no trade puts the weight on the subnet owner's UID; the chain burns it")
    import validator as V
    s = chain()
    owner = V.owner_uid(s)
    since = results["last_trade_block"]
    T.wait_for("an epoch with no trade", lambda: V.epoch_window(chain())[0] > since, epoch_s() * 2)
    states = {}
    for n, (w, h) in VALIDATORS.items():
        for _ in range(12):
            st = run_validator(n, w, h)
            if st["set"]["ok"] or "rate" not in st["set"]["message"].lower():
                break
            time.sleep(10)
        states[n] = st
        results["validators"][f"{n}-idle"] = st
        chk(st["fills"] == 0 and st["idle_to_owner"] and {int(u): x for u, x in st["weights"].items()} == {owner: 1.0}
            and st["set"]["ok"], f"{n}: no trade in blocks {st['from']}-{st['to']} (after block {since}), so all the "
            f"weight goes to the owner's UID {owner}; set ({st['set']['message']})")
    vuids = [uid_of_hotkey(s, ss58_of(w, h)) for w, h in VALIDATORS.values()]
    T.wait_for("the owner's rows revealed on chain", lambda: all(weight_rows(chain()).get(u) == {owner: 1.0} for u in vuids),
               epoch_s() * 3)

    def burned() -> float:
        return int(chain().query(("SubtensorModule", "MinerBurned"), [OURS])["bits"]) / 2**32
    T.wait_for("an epoch that pays the miners by these weights", lambda: burned() > 0.99, epoch_s() * 3)
    policy = chain().query(("SubtensorModule", "RecycleOrBurn"), [OURS])
    inc = [int(str(x)) for x in chain().query(("SubtensorModule", "Incentive"), [OURS])]
    chk(burned() > 0.99 and str(policy) == "Burn" and inc[owner] > 0 and sum(inc) == inc[owner],
        f"the chain withheld {burned():.0%} of the miners' incentive, all of it on the owner's UID {owner}, and burned "
        f"it (RecycleOrBurn {policy}); the subnet's emission share shrinks by that part until miners fill again")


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
        say(f"our subnet {OURS}; the service subnet {NETUID}")
        k = setup()
        threading.Thread(target=feeder, daemon=True).start()
        uids = v1_v2(k)
        v3_v4(k, uids)
        v5_idle()
        ok = all(c["ok"] for c in results["checks"])
        section("STEP 8h PASS" if ok else "STEP 8h FAIL")
    except CheckFailed as e:
        section(f"STEP 8h FAIL: {e}")
    finally:
        stop_feed.set()
        for n in list(T.procs):
            T.stop(n)
        results["deployment"] = dep
        (RUN / "step8h.json").write_text(json.dumps(results, indent=1, default=hx))
        say(f"  results: {RUN.relative_to(ROOT)}/step8h.json")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
