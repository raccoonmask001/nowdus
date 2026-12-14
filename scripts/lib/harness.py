"""Shared test-run helpers for the step scripts: checks, service processes, waits and unit conversions.

Each step script sets RUN (its run folder) before starting processes, and fills `dep` and `results`.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "services"))

from bittensor.evm.addresses import h160_to_ss58  # noqa: E402
from common import USDC, gateway_url, http  # noqa: E402
from eth_utils import keccak  # noqa: E402
from nowdus import (  # noqa: E402,F401
    ALPHA,
    BASE,
    BT,
    NEURON,
    BASE_RPC,
    CHAIN_CONFIG,
    OUTSIDE,
    RAO,
    ROOT,
    TAO_USD_PRICE,
    CheckFailed,
    btcli,
    check,
    eth_call,
    say,
)

NETUID = int(sys.argv[1]) if len(sys.argv) > 1 else 2
RUN: Path = ROOT / "runs"
PY = str(ROOT / ".venv" / "bin" / "python")
ANVIL = str(ROOT / ".tools" / "foundry" / "anvil")

results: dict = {"netuid": NETUID, "checks": [], "flows": {}, "txs": {}}
procs: dict[str, subprocess.Popen] = {}
dep: dict = {}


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


def port_open(chain: str = "base") -> bool:
    try:
        OUTSIDE[chain].rpc("eth_chainId", [])
        return True
    except Exception:
        return False


def usdc_of(addr: str) -> int:
    return BASE.call(dep["usdc"], "balanceOf(address)", (addr,), ("uint256",))


def base_now() -> int:
    return int(BASE.rpc_result("eth_getBlockByNumber", ["latest", False])["timestamp"], 16)


def usdc_to_rao(usdc: int) -> int:
    return usdc * RAO * RAO // (USDC * TAO_USD_PRICE)


def rao_to_usdc(rao: int) -> int:
    return rao * TAO_USD_PRICE * USDC // (RAO * RAO)


def usdc_for_alpha(alpha: int) -> int:
    """What `alpha` rao of alpha is worth in USDC base units at the pool's spot price."""
    spot = eth_call(ALPHA, "getAlphaPrice(uint16)", (NETUID,), ("uint256",)) // RAO  # rao of TAO per alpha
    return rao_to_usdc(alpha * spot // RAO)


def alpha_for_usd(usd: int) -> int:
    """Alpha worth about `usd` dollars at the pool's spot price (the price moves a lot on a localnet),
    and never less than 5,000 rao: HashPayIn takes no lock under 1,000 rao."""
    spot = eth_call(ALPHA, "getAlphaPrice(uint16)", (NETUID,), ("uint256",)) // RAO  # rao of TAO per alpha
    return max(usdc_to_rao(usd * USDC) * RAO // spot, 5_000)


def ensure_miner(acct, name: str) -> int:
    """Registers a miner on our subnet from `acct`'s EVM key, once (fillers must be
    miners: services/identity.py). The test hotkey is a placeholder derived from the name; a real
    miner registers its own. Returns the UID."""
    import identity
    uid = identity.uid_of(acct.address)
    if uid is None:
        hotkey = keccak(text=f"nowdus test miner hotkey {name}")
        rc = BT.tx(acct, NEURON, "burnedRegister(uint16,bytes32)", (identity.NETUID, hotkey))
        uid = identity.uid_of(acct.address)
        check(rc["status_ok"] and uid is not None, f"{name} registered as a miner on subnet {identity.NETUID}")
    say(f"  {name}: miner UID {uid} on subnet {identity.NETUID}")
    return uid


def fund_bt(acct, tao: float) -> None:
    btcli("tx", "transfer", "--dest", h160_to_ss58(acct.address), "--amount-tao", str(tao), "-w", "alice", "-y")


def get_order(oid: str) -> dict:
    return http("GET", gateway_url(f"/orders/{oid}"))[1]


def wait_order(oid: str, statuses: set[str], timeout: float = 180) -> dict:
    end = time.time() + timeout
    o: dict = {"status": "unknown", "history": []}
    while time.time() < end:
        o = get_order(oid)
        if o["status"] in statuses:
            return o
        time.sleep(0.3)
    raise CheckFailed(f"order {oid} stuck in {o['status']}: {json.dumps(o['history'])[-600:]}")
