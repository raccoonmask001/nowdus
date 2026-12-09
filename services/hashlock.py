"""Hash-lock settlement: shared reads and checks of HashEscrow (Base) and HashPayIn (Bittensor).

Used by the parties (buyers, sellers, fillers), the gateway and the scorer. Every check reads
the chain itself; nothing here holds or moves funds except through a party's own key.

A trade is locked on both chains under one hash, keccak256(secret). The customer makes the
secret and locks first with the longer deadline; the other side locks second with a shorter
one; the customer reveals to take its side, which publishes the secret for the other side.
"""

from __future__ import annotations

import json
import secrets
import time

from common import ROOT, b32, hx
from eth_abi import decode, encode
from eth_utils import keccak

from nowdus import BASE, BT, calldata, selector, subnet_gamma_on

DEPLOY_FILE = ROOT / "runs" / "hashlock-deploy.json"
BASE_LOCK = ("address", "uint64", "bool", "address", "uint128", "bytes32")
BT_LOCK = ("uint8", "uint8", "uint16", "address", "uint64", "uint64", "uint64", "uint64", "bytes32", "bytes32",
           "bytes32", "bytes32")
KINDS = {1: "tao_to_gamma", 2: "alpha_to_gamma", 3: "alpha", 4: "tao"}
STATES = {0: "none", 1: "locked", 2: "revealed", 3: "delivered", 4: "refunded"}
ERRORS = {"0x" + selector(f"{e}()").hex(): e for e in (
    "BadLock", "IdTaken", "NotLocked", "AlreadySettled", "DeadlinePassed", "DeadlineNotPassed", "WrongSecret",
    "WrongState", "TooEarly", "NoFallback", "RefundFailed", "NothingMinted", "NoAlphaReceived", "NotWholeRao")}
REVEALED = "0x" + keccak(text="Revealed(bytes32,bytes32)").hex()
CLAIMED = "0x" + keccak(text="Claimed(bytes32,address,uint128,uint128,bytes32)").hex()
LOCKED_BASE = "0x" + keccak(text="Locked(bytes32,address,address,uint128,uint64,bytes32)").hex()
REFUNDED_BASE = "0x" + keccak(text="Refunded(bytes32,address,uint128)").hex()
LOCKED_BT = "0x" + keccak(text="Locked(bytes32,address,uint8,uint16,bytes32,uint64,uint64)").hex()
DELIVERED_BT = "0x" + keccak(text="Delivered(bytes32,uint64,bool)").hex()

# Deadlines (seconds). The customer's lock must outlive the other side's by MARGIN, and a party
# reveals or claims only while at least SAFE remains before the deadline it depends on.
CUSTOMER_DEADLINE_S = 600
COUNTER_DEADLINE_S = 300
MARGIN_S = 180
SAFE_S = 60


def deployment() -> dict:
    return json.loads(DEPLOY_FILE.read_text())


def new_secret() -> tuple[bytes, bytes]:
    s = secrets.token_bytes(32)
    return s, keccak(s)


def hash_of(secret: bytes) -> bytes:
    return keccak(secret)


def lock_id(locker: str, hashlock: bytes) -> bytes:
    return keccak(encode(["address", "bytes32"], [locker, b32(hashlock)]))


def base_now() -> int:
    return int(BASE.rpc_result("eth_getBlockByNumber", ["latest", False])["timestamp"], 16)


def bt_now() -> int:
    return int(BT.rpc_result("eth_getBlockByNumber", ["latest", False])["timestamp"], 16)


def base_lock(dep: dict, lid: bytes) -> dict:
    payer, deadline, settled, payee, amount, h = BASE.call(dep["escrow"], "locks(bytes32)", (b32(lid),), BASE_LOCK)
    return {"exists": int(payer, 16) != 0, "payer": payer.lower(), "deadline": deadline, "settled": settled,
            "payee": payee.lower(), "amount": amount, "hashlock": h}


def bt_lock(dep: dict, lid: bytes) -> dict:
    r = BT.call(dep["hashpayin"], "locks(bytes32)", (b32(lid),), BT_LOCK)
    keys = ("kind", "state", "netuid", "locker", "deadline", "amount", "min_gamma", "revealed_at", "hashlock",
            "coldkey", "hotkey", "stake_hotkey")
    d = dict(zip(keys, r))
    d["kind"], d["state"], d["locker"] = KINDS.get(d["kind"]), STATES[d["state"]], d["locker"].lower()
    return d


def gamma_on(netuid: int) -> bool:
    """Whether Gamma can be minted on the subnet: on network-wide and on for the subnet."""
    return subnet_gamma_on(netuid)


def call_error(chain, to: str, sender: str, sig: str, args: tuple) -> str | None:
    """The error a call would revert with (eth_call), or None if it would succeed."""
    r = chain.rpc("eth_call", [{"from": sender, "to": to, "data": "0x" + calldata(sig, args).hex()}, "latest"])
    if "error" not in r:
        return None
    data = r["error"].get("data") or ""
    if isinstance(data, dict):
        data = data.get("data", "")
    return ERRORS.get(data[:10], data[:10] or r["error"].get("message"))


def _logs(chain, address: str, topics: list, from_block: int = 0) -> list:
    return chain.rpc_result("eth_getLogs", [{"address": address, "fromBlock": hex(from_block), "toBlock": "latest",
                                             "topics": topics}])


def revealed_secret(dep: dict, lid: bytes, from_block: int = 0) -> bytes | None:
    """The secret revealed for a Bittensor lock, read from the chain (None if not revealed)."""
    logs = _logs(BT, dep["hashpayin"], [REVEALED, hx(b32(lid))], from_block)
    return bytes.fromhex(logs[-1]["data"][2:66]) if logs else None


def claimed_secret(dep: dict, lid: bytes) -> bytes | None:
    """The secret a Base claim published (None if not claimed)."""
    logs = _logs(BASE, dep["escrow"], [CLAIMED, hx(b32(lid))])
    if not logs:
        return None
    return decode(["uint128", "uint128", "bytes32"], bytes.fromhex(logs[-1]["data"][2:]))[2]


# ---------- checks a party makes before acting ----------

def check_base_lock(dep: dict, lid: bytes, payee: str, amount: int, hashlock: bytes, min_left_s: int) -> str | None:
    """None if the Base lock pays `payee` exactly `amount` under `hashlock` and is open for at
    least `min_left_s` more seconds; otherwise what is wrong."""
    lk = base_lock(dep, lid)
    if not lk["exists"]:
        return "no such lock on Base"
    if lk["settled"]:
        return "the Base lock is already settled"
    if lk["payee"] != payee.lower():
        return "the Base lock pays someone else"
    if lk["amount"] != amount:
        return f"the Base lock holds {lk['amount']}, not {amount}"
    if lk["hashlock"] != b32(hashlock):
        return "the Base lock uses another hash"
    if lk["deadline"] < base_now() + min_left_s:
        return "the Base lock's deadline is too close"
    return None


def check_bt_lock(dep: dict, lid: bytes, want: dict, min_left_s: int, max_deadline: int | None = None) -> str | None:
    """None if the Bittensor lock is open, under the right hash, delivers what `want` describes
    and is open for at least `min_left_s` more seconds (and closes by `max_deadline`, if given).
    `want`: kind, netuid, coldkey, hashlock, and as the kind needs: hotkey, stake_hotkey,
    min_amount, min_gamma."""
    lk = bt_lock(dep, lid)
    if lk["state"] != "locked":
        return f"the Bittensor lock is {lk['state']}"
    if lk["kind"] != want["kind"]:
        return f"the Bittensor lock is {lk['kind']}, not {want['kind']}"
    if lk["hashlock"] != b32(want["hashlock"]):
        return "the Bittensor lock uses another hash"
    if lk["coldkey"] != b32(want["coldkey"]):
        return "the Bittensor lock delivers to another coldkey"
    if want["kind"] != "tao" and lk["netuid"] != want["netuid"]:
        return "the Bittensor lock is for another subnet"
    if want["kind"] in ("tao_to_gamma", "alpha_to_gamma"):
        if lk["hotkey"] != b32(want["hotkey"]):
            return "the Bittensor lock delivers to another deposit"
        if lk["min_gamma"] < int(want["min_gamma"]):
            return "the Bittensor lock promises less Gamma than agreed"
    if want["kind"] in ("alpha", "alpha_to_gamma") and lk["stake_hotkey"] != b32(want["stake_hotkey"]):
        return "the Bittensor lock's alpha is on another hotkey"
    if lk["amount"] < int(want.get("min_amount", 0)):
        return "the Bittensor lock holds less than agreed"
    if lk["deadline"] < bt_now() + min_left_s:
        return "the Bittensor lock's deadline is too close"
    if max_deadline is not None and lk["deadline"] > max_deadline:
        return "the Bittensor lock outlives the customer's lock"
    return None


def wait(fn, timeout: float, every: float = 0.5):
    end = time.time() + timeout
    while time.time() < end:
        r = fn()
        if r:
            return r
        time.sleep(every)
    return None
