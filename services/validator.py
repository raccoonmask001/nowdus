"""Validator of our subnet: scores the fillers from the chains once per epoch and sets weights.

Once each epoch of our subnet ends, it scores the trades whose Bittensor lock is in that epoch
(scoring.py; a filler is any miner of our subnet whose EVM key filled), and sets each miner UID's
weight to its share of the scores. The epoch is read from the chain (the block of the subnet's
last epoch, and its tempo), so every validator scores the same blocks and sets the same weights,
whenever in the next epoch it runs. A miner is paid for what it filled in the epoch before.

With no scored trade in the epoch, idle "owner" (the default) puts the weight on the subnet
owner's UID: the chain burns miner incentive sent there, so miners are not paid for nothing (and
the subnet's emission share shrinks by the part burned, until miners fill again). Idle "skip"
sets nothing that epoch.

Miners earn at most `scoring.emission_per_scored_usd` (default 2) dollars of emission per scored
dollar, and the rest of the epoch's miner emission goes to the owner's UID, burned. Without this
cap, one small trade in a quiet epoch would take all of it, and the cheapest way to win would be
to buy Gamma from oneself rather than to serve customers. The epoch's miner emission is read at
its last block (the miner slot's pending alpha, at the pool's price and the chain's TAO/USD), so
every validator gets the same number.

The weights are signed by the validator's hotkey (config validator.wallet and validator.hotkey,
a Bittensor wallet). The SDK picks plain or commit-reveal weights from the subnet's settings and
checks registration and the rate limit; a refused round is logged and tried again next round.
It reads only the chains: no gateway and no other key. Each round's result goes to
runs/{name}-state.json.

Usage: validator.py [--name NAME] [--wallet W --hotkey H] [--once] [--every S] [--epoch-end BLOCK]
                    [--emission-per-scored-usd X]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import time
import traceback

import identity
import prices
import scoring
from common import CONFIG, STATE_DIR, log

from chain import BT, RAO, WALLETS, WS, pool_at, storage

VAL = {"wallet": "validator", "hotkey": "default", "every_s": 12, "idle": "owner", **CONFIG.get("validator", {})}
NETUID = identity.NETUID
EMISSION_PER_USD = CONFIG.get("scoring", {}).get("emission_per_scored_usd", 2.0)


def chain():
    """An SDK connection, for callers that want one; this module reads the chain over HTTP."""
    import bittensor as bt
    return bt.Subtensor(WS)


# The reads below go over HTTP (chain.storage), not the SDK: a public node rate-limits websocket
# connections, and each new SDK connection downloads the chain's metadata. The `s` arguments are
# kept for callers that pass an SDK connection; they are not used.
def _nk() -> bytes:
    return NETUID.to_bytes(2, "little")  # NetUid-keyed maps hash with Identity


def owner_uid(s=None) -> int | None:
    hk = storage("SubtensorModule", "SubnetOwnerHotkey", _nk())
    if not hk:
        return None
    uid = storage("SubtensorModule", "Uids", _nk() + hashlib.blake2b(hk, digest_size=16).digest() + hk)
    return None if uid is None else int.from_bytes(uid, "little")


def last_epoch(s=None) -> int:
    """The block at which our subnet's last epoch ran."""
    return int.from_bytes(storage("SubtensorModule", "LastMechansimStepBlock", _nk()) or bytes(8), "little")


def tempo(s=None) -> int:
    return int.from_bytes(storage("SubtensorModule", "Tempo", _nk()) or bytes(2), "little")


def prev_epoch(end: int) -> int:
    """The block at which the epoch before the one at block `end` ran, as the chain recorded it.
    Read, not computed: chains space epochs tempo or tempo + 1 blocks apart."""
    return int.from_bytes(storage("SubtensorModule", "LastMechansimStepBlock", _nk(), block=end - 1) or bytes(8),
                          "little")


def epoch_window(s=None, end: int | None = None) -> tuple[int, int]:
    """The blocks of the epoch that ended at block `end` (default: the last one), which must be a
    block an epoch ran at: from the block of the epoch before it to the block before `end`. An
    epoch runs as its block starts, so a trade in that block belongs to the next epoch, and no
    block is in two windows."""
    end = last_epoch() if end is None else end
    return prev_epoch(end), max(0, end - 1)


def epochs_since(block: int) -> list[int]:
    """The blocks at which our subnet's epochs ran after `block`, newest first."""
    out, e = [], last_epoch()
    while e > block:
        out.append(e)
        e = prev_epoch(e)
    return out


def miner_emission_usd(block: int) -> float:
    """What our subnet's miners are paid for the epoch whose last block is `block`, in USD: the
    miner slot's alpha pending then (the chain pays it out at the next block), at the pool's price
    and the chain's TAO/USD at that block."""
    alpha = int.from_bytes(storage("SubtensorModule", "PendingServerEmission", _nk(), block=block) or bytes(8), "little")
    pool = pool_at(NETUID, block)
    tao = alpha * pool["tao_in"] / pool["alpha_in"] if pool["alpha_in"] else 0.0
    return tao / RAO * prices.tao_usd(block, fresh=False) / 1e9


def round_weights(window: tuple[int, int] | None = None) -> dict:
    """The scores and weights for a window of blocks (default: the last finished epoch): {uid:
    weight}, the window, and what was scored."""
    head = BT.block_number()
    lo, to = window or epoch_window()
    r = scoring.score(None, bt_to=to, bt_from=lo)
    scores: dict[int, float] = {}
    for e in r["weights"].values():
        if e.get("uid") is not None and e["score"] > 0:
            scores[e["uid"]] = scores.get(e["uid"], 0.0) + e["score"]
    total = sum(scores.values())
    weights = {uid: sc / total for uid, sc in scores.items()} if total else {}
    idle, emission, paid = None, None, 1.0
    if weights:  # the scores earn at most EMISSION_PER_USD per scored dollar; the rest is burned
        emission = miner_emission_usd(to)
        paid = min(1.0, EMISSION_PER_USD * total / emission) if emission > 0 else 1.0
        owner = owner_uid() if paid < 1.0 else None
        if owner is not None:
            weights = {uid: w * paid for uid, w in weights.items()}
            weights[owner] = weights.get(owner, 0.0) + 1.0 - paid
        else:
            paid = 1.0  # no owner UID to burn through
    elif VAL["idle"] == "owner":
        idle = owner_uid()
        if idle is not None:
            weights = {idle: 1.0}
    return {"head": head, "from": lo, "to": to, "fills": len(r["fills"]),
            "scored": sum(1 for f in r["fills"] if f["score"] > 0), "scores": scores, "weights": weights,
            "idle_to_owner": idle is not None, "miner_emission_usd": emission, "paid_share": paid,
            "miners": {e["name"]: {"uid": e.get("uid"), "score": e["score"], "fills": e["fills"], "usd": e["usd"]}
                       for e in r["weights"].values()}}


def set_weights(weights: dict[int, float]) -> dict:
    import bittensor as bt
    wallet = bt.Wallet(VAL["wallet"], VAL["hotkey"], path=str(WALLETS))  # signs with the hotkey
    res = bt.set_weights(NETUID, weights, wallet=wallet, network=WS)
    return {"ok": res.success, "block_hash": res.block_hash, "extrinsic": res.extrinsic_id, "message": res.message}


def run_round(name: str, window: tuple[int, int] | None = None) -> dict:
    st = round_weights(window)
    if not st["weights"]:
        st["set"] = {"ok": False, "message": "nothing scored and idle is skip: no weights this round"}
    else:
        try:
            st["set"] = set_weights(st["weights"])
        except Exception as e:  # refused (rate limit, no permit yet, ...): tried again next round
            st["set"] = {"ok": False, "message": f"{type(e).__name__}: {e}"}
    st["t"] = time.time()
    path = STATE_DIR / f"{name}-state.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(st, indent=1))
    w = ", ".join(f"UID {u} {x:.4f}" for u, x in sorted(st["weights"].items())) or "none"
    note = " (idle: to the owner)" if st["idle_to_owner"] else \
        f" (miners earned {st['paid_share']:.1%} of the epoch; the rest is burned)" if st["paid_share"] < 1 else ""
    log(name, f"blocks {st['from']}-{st['to']}: {st['scored']} of {st['fills']} trades scored; weights {w}{note}; "
              f"{'set' if st['set']['ok'] else 'not set: ' + st['set']['message']}")
    return st


def main() -> None:
    global EMISSION_PER_USD
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--name", default="validator")
    ap.add_argument("--wallet", default=VAL["wallet"])
    ap.add_argument("--hotkey", default=VAL["hotkey"])
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--every", type=float, default=VAL["every_s"])
    ap.add_argument("--epoch-end", type=int, help="score the epoch that ended at this block (default: the last)")
    ap.add_argument("--emission-per-scored-usd", type=float, default=EMISSION_PER_USD,
                    help="the most emission, in USD, a scored dollar earns (default: scoring.emission_per_scored_usd)")
    a = ap.parse_args()
    EMISSION_PER_USD = a.emission_per_scored_usd
    VAL.update(wallet=a.wallet, hotkey=a.hotkey)
    log(a.name, f"subnet {NETUID}, wallet {VAL['wallet']}/{VAL['hotkey']}, one epoch at a time, "
                f"checking every {a.every}s, idle {VAL['idle']}")
    done = None  # the window whose weights are set
    while True:
        try:
            window = epoch_window(None, a.epoch_end)
            if window != done:
                st = run_round(a.name, window)
                if st["set"]["ok"] or not st["weights"]:
                    done = window  # a refused set (rate limit, no permit yet) is tried again
        except Exception as e:
            log(a.name, f"round failed: {e}\n{traceback.format_exc()}")
        if a.once:
            return
        time.sleep(a.every)


if __name__ == "__main__":
    main()
