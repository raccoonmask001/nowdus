"""Hash-lock settlement: shared reads and checks of HashEscrow (on each outside chain: Base,
Arbitrum, BSC, ...) and HashPayIn (Bittensor). "Base lock" means the lock on the outside chain the
order names (`chain`, Base by default).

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

from common import CONFIG, ROOT, b32, hx
from eth_abi import decode, encode
from eth_utils import keccak

from nowdus import BT, CHAIN_CONFIG, OUTSIDE, calldata, selector, sim_mint_gamma, sim_mint_gamma_with_stake, \
    subnet_gamma_on

DEPLOY_FILE = ROOT / "runs" / "hashlock-deploy.json"
BASE_LOCK = ("address", "uint64", "bool", "address", "uint64", "address", "uint64", "uint128", "bytes32")
BT_LOCK = ("uint8", "uint8", "uint16", "address", "uint64", "uint64", "uint64", "uint64", "uint64", "uint64",
           "bytes32", "bytes32", "bytes32", "bytes32")
KINDS = {1: "tao_to_gamma", 2: "alpha_to_gamma", 3: "alpha", 4: "tao"}
STATES = {0: "none", 1: "locked", 2: "revealed", 3: "delivered", 4: "refunded"}
ERRORS = {"0x" + selector(f"{e}()").hex(): e for e in (
    "BadLock", "IdTaken", "WrongState", "DeadlinePassed", "DeadlineNotPassed", "WrongSecret", "TooEarly", "NoFallback",
    "NothingMinted", "TransferFailed", "FeeTooHigh", "NoTreasury", "PoolHotkeyNotOwned", "BadBond", "BondTaken",
    "BondOpen")}
REVEALED = "0x" + keccak(text="Revealed(bytes32,bytes32)").hex()
CLAIMED = "0x" + keccak(text="Claimed(bytes32,address,uint128,uint128,bytes32)").hex()
LOCKED_BASE = "0x" + keccak(text="Locked(bytes32,address,address,address,uint128,uint64,bytes32)").hex()
REFUNDED_BASE = "0x" + keccak(text="Refunded(bytes32,address,uint128)").hex()
LOCKED_BT = "0x" + keccak(text="Locked(bytes32,address,uint8,uint16,bytes32,uint64,uint64)").hex()
DELIVERED_BT = "0x" + keccak(text="Delivered(bytes32,uint64,bool)").hex()
LOCK_TAO = "lockTao(bytes32,uint16,bytes32,bytes32,uint64,uint64)"  # hotkey 0: plain TAO
LOCK_ALPHA = "lockAlpha(bytes32,uint16,bytes32,bytes32,bytes32,uint64,uint64,uint64)"  # hotkey 0: plain alpha
ZERO32 = bytes(32)

# Deadlines (seconds). The customer's lock must outlive the other side's by MARGIN, and a party
# reveals or claims only while at least SAFE remains before the deadline it depends on.
CUSTOMER_DEADLINE_S = 600
COUNTER_DEADLINE_S = 300
MARGIN_S = 180
SAFE_S = 60


# Coins: a USD price per symbol (fixed test prices here; a price feed in production), and per chain
# its native coin and tokens with their decimals there. The deployment maps each chain to its
# escrow and each coin to its address; the native coin is address 0.
PRICES = CONFIG["prices_usd"]
NATIVE = "0x" + "00" * 20


def deployment() -> dict:
    return json.loads(DEPLOY_FILE.read_text())


def decimals(chain: str, token: str) -> int:
    c = CHAIN_CONFIG[chain]
    return 18 if token == c["native"] else c["tokens"][token]


def usd6(token: str, amount: int, chain: str = "base") -> int:
    """USD value, in millionths of a dollar, of `amount` base units of `token` on `chain`."""
    return amount * round(PRICES[token] * 10**6) // 10 ** decimals(chain, token)


def from_usd6(token: str, usd: int, chain: str = "base") -> int:
    """Base units of `token` on `chain` worth `usd` millionths of a dollar."""
    return usd * 10 ** decimals(chain, token) // round(PRICES[token] * 10**6)


def escrow(dep: dict, chain: str = "base") -> str:
    return dep["chains"][chain]["escrow"]


def symbol_of(dep: dict, address: str, chain: str = "base") -> str | None:
    return next((t for t, a in dep["chains"][chain]["tokens"].items() if a.lower() == address.lower()), None)


def balance(dep: dict, token: str, owner: str, chain: str = "base") -> int:
    addr = dep["chains"][chain]["tokens"][token]
    if addr == NATIVE:
        return int(OUTSIDE[chain].rpc_result("eth_getBalance", [owner, "latest"]), 16)
    return OUTSIDE[chain].call(addr, "balanceOf(address)", (owner,), ("uint256",))


def base_lock_calls(dep: dict, token: str, hashlock: bytes, payee: str, amount: int, deadline: int,
                    chain: str = "base") -> list:
    """The calls on `chain` that lock `amount` of `token` for `payee`: (to, signature, args, value in wei)."""
    addr, esc = dep["chains"][chain]["tokens"][token], escrow(dep, chain)
    lock = (esc, "lock(address,bytes32,address,uint128,uint64)", (addr, b32(hashlock), payee, amount, deadline))
    if addr == NATIVE:
        return [(*lock, amount)]
    return [(addr, "approve(address,uint256)", (esc, amount), 0), (*lock, 0)]


def new_secret() -> tuple[bytes, bytes]:
    s = secrets.token_bytes(32)
    return s, keccak(s)


def hash_of(secret: bytes) -> bytes:
    return keccak(secret)


def lock_id(locker: str, hashlock: bytes) -> bytes:
    return keccak(encode(["address", "bytes32"], [locker, b32(hashlock)]))


def base_now(chain: str = "base") -> int:
    """The chain's time now: the pending block's timestamp. The latest block can be minutes old on a
    quiet chain (Arbitrum and anvil make blocks only for transactions), which would cut deadlines short."""
    return int(OUTSIDE[chain].rpc_result("eth_getBlockByNumber", ["pending", False])["timestamp"], 16)


def bt_now() -> int:
    return int(BT.rpc_result("eth_getBlockByNumber", ["latest", False])["timestamp"], 16)


def base_lock(dep: dict, lid: bytes, chain: str = "base") -> dict:
    payer, deadline, settled, payee, locked_at, token, claimed_at, amount, h = OUTSIDE[chain].call(
        escrow(dep, chain), "locks(bytes32)", (b32(lid),), BASE_LOCK)
    return {"exists": int(payer, 16) != 0, "payer": payer.lower(), "deadline": deadline, "settled": settled,
            "payee": payee.lower(), "locked_at": locked_at, "token": symbol_of(dep, token, chain),
            "token_address": token.lower(), "claimed_at": claimed_at, "amount": amount, "hashlock": h}


def bt_lock(dep: dict, lid: bytes) -> dict:
    r = BT.call(dep["hashpayin"], "locks(bytes32)", (b32(lid),), BT_LOCK)
    keys = ("kind", "state", "netuid", "locker", "deadline", "amount", "min_gamma", "revealed_at", "shares", "locked_at",
            "hashlock", "coldkey", "hotkey", "stake_hotkey")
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


def claimed_secret(dep: dict, lid: bytes, chain: str = "base") -> bytes | None:
    """The secret a claim on `chain` published (None if not claimed)."""
    logs = _logs(OUTSIDE[chain], escrow(dep, chain), [CLAIMED, hx(b32(lid))])
    if not logs:
        return None
    return decode(["uint128", "uint128", "bytes32"], bytes.fromhex(logs[-1]["data"][2:]))[2]


# ---------- checks a party makes before acting ----------

def check_base_lock(dep: dict, lid: bytes, payee: str, token: str, amount: int, hashlock: bytes, min_left_s: int,
                    settled_ok: bool = False, chain: str = "base") -> str | None:
    """None if the Base lock pays `payee` exactly `amount` of `token` under `hashlock` and is open for at
    least `min_left_s` more seconds; otherwise what is wrong. An observer (the gateway) passes
    settled_ok: a lock already claimed or refunded is then checked for its terms only."""
    lk = base_lock(dep, lid, chain)
    if not lk["exists"]:
        return f"no such lock on {chain}"
    if lk["settled"] and not settled_ok:
        return "the Base lock is already settled"
    if lk["payee"] != payee.lower():
        return "the Base lock pays someone else"
    if lk["token"] != token or lk["amount"] != amount:
        return f"the Base lock holds {lk['amount']} {lk['token']}, not {amount} {token}"
    if lk["hashlock"] != b32(hashlock):
        return "the Base lock uses another hash"
    if not lk["settled"] and lk["deadline"] < base_now(chain) + min_left_s:
        return "the Base lock's deadline is too close"
    return None


def check_bt_lock(dep: dict, lid: bytes, want: dict, min_left_s: int, max_deadline: int | None = None,
                  progressed_ok: bool = False) -> str | None:
    """None if the Bittensor lock is open, under the right hash, delivers what `want` describes
    and is open for at least `min_left_s` more seconds (and closes by `max_deadline`, if given).
    `want`: kind, netuid, coldkey, hashlock, and as the kind needs: hotkey, stake_hotkey,
    min_amount, min_gamma. An observer passes progressed_ok: a lock already revealed or
    delivered is then checked for its terms only."""
    lk = bt_lock(dep, lid)
    moved_on = progressed_ok and lk["state"] in ("revealed", "delivered")
    if lk["state"] != "locked" and not moved_on:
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
    if not moved_on and want["kind"] in ("tao_to_gamma", "alpha_to_gamma"):
        # What it locked must mint the promised Gamma at today's price, or the buyer would get
        # plain TAO or alpha after the fallback delay instead.
        sim = (sim_mint_gamma if want["kind"] == "tao_to_gamma" else sim_mint_gamma_with_stake)(lk["netuid"], lk["amount"])
        if not sim or sim[2] < lk["min_gamma"]:
            return "what the Bittensor lock holds would not mint the promised Gamma now"
    if not moved_on and lk["deadline"] < bt_now() + min_left_s:
        return "the Bittensor lock's deadline is too close"
    if max_deadline is not None and lk["deadline"] > max_deadline:
        return "the Bittensor lock outlives the customer's lock"
    return None


def want_bt(o: dict) -> dict:
    """What the Bittensor lock of an awarded gateway order must be, for check_bt_lock."""
    a = o["award"]
    if o["kind"] == "cash_out" and o.get("asset") == "tao":
        return {"kind": "tao", "coldkey": a["deliver_to"], "hashlock": o["hashlock"], "min_amount": o["tao"]}
    if o["kind"] == "cash_out":
        return {"kind": "alpha", "netuid": o["netuid"], "coldkey": a["deliver_to"], "stake_hotkey": o["stake_hotkey"],
                "hashlock": o["hashlock"], "min_amount": o["alpha"] - 1}
    w = {"kind": a["lock_kind"], "netuid": o["netuid"], "coldkey": o["coldkey"], "hashlock": o["hashlock"]}
    if a["lock_kind"] in ("tao_to_gamma", "alpha_to_gamma"):
        w.update(hotkey=o["hotkey"], min_gamma=a["out"])
    if a["lock_kind"] == "alpha_to_gamma":
        w["stake_hotkey"] = a.get("stake_hotkey") or ""
    if a["lock_kind"] == "alpha":
        w.update(stake_hotkey=a.get("stake_hotkey") or o["hotkey"], min_amount=a["out"] - 1)  # stake moves may round down 1 rao
    if a["lock_kind"] == "tao":
        w["min_amount"] = a["out"]
    return w


def wait(fn, timeout: float, every: float = 0.5):
    end = time.time() + timeout
    while time.time() < end:
        r = fn()
        if r:
            return r
        time.sleep(every)
    return None
