"""Our own subnet on the local chain: the Clearing Subnet. Its miners are the fillers (they
register from their EVM keys: services/identity.py) and its validators score them from the chains
and set weights (services/validator.py).

Registers and starts the subnet (wallet "nowdus"), sets its tempo, and registers and stakes a
validator (hotkey "default" of wallet "validator", from EVM key "validator"), each once. The owner's hotkey holds
stake from the owner's cut and can validate too. Writes runs/subnet.json, which the services read
when config identity.netuid is not set. Local chain only.

Usage: subnet_setup.py
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))

from nowdus import (BT, NEURON, RAO, ROOT, WEI_PER_RAO, WS, btcli_try, check, ensure_stake_evm,  # noqa: E402
                    ensure_subnet, ensure_wallet, evm_key, pub, say, section, ss58_of)

OWNER = "nowdus"
CONFIG = json.loads((ROOT / "config" / "nowdus.json").read_text())
VAL = CONFIG.get("validator", {})
VALIDATOR, VAL_HOTKEY = VAL.get("wallet", "validator"), VAL.get("hotkey", "default")
STAKE_TAO = 100
# Blocks between epochs, less one: the mainnet default. Validators score one epoch and set weights
# once per epoch, so an epoch must outlast the weights rate limit (100 blocks).
TEMPO = 360
OUT = ROOT / "runs" / "subnet.json"


def uid(s, netuid: int, hotkey: str):
    return s.query(("SubtensorModule", "Uids"), [netuid, hotkey])


def main() -> int:
    import bittensor as bt
    s = bt.Subtensor(WS)
    section("our subnet (the Clearing Subnet)")
    netuid, _ = ensure_subnet(OWNER, "our subnet")
    owner_hk = str(s.query(("SubtensorModule", "SubnetOwnerHotkey"), [netuid]))
    say(f"  subnet {netuid}, owner {ensure_wallet(OWNER)}, owner hotkey {owner_hk} (UID {uid(s, netuid, owner_hk)})")

    def tempo() -> int:
        return int(str(s.query(("SubtensorModule", "Tempo"), [netuid])))
    for _ in range(60):  # root waits out the subnet's admin freeze window too
        if tempo() == TEMPO:
            break
        btcli_try("call", "AdminUtils.sudo_set_tempo", "--args", json.dumps({"netuid": netuid, "tempo": TEMPO}),
                  "--sudo", "-w", "alice", "-y")
        if tempo() != TEMPO:
            time.sleep(3)
    check(tempo() == TEMPO, f"tempo {TEMPO}: an epoch every {TEMPO + 1} blocks")

    section("a validator")
    ensure_wallet(VALIDATOR)
    hk = ss58_of(VALIDATOR, VAL_HOTKEY)
    # Registered and staked from an EVM key, through the precompiles, like the fillers: the
    # btcli registration must be MEV-shielded, and shielded calls expire on the fast local chain.
    # The hotkey is the validator wallet's own sr25519 hotkey; it signs the weights.
    acct = evm_key(VALIDATOR)
    if uid(s, netuid, hk) is None:
        if BT.balance_wei(acct.address) < (STAKE_TAO + 5) * RAO * WEI_PER_RAO:
            evm_key(VALIDATOR, fund_tao=STAKE_TAO + 10)
        rc = BT.tx(acct, NEURON, "burnedRegister(uint16,bytes32)", (netuid, pub(hk)))
        check(rc["status_ok"] and uid(s, netuid, hk) is not None, f"validator registered on subnet {netuid}")

    ensure_stake_evm(acct, pub(hk), netuid, RAO, STAKE_TAO * RAO)
    stake = int(str(s.query(("SubtensorModule", "TotalHotkeyAlpha"), [hk, netuid])))
    check(stake > 0, f"validator hotkey {hk} holds stake on subnet {netuid} ({stake / RAO:.1f} alpha)")
    v_uid = uid(s, netuid, hk)
    say(f"  validator UID {v_uid}")
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(json.dumps({"netuid": netuid, "owner": ss58_of(OWNER), "owner_hotkey": owner_hk,
                               "validator_hotkey": hk, "validator_uid": v_uid}, indent=1))
    say(f"  wrote {OUT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
