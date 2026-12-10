"""Coins for a wallet on the local website stack (scripts/stack.py): each outside chain's coins and
gas, TAO on Bittensor (on the account its EVM address maps to) and some alpha to sell.
Local test coins only.

Usage: fund.py 0xADDRESS [--usd 1000] [--tao 20] [--alpha 0.05]
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.environ["NOWDUS_CONFIG"] = str(ROOT / "config" / "stack.json")
sys.path.insert(0, str(ROOT / "scripts" / "lib"))
sys.path.insert(0, str(ROOT / "services"))

import hashlock as H  # noqa: E402

from bittensor.evm.addresses import h160_to_ss58  # noqa: E402
from eth_utils import to_checksum_address  # noqa: E402
from nowdus import BT, CHAIN_CONFIG, OUTSIDE, RAO, STAKING, btcli, evm_key, mapped_account, stake_of  # noqa: E402


def fund(address: str, usd: float = 1000, tao: float = 20, alpha: float = 0.05) -> list[str]:
    """Gives `address` the coins; returns what it gave, one line per chain."""
    addr = to_checksum_address(address)
    dep = H.deployment()
    deployer = evm_key("stack-deployer")
    done = []
    for name, c in CHAIN_CONFIG.items():
        ev = OUTSIDE[name]
        have = int(ev.rpc_result("eth_getBalance", [addr, "latest"]), 16)
        ev.rpc_result("anvil_setBalance", [addr, hex(max(have, 10 * 10**18))])
        for sym, decimals in c["tokens"].items():
            ev.tx(deployer, dep["chains"][name]["tokens"][sym], "mint(address,uint256)", (addr, round(usd * 10**decimals)))
        done.append(f"{name}: 10 {c['native']} for gas, {usd:g} of {', '.join(c['tokens'])}")
    ss58 = h160_to_ss58(addr)
    if tao:
        btcli("tx", "transfer", "--dest", ss58, "--amount-tao", str(tao), "-w", "alice", "-y")
        done.append(f"bittensor: {tao:g} TAO on {ss58} (this address's account)")
    if alpha:
        hk, netuid = bytes.fromhex(dep["seller_hotkey"][2:]), dep["netuid"]
        rc = BT.tx(evm_key("stack-seller"), STAKING, "transferStake(bytes32,bytes32,uint256,uint256,uint256)",
                   (mapped_account(addr), hk, netuid, netuid, round(alpha * RAO)))
        if not rc["status_ok"]:
            raise RuntimeError("moving alpha failed: does stack-seller still hold enough? (restart scripts/stack.py)")
        held = stake_of(hk, mapped_account(addr), netuid)
        done.append(f"bittensor: {held / RAO:.6f} alpha on subnet {netuid}, staked on hotkey 0x{hk.hex()}")
    return done


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("address")
    ap.add_argument("--usd", type=float, default=1000, help="of each coin on each chain")
    ap.add_argument("--tao", type=float, default=20)
    ap.add_argument("--alpha", type=float, default=0.05, help="alpha on the stack's trade subnet")
    a = ap.parse_args()
    print("\n".join(fund(a.address, a.usd, a.tao, a.alpha)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
