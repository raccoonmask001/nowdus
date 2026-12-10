"""Coins for a wallet on the local website stack (scripts/stack.py): each outside chain's coins and
gas, TAO on Bittensor (on the account its EVM address maps to) and some alpha on our subnet to sell.
Local test coins only.

Usage: fund.py 0xADDRESS [--usd 1000] [--tao 20] [--alpha 0.05]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.environ["NOWDUS_CONFIG"] = str(ROOT / "config" / "stack.json")
sys.path.insert(0, str(ROOT / "scripts" / "lib"))
sys.path.insert(0, str(ROOT / "services"))

import hashlock as H  # noqa: E402
import identity  # noqa: E402

from bittensor.evm.addresses import h160_to_ss58  # noqa: E402
from eth_utils import to_checksum_address  # noqa: E402
from nowdus import BT, CHAIN_CONFIG, OUTSIDE, RAO, STAKING, btcli, evm_key, mapped_account, pub, stake_of  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("address")
    ap.add_argument("--usd", type=float, default=1000, help="of each coin on each chain")
    ap.add_argument("--tao", type=float, default=20)
    ap.add_argument("--alpha", type=float, default=0.05, help="alpha on our subnet, staked on the validator's hotkey")
    a = ap.parse_args()
    addr = to_checksum_address(a.address)
    dep = H.deployment()
    deployer = evm_key("stack-deployer")
    for name, c in CHAIN_CONFIG.items():
        ev = OUTSIDE[name]
        have = int(ev.rpc_result("eth_getBalance", [addr, "latest"]), 16)
        ev.rpc_result("anvil_setBalance", [addr, hex(max(have, 10 * 10**18))])
        for sym, decimals in c["tokens"].items():
            ev.tx(deployer, dep["chains"][name]["tokens"][sym], "mint(address,uint256)", (addr, round(a.usd * 10**decimals)))
        print(f"{name}: 10 {c['native']} for gas, {a.usd:g} of {', '.join(c['tokens'])}")
    ss58 = h160_to_ss58(addr)
    if a.tao:
        btcli("tx", "transfer", "--dest", ss58, "--amount-tao", str(a.tao), "-w", "alice", "-y")
        print(f"bittensor: {a.tao:g} TAO on {ss58} (this address's account)")
    if a.alpha:
        hk = pub(json.loads((ROOT / "runs" / "subnet.json").read_text())["validator_hotkey"])
        seller, netuid = evm_key("stack-seller"), identity.NETUID
        rc = BT.tx(seller, STAKING, "transferStake(bytes32,bytes32,uint256,uint256,uint256)",
                   (mapped_account(addr), hk, netuid, netuid, round(a.alpha * RAO)))
        if not rc["status_ok"]:
            raise SystemExit("moving alpha failed: does stack-seller still hold enough? (restart scripts/stack.py)")
        held = stake_of(hk, mapped_account(addr), netuid)
        print(f"bittensor: {held / RAO:.6f} alpha on subnet {netuid}, staked on hotkey 0x{hk.hex()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
