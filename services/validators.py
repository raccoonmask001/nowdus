"""A subnet's validators, ranked by what a staker earns with them. Read-only.

Alpha is always stake a coldkey holds on a hotkey. A buyer of alpha who names no hotkey gets it
staked on the validator that pays its stakers the most now: the highest estimated yield among
hotkeys registered on the subnet with a validator permit that were paid alpha dividends in the
last epoch and hold at least MIN_SHARE of the subnet's validator stake (so a tiny one with a lucky
epoch does not lead). A subnet owner's hotkey often validates nothing and earns its stakers
nothing.

The yield is an estimate from one epoch: the alpha dividends its stakers were paid (the chain's
AlphaDividendsPerSubnet, after the validator's take) over the alpha staked on it, times the
epochs in a year, not compounded. Dividends paid to root (TAO) stakers are not counted.
"""

from __future__ import annotations

import threading
import time

import bittensor as bt
from bittensor.evm.addresses import ss58_to_pubkey

from chain import WS
from common import CONFIG

CFG = CONFIG.get("validators", {})
CACHE_S = CFG.get("cache_s", 600)
MIN_SHARE = CFG.get("min_share", 0.01)
SHOW = CFG.get("show", 12)
DEFAULT_TAKE = 0.18  # subtensor's default take for a hotkey that never set one
BLOCK_S = 12
YEAR_S = 365 * 24 * 3600

_lock = threading.Lock()
_cache: dict[int, tuple[float, list[dict]]] = {}
_takes: dict = {"t": 0.0, "map": {}}
_names: dict[str, str | None] = {}
_sub = None


def _chain():
    global _sub
    if _sub is None:
        _sub = bt.Subtensor(WS)
    return _sub


def _take_map(s) -> dict[str, float]:
    if time.time() - _takes["t"] > CACHE_S:
        _takes.update(t=time.time(), map={d.hotkey: float(d.take) for d in s.read("delegates")})
    return _takes["map"]


def _name(s, coldkey: str) -> str | None:
    if coldkey not in _names:
        try:
            ident = s.read("identity", coldkey_ss58=coldkey)
            _names[coldkey] = (ident or {}).get("name") or None
        except Exception:
            _names[coldkey] = None
    return _names[coldkey]


def _int(x) -> int:
    return int(x.value if hasattr(x, "value") else x or 0)


def rank(neurons: list[dict], divs: dict[str, int], takes: dict[str, float], tempo: int) -> list[dict]:
    """Validators that pay stakers, best yield first. neurons: hotkey, coldkey, uid,
    validator_permit, stake (alpha rao); divs: alpha rao paid to each hotkey's stakers last epoch."""
    vals = [n for n in neurons if n["validator_permit"] and n["stake"] > 0]
    total = sum(n["stake"] for n in vals)
    epochs = YEAR_S / (BLOCK_S * (tempo + 1))
    out = []
    for n in vals:
        d = divs.get(n["hotkey"], 0)
        if d <= 0 or n["stake"] < MIN_SHARE * total:
            continue
        out.append({"uid": n["uid"], "hotkey": n["hotkey"], "hotkey_hex": ss58_to_pubkey(n["hotkey"]), "coldkey": n["coldkey"],
                    "take": round(takes.get(n["hotkey"], DEFAULT_TAKE), 4), "stake": n["stake"] / 1e9,
                    "apy": round(d / n["stake"] * epochs, 4)})
    return sorted(out, key=lambda v: (-v["apy"], -v["stake"]))


def validators(netuid: int) -> list[dict]:
    """The subnet's validators by yield, best first, with names where their owners set one."""
    with _lock:
        hit = _cache.get(netuid)
        if hit and time.time() - hit[0] < CACHE_S:
            return hit[1]
        s = _chain()
        rows = [{"hotkey": n.hotkey, "coldkey": n.coldkey, "uid": n.uid, "validator_permit": n.raw["validator_permit"],
                 "stake": sum(int(a) for _, a in n.raw["stake"])} for n in s.read("neurons", netuid=netuid)]
        divs = {k: _int(v) for k, v in s.query_map(("SubtensorModule", "AlphaDividendsPerSubnet"), [netuid])}
        out = rank(rows, divs, _take_map(s), int(s.read("subnet", netuid=netuid).tempo))[:SHOW]
        for v in out:
            v["name"] = _name(s, v.pop("coldkey"))
        _cache[netuid] = (time.time(), out)
        return out


def best(netuid: int) -> dict | None:
    """The validator a buyer's alpha is staked on when it names no hotkey, or None if none pays
    its stakers (or the chain could not be read)."""
    try:
        v = validators(netuid)
    except Exception:
        return None
    return v[0] if v else None
