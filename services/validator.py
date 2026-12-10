"""Validator of our subnet: scores the fillers from the chains each round and sets weights.

Each round it scores the trades whose Bittensor lock is in the last `window_blocks` blocks
(scoring.py; a filler is any miner of our subnet whose EVM key filled), and sets each miner UID's
weight to its share of the scores. The window ends at the last multiple of `round_blocks`, so
validators that score in the same round set the same weights; one that scores in the next round
sees the trades of one more round, and they agree again once trading pauses or the next round
ends. Use the subnet's weights rate limit for `round_blocks` (100 by default).

With no scored trade in the window, idle "owner" (the default) puts the weight on the subnet
owner's UID, so miners are not paid for nothing; idle "skip" sets nothing that round.

The weights are signed by the validator's hotkey (config validator.wallet and validator.hotkey,
a Bittensor wallet). The SDK picks plain or commit-reveal weights from the subnet's settings and
checks registration and the rate limit; a refused round is logged and tried again next round.
It reads only the chains: no gateway and no other key. Each round's result goes to
runs/{name}-state.json.

Usage: validator.py [--name NAME] [--wallet W --hotkey H] [--once] [--every S] [--window BLOCKS]
"""

from __future__ import annotations

import argparse
import json
import time
import traceback

import identity
import scoring
from common import CONFIG, STATE_DIR, log

from nowdus import BT, WALLETS, WS

VAL = {"wallet": "validator", "hotkey": "default", "every_s": 30, "window_blocks": 7200, "round_blocks": 100,
       "idle": "owner", **CONFIG.get("validator", {})}
NETUID = identity.NETUID


def chain():
    import bittensor as bt
    return bt.Subtensor(WS)


def owner_uid(s) -> int | None:
    hk = s.query(("SubtensorModule", "SubnetOwnerHotkey"), [NETUID])
    uid = s.query(("SubtensorModule", "Uids"), [NETUID, str(hk)])
    return None if uid is None else int(str(uid))


def round_end(block: int) -> int:
    """The last block of the last finished round at `block`."""
    return block - block % VAL["round_blocks"]


def round_weights(window: int) -> dict:
    """This round's scores and weights: {uid: weight}, the window, and what was scored."""
    s = chain()
    head = BT.block_number()
    to = round_end(head)
    r = scoring.score(None, bt_to=to, bt_from=max(0, to - window))
    scores: dict[int, float] = {}
    for e in r["weights"].values():
        if e.get("uid") is not None and e["score"] > 0:
            scores[e["uid"]] = scores.get(e["uid"], 0.0) + e["score"]
    total = sum(scores.values())
    weights = {uid: sc / total for uid, sc in scores.items()} if total else {}
    idle = None
    if not weights and VAL["idle"] == "owner":
        idle = owner_uid(s)
        if idle is not None:
            weights = {idle: 1.0}
    return {"head": head, "from": max(0, to - window), "to": to, "round_blocks": VAL["round_blocks"], "fills": len(r["fills"]),
            "scored": sum(1 for f in r["fills"] if f["score"] > 0), "scores": scores, "weights": weights,
            "idle_to_owner": idle is not None,
            "miners": {e["name"]: {"uid": e.get("uid"), "score": e["score"], "fills": e["fills"], "usd": e["usd"]}
                       for e in r["weights"].values()}}


def set_weights(weights: dict[int, float]) -> dict:
    import bittensor as bt
    wallet = bt.Wallet(VAL["wallet"], VAL["hotkey"], path=str(WALLETS))  # signs with the hotkey
    res = bt.set_weights(NETUID, weights, wallet=wallet, network=WS)
    return {"ok": res.success, "block_hash": res.block_hash, "extrinsic": res.extrinsic_id, "message": res.message}


def run_round(name: str, window: int) -> dict:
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
    log(name, f"blocks {st['from']}-{st['to']}: {st['scored']} of {st['fills']} trades scored; weights {w}"
              f"{' (idle: to the owner)' if st['idle_to_owner'] else ''}; "
              f"{'set' if st['set']['ok'] else 'not set: ' + st['set']['message']}")
    return st


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--name", default="validator")
    ap.add_argument("--wallet", default=VAL["wallet"])
    ap.add_argument("--hotkey", default=VAL["hotkey"])
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--every", type=float, default=VAL["every_s"])
    ap.add_argument("--window", type=int, default=VAL["window_blocks"])
    a = ap.parse_args()
    VAL.update(wallet=a.wallet, hotkey=a.hotkey)
    log(a.name, f"subnet {NETUID}, wallet {VAL['wallet']}/{VAL['hotkey']}, window {a.window} blocks, "
                f"every {a.every}s, idle {VAL['idle']}")
    while True:
        try:
            run_round(a.name, a.window)
        except Exception as e:
            log(a.name, f"round failed: {e}\n{traceback.format_exc()}")
        if a.once:
            return
        time.sleep(a.every)


if __name__ == "__main__":
    main()
