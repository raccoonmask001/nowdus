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

import prices
from common import CONFIG, STATE_DIR, b32, hx
from eth_abi import decode, encode
from eth_utils import keccak

from chain import BT, CHAIN_CONFIG, MAX_THIRD_PARTY_GAMMA_DEPOSITS, OUTSIDE, RAO as RAO_PER_TAO, STAKING, calldata, \
    gamma_deposit, gamma_deposit_count, hotkey_owner, mapped_account, selector, sim_mint_gamma, \
    sim_mint_gamma_with_stake, sim_sell_alpha, stake_of, subnet_gamma_on

DEPLOY_FILE = STATE_DIR / "hashlock-deploy.json"
BASE_LOCK = ("address", "uint64", "bool", "address", "uint64", "address", "uint64", "uint128", "bytes32")
BT_LOCK = ("uint8", "uint8", "uint16", "address", "uint64", "uint64", "uint64", "uint64", "uint64",
           "bytes32", "bytes32", "bytes32", "bytes32")
KINDS = {1: "tao_to_gamma", 2: "alpha_to_gamma", 3: "alpha", 4: "tao"}
STATES = {0: "none", 1: "locked", 2: "revealed", 3: "delivered", 4: "refunded"}
ERRORS = {"0x" + selector(f"{e}()").hex(): e for e in (
    "BadLock", "IdTaken", "WrongState", "DeadlinePassed", "DeadlineNotPassed", "WrongSecret", "TooEarly", "NoFallback",
    "NothingMinted", "TransferFailed", "FeeTooHigh", "NoTreasury", "PoolHotkeyNotOwned", "BadBond", "BondTaken",
    "BondOpen")}
# A call anyone may send (claim, deliver, refund, settleBond) refused with these was made by someone
# else first. Gas is estimated on the pending block, so that call may not be mined yet.
_DONE = [k[2:] for k, n in ERRORS.items() if n in ("WrongState", "BadBond")]


def done_by_another(e: Exception) -> bool:
    return any(x in str(e) for x in _DONE)


REVEALED = "0x" + keccak(text="Revealed(bytes32,bytes32)").hex()
CLAIMED = "0x" + keccak(text="Claimed(bytes32,address,uint128,uint128,bytes32)").hex()
LOCKED_BASE = "0x" + keccak(text="Locked(bytes32,address,address,address,uint128,uint64,bytes32)").hex()
REFUNDED_BASE = "0x" + keccak(text="Refunded(bytes32,address,uint128)").hex()
LOCKED_BT = "0x" + keccak(text="Locked(bytes32,address,uint8,uint16,bytes32,uint64,uint64)").hex()
DELIVERED_BT = "0x" + keccak(text="Delivered(bytes32,uint64,bool)").hex()
LOCK_TAO = "lockTao(bytes32,uint16,bytes32,bytes32,uint64,uint64)"  # hotkey 0: plain TAO
LOCK_ALPHA = "lockAlpha(bytes32,uint16,bytes32,bytes32,bytes32,uint64,uint64,uint64)"  # hotkey 0: plain alpha
ZERO32 = bytes(32)

# Fixed deadlines used where step 3h plays every party itself (no bonds). The services use the
# config's "timing" through plan() instead.
CUSTOMER_DEADLINE_S = 600
COUNTER_DEADLINE_S = 300
MARGIN_S = 180
SAFE_S = 60

TIMING = CONFIG["timing"]
BONDS = CONFIG["bonds"]
if BONDS["customer_bps"] <= BONDS["counter_bps"]:  # see HashBond: or walking away costs the customer nothing
    raise ValueError("config: bonds.customer_bps must be larger than bonds.counter_bps")
BT_CONFIG = CONFIG.get("bittensor", {})
MAX_USD = CONFIG["limits"]["max_usd"]
BOND = ("address", "uint64", "uint32", "uint128", "uint128", "bytes32", "bytes32")
GWEI = 10**9


# Coins: a USD price per symbol (fixed test prices here; a price feed in production), and per chain
# its native coin and tokens with their decimals there. The deployment maps each chain to its
# escrow and each coin to its address; the native coin is address 0.
PRICES = CONFIG["prices_usd"]
NATIVE = "0x" + "00" * 20


def deployment() -> dict:
    """The contracts' addresses: in the network file the installed client ships with, or in the
    file the deployment wrote."""
    if "deployment" in CONFIG:
        return CONFIG["deployment"]
    return json.loads(DEPLOY_FILE.read_text())


_dep = {"mtime": None, "dep": None}


def _deployed() -> dict:
    """The deployment, read again only when its file changes."""
    m = None if "deployment" in CONFIG else DEPLOY_FILE.stat().st_mtime
    if _dep["dep"] is None or _dep["mtime"] != m:
        _dep.update(mtime=m, dep=deployment())
    return _dep["dep"]


def decimals(chain: str, token: str) -> int:
    c = CHAIN_CONFIG[chain]
    return 18 if token == c["native"] else c["tokens"][token]


def usd6(token: str, amount: int, chain: str = "base", block: int | None = None) -> int:
    """USD value, in millionths of a dollar, of `amount` base units of `token` on `chain`."""
    return amount * prices.coin_usd6(_deployed(), chain, token, block) // 10 ** decimals(chain, token)


def from_usd6(token: str, usd: int, chain: str = "base") -> int:
    """Base units of `token` on `chain` worth `usd` millionths of a dollar."""
    return usd * 10 ** decimals(chain, token) // prices.coin_usd6(_deployed(), chain, token)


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
    r = OUTSIDE[chain].call(escrow(dep, chain), "locks(bytes32)", (b32(lid),), BASE_LOCK)
    if r is None:  # locks() never reverts: the node did not answer
        raise RuntimeError(f"could not read the lock on {chain}")
    payer, deadline, settled, payee, locked_at, token, claimed_at, amount, h = r
    return {"exists": int(payer, 16) != 0, "payer": payer.lower(), "deadline": deadline, "settled": settled,
            "payee": payee.lower(), "locked_at": locked_at, "token": symbol_of(dep, token, chain),
            "token_address": token.lower(), "claimed_at": claimed_at, "amount": amount, "hashlock": h}


def bt_lock(dep: dict, lid: bytes) -> dict:
    r = BT.call(dep["hashpayin"], "locks(bytes32)", (b32(lid),), BT_LOCK)
    if r is None:  # locks() never reverts: the node did not answer
        raise RuntimeError("could not read the lock on Bittensor")
    keys = ("kind", "state", "netuid", "locker", "deadline", "amount", "min_gamma", "revealed_at", "locked_at",
            "hashlock", "coldkey", "hotkey", "stake_hotkey")
    d = dict(zip(keys, r))
    d["kind"], d["state"], d["locker"] = KINDS.get(d["kind"]), STATES[d["state"]], d["locker"].lower()
    return d


def pool_hotkey(dep: dict) -> bytes:
    """HashPayIn's own hotkey, where locked alpha waits. A refund or the plain fallback of alpha
    arrives there, staked for its recipient, who moves it with one moveStake (no pool trade)."""
    return BT.call(dep["hashpayin"], "poolHotkey()", (), ("bytes32",))


def reclaim_alpha(acct, dep: dict, netuid: int, hotkey: bytes) -> dict | None:
    """Moves `acct`'s alpha on the pool hotkey to `hotkey`; None if it has none there."""
    pool = pool_hotkey(dep)
    amount = stake_of(pool, mapped_account(acct.address), netuid)
    if not amount:
        return None
    return BT.tx(acct, STAKING, "moveStake(bytes32,bytes32,uint256,uint256,uint256)",
                 (pool, b32(hotkey), netuid, netuid, amount))


def gamma_on(netuid: int) -> bool:
    """Whether Gamma can be minted on the subnet: on network-wide and on for the subnet."""
    return subnet_gamma_on(netuid)


def delivery_error(want: str, netuid: int, coldkey: bytes, hotkey: bytes | None) -> str | None:
    """Why a pay-in's delivery to (coldkey, hotkey) would fail, or None. A Gamma deposit's hotkey
    must be the coldkey's own or nobody's, and not hold another coldkey's deposit; alpha is staked
    on a registered hotkey. Checked before the order, so no one locks for a delivery that can't
    happen (it would wait for the plain fallback)."""
    if want == "tao" or hotkey is None:
        return None
    registered, owner = hotkey_owner(b32(hotkey))
    if want == "alpha":
        return None if registered else "the hotkey to stake on is not registered"
    if registered and owner != b32(coldkey):
        return "the hotkey belongs to another coldkey: a Gamma deposit's hotkey must be yours, or a new one"
    d = gamma_deposit(netuid, b32(hotkey))
    if d["exists"] and d["coldkey"] != b32(coldkey):
        return "another coldkey's Gamma deposit is at this hotkey: use your own, or a new one"
    if not d["exists"] and gamma_deposit_count(b32(coldkey)) >= MAX_THIRD_PARTY_GAMMA_DEPOSITS:
        return (f"this coldkey holds {MAX_THIRD_PARTY_GAMMA_DEPOSITS} Gamma deposits, the most the chain lets others "
                "open for it: use the hotkey of one it has, or close an empty one")
    return None


def call_error(chain, to: str, sender: str, sig: str, args: tuple) -> str | None:
    """The error a call would revert with (eth_call), or None if it would succeed."""
    r = chain.rpc("eth_call", [{"from": sender, "to": to, "data": "0x" + calldata(sig, args).hex()}, "latest"])
    if "error" not in r:
        return None
    data = r["error"].get("data") or ""
    if isinstance(data, dict):
        data = data.get("data", "")
    return ERRORS.get(data[:10], data[:10] or r["error"].get("message"))


# Public RPCs refuse eth_getLogs over long block ranges, so logs are read in ranges of at most
# `log_chunk` blocks (per chain in the config), and never from before the contract's deployment.
LOG_CHUNK = CONFIG.get("logs", {}).get("chunk", 2_000)


def _chain_config(chain: str) -> dict:
    return BT_CONFIG if chain == "bittensor" else CHAIN_CONFIG[chain]


def start_block(dep: dict, chain: str) -> int:
    """The block the chain's contract was deployed in: none of its logs is older."""
    return int((dep if chain == "bittensor" else dep["chains"][chain]).get("from_block", 0))


def _get_logs(chain: str, address: str, topics: list, lo: int, hi: int) -> list:
    q = [{"address": address, "fromBlock": hex(lo), "toBlock": hex(hi), "topics": topics}]
    for i in range(6):
        r = evm(chain).rpc("eth_getLogs", q)
        if "error" not in r:
            return r["result"]
        # A public RPC spreads calls over nodes, and the one answering may be a block or two behind
        # the one that gave the head: it refuses the range, so ask again once it has caught up.
        if "beyond current head" not in str(r["error"]) or i == 5:
            raise RuntimeError(f"eth_getLogs: {r['error']}")
        time.sleep(1)


def logs(dep: dict, chain: str, topics: list, from_block: int | None = None, to_block: int | None = None) -> list:
    """Every log of the chain's contract that matches `topics`, oldest first, from `from_block`
    (by default the deployment's block) to `to_block` (by default the newest)."""
    lo = max(from_block or 0, start_block(dep, chain))
    hi = evm(chain).block_number() if to_block is None else to_block
    n, out = _chain_config(chain).get("log_chunk", LOG_CHUNK), []
    while lo <= hi:
        out += _get_logs(chain, contract(dep, chain), topics, lo, min(hi, lo + n - 1))
        lo += n
    return out


def last_log(dep: dict, chain: str, topics: list, from_block: int | None = None) -> dict | None:
    """The newest log of the chain's contract that matches `topics` (a lock's or a bond's events),
    searched from the newest block back to `from_block`. By default the search stops at the
    deployment, or `log_lookback` blocks back when the chain's config sets one."""
    hi, cfg = evm(chain).block_number(), _chain_config(chain)
    floor = start_block(dep, chain)
    if from_block is not None:
        floor = max(floor, from_block)
    elif cfg.get("log_lookback"):
        floor = max(floor, hi - cfg["log_lookback"])
    n = cfg.get("log_chunk", LOG_CHUNK)
    while hi >= floor:
        got = _get_logs(chain, contract(dep, chain), topics, max(floor, hi - n + 1), hi)
        if got:
            return got[-1]
        hi -= n
    return None


def revealed_secret(dep: dict, lid: bytes, from_block: int | None = None) -> bytes | None:
    """The secret revealed for a Bittensor lock, read from the chain (None if not revealed)."""
    lg = last_log(dep, "bittensor", [REVEALED, hx(b32(lid))], from_block)
    return bytes.fromhex(lg["data"][2:66]) if lg else None


def delivery(dep: dict, lid: bytes, from_block: int | None = None) -> dict | None:
    """A Bittensor lock's delivery, read from the chain: amount, whether plain, block (None if not yet)."""
    lg = last_log(dep, "bittensor", [DELIVERED_BT, hx(b32(lid))], from_block)
    if not lg:
        return None
    data = bytes.fromhex(lg["data"][2:])
    return {"out": int.from_bytes(data[:32], "big"), "plain": bool(data[63]), "block": int(lg["blockNumber"], 16)}


def claimed_secret(dep: dict, lid: bytes, chain: str = "base", from_block: int | None = None) -> bytes | None:
    """The secret a claim on `chain` published (None if not claimed)."""
    lg = last_log(dep, chain, [CLAIMED, hx(b32(lid))], from_block)
    if not lg:
        return None
    return decode(["uint128", "uint128", "bytes32"], bytes.fromhex(lg["data"][2:]))[2]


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
        try:
            r = fn()
        except (RuntimeError, OSError):  # a read that failed (a busy public node): not yet, ask again
            r = None
        if r:
            return r
        time.sleep(every)
    return None


# ---------- the two legs of a trade, bonds, finality ----------
#
# Each trade has the customer's lock on chain A and the other side's (the counter lock) on chain B:
# a pay-in locks the coin on the outside chain (A) and TAO or alpha on Bittensor (B); a cash-out the
# other way round. Order: the customer bonds on B (on the counter lock to come), the other side
# bonds on A (on the customer's lock to come), the customer locks on A, the other side locks on B,
# the customer completes B (reveal or claim) within its window, the other side completes A.

KIND_IDS = {v: k for k, v in KINDS.items()}


def evm(chain: str):
    return BT if chain == "bittensor" else OUTSIDE[chain]


def contract(dep: dict, chain: str) -> str:
    return dep["hashpayin"] if chain == "bittensor" else escrow(dep, chain)


def chain_now(chain: str) -> int:
    return bt_now() if chain == "bittensor" else base_now(chain)


def timing(chain: str) -> dict:
    """Seconds for locks on `chain` ("bittensor" or an outside chain): the config's "timing", with
    that chain's own "timing" over it. In production, margin_s follows the chain's worst halt."""
    own = BT_CONFIG.get("timing", {}) if chain == "bittensor" else CHAIN_CONFIG[chain].get("timing", {})
    return {**TIMING, **own}


def plan(o: dict) -> dict:
    """Chains, bond windows and deadlines of an order's two legs.

    lock_by          the counter lock (B) must be made within this of the customer's bond, or the
                     customer's bond does not bind (and the other side loses its own)
    customer_window  the customer must complete the counter lock within this of it being made, or
                     its bond goes to the other side: the only time anyone can wait for free
    counter_window   the other side must complete the customer's lock (A) within this of it being
                     made: time to lock B, the customer's whole window, then its own claim; so
                     however late the customer completes, an other side that locked in time keeps
                     its bond
    customer_life    the customer's lock lasts this from when it is made: the whole trade, plus
                     `margin_s` for the other side to claim on A if chain A halts
    counter_life     the counter lock lasts this: the customer's window plus `safe_s`
    """
    a_chain, b_chain = (o["chain"], "bittensor") if o["kind"] == "pay_in" else ("bittensor", o["chain"])
    ta, tb, step = timing(a_chain), timing(b_chain), TIMING["step_s"]
    lock_by, window = 3 * step, tb["window_s"]
    counter_window = lock_by + window + ta["claim_s"]
    return {"a": a_chain, "b": b_chain, "step": step, "lock_by": lock_by, "customer_window": window,
            "counter_window": counter_window,
            "customer_life": max(lock_by + window + tb["safe_s"] + ta["margin_s"], counter_window + 1),
            "counter_life": window + tb["safe_s"], "safe": tb["safe_s"], "margin": ta["margin_s"]}


def too_late_to_lock(dep: dict, o: dict) -> str | None:
    """Why the other side should not lock now (it could not be sure to keep its bond), or None."""
    by, now = counter_lock_by(dep, o), chain_now(plan(o)["b"])
    if by is None:
        return "the customer's bond or lock is missing"
    return f"too late to lock and keep the bond ({now} > {by - 2})" if now > by - 2 else None


def counter_lock_by(dep: dict, o: dict) -> int | None:
    """The latest time, on the counter lock's chain, the other side may lock and be sure to keep its
    bond: by the customer's bond's `lockBy`, and early enough that its own window (from the
    customer's lock) holds the customer's whole window and its claim. None before both exist."""
    p, lg = plan(o), legs(dep, o)
    b = get_bond(dep, lg["counter"]["chain"], bond_id(lg["counter"]["depositor"], lg["counter"]["id"]))
    cust = base_lock(dep, lg["customer"]["id"], o["chain"]) if lg["customer"]["chain"] != "bittensor" \
        else bt_lock(dep, lg["customer"]["id"])
    if not b["exists"] or not cust.get("locked_at"):
        return None
    return min(b["lock_by"], cust["locked_at"] + p["lock_by"])


def escrow_terms(token_address: str, payee: str) -> bytes:
    return keccak(encode(["address", "address"], [token_address, payee]))


def payin_terms(kind: str, netuid: int, coldkey, hotkey, stake_hotkey, min_gamma: int) -> bytes:
    return keccak(encode(["uint8", "uint16", "bytes32", "bytes32", "bytes32", "uint64"],
                         [KIND_IDS[kind], netuid, b32(coldkey), b32(hotkey or ZERO32), b32(stake_hotkey or ZERO32),
                          min_gamma]))


def legs(dep: dict, o: dict) -> dict:
    """The customer's lock and the counter lock of an awarded order: chain, locker, id, the terms a
    bond on it names, and the least it must hold. For pay-ins, also the counter lock's arguments."""
    a, h, chain = o["award"], b32(o["hashlock"]), o["chain"]
    token = dep["chains"][chain]["tokens"][o["token"]]
    if o["kind"] == "pay_in":
        customer = {"chain": chain, "locker": o["buyer"], "terms": escrow_terms(token, a["payee"]), "min": o["amount"]}
        kind, net, ck, hk = a["lock_kind"], o["netuid"], o["coldkey"], o.get("hotkey")
        if kind == "tao_to_gamma":
            args = (net, ck, hk, None, a["out"], a["lock_amount"])
        elif kind == "alpha_to_gamma":
            args = (net, ck, hk, a["stake_hotkey"], a["out"], (a.get("lock_amount") or a["alpha"]) - 1)  # as below
        elif kind == "alpha":
            args = (net, ck, None, a.get("stake_hotkey") or hk, 0, a["out"] - 1)  # stake moves may round down 1 rao
        else:
            args = (0, ck, None, None, 0, a["out"])
        counter = {"chain": "bittensor", "locker": a["locker"], "terms": payin_terms(kind, *args[:5]), "min": args[5],
                   "args": args}
    else:
        if o.get("asset") == "tao":
            terms, least = payin_terms("tao", 0, a["deliver_to"], None, None, 0), o["tao"]
        else:
            terms = payin_terms("alpha", o["netuid"], a["deliver_to"], None, o["stake_hotkey"], 0)
            least = o["alpha"] - 1
        customer = {"chain": "bittensor", "locker": o["seller"], "terms": terms, "min": least}
        counter = {"chain": chain, "locker": a["payer"], "terms": escrow_terms(token, o["payout"]), "min": a["amount"]}
    for leg in (customer, counter):
        leg["id"] = lock_id(leg["locker"], h)
    customer["depositor"] = a["payee"] if o["kind"] == "pay_in" else a["payer"]  # bonds on the customer's lock
    counter["depositor"] = o["buyer"] if o["kind"] == "pay_in" else o["payout"]  # bonds on the counter lock
    return {"customer": customer, "counter": counter}


def usd_to_rao(usd6_: int) -> int:
    return usd6_ * RAO_PER_TAO * RAO_PER_TAO // (10**6 * prices.tao_usd())


def native_wei(chain: str, usd6_: int) -> int:
    """`usd6_` millionths of a dollar in wei of `chain`'s native coin (TAO on Bittensor), in whole gwei."""
    if chain == "bittensor":
        return max(usd_to_rao(usd6_), 1) * GWEI
    return max(from_usd6(CHAIN_CONFIG[chain]["native"], usd6_, chain) // GWEI, 1) * GWEI


def bond_sizes(o: dict, amount: int | None = None) -> dict:
    """The two bonds, in wei: the customer's (on chain B), and the other side's (on chain A)."""
    p = plan(o)
    usd = usd6(o["token"], amount if amount is not None else o["amount"], o["chain"])
    return {"customer": native_wei(p["b"], usd * BONDS["customer_bps"] // 10_000),
            "counter": native_wei(p["a"], usd * BONDS["counter_bps"] // 10_000)}


def bonds_fair(o: dict, side: str, amount: int | None = None) -> str | None:
    """Why an award's bonds don't match this side's own sizing from the config, or None. Within
    10% (prices move a little between the two). `side` is "customer" or "counter": each pays one
    bond and checks the other's is large enough; the config makes the customer's the larger."""
    mine, award = bond_sizes(o, amount), o["award"]["bonds"]
    other = "counter" if side == "customer" else "customer"
    if award[side] > mine[side] * 11 // 10:
        return f"the award asks for a larger {side} bond than agreed"
    if award[other] < mine[other] * 9 // 10:
        return f"the award's {other} bond is too small"
    return None


def bond_id(depositor: str, lid: bytes) -> bytes:
    return keccak(encode(["address", "bytes32"], [depositor, b32(lid)]))


def get_bond(dep: dict, chain: str, bid: bytes) -> dict:
    r = evm(chain).call(contract(dep, chain), "bonds(bytes32)", (b32(bid),), BOND)
    keys = ("depositor", "lock_by", "window", "amount", "min_amount", "lock_id", "terms")
    d = dict(zip(keys, r))
    d["depositor"] = d["depositor"].lower()
    d["exists"] = int(d["depositor"], 16) != 0
    return d


def bond_args(leg: dict, lock_by: int, window: int) -> tuple:
    return (b32(leg["id"]), leg["terms"], leg["min"], lock_by, window)


BOND_SIG = "bond(bytes32,bytes32,uint128,uint64,uint32)"


def check_bond(dep: dict, leg: dict, least_wei: int, max_window: int, min_lock_by: int) -> str | None:
    """None if `leg`'s depositor has a bond on that lock, unpaid, as agreed: at least `least_wei`,
    the lock's terms and at most its least amount, a window of at most `max_window`, and time to
    lock until at least `min_lock_by`; otherwise what is wrong."""
    b = get_bond(dep, leg["chain"], bond_id(leg["depositor"], leg["id"]))
    if not b["exists"]:
        return f"no bond on {leg['chain']}"
    if b["amount"] < least_wei:
        return f"the bond is {b['amount']} wei, less than {least_wei}" if b["amount"] else "the bond was paid out"
    if b["terms"] != leg["terms"] or b["lock_id"] != b32(leg["id"]) or b["min_amount"] > leg["min"]:
        return "the bond names other terms"
    if b["window"] > max_window:
        return f"the bond's window is {b['window']} s, more than {max_window}"
    if b["lock_by"] < min_lock_by:
        return "the bond leaves too little time to lock"
    return None


def bond_binds(dep: dict, leg: dict) -> str | None:
    """None if the lock made for `leg` meets its depositor's bond (so the bond is at stake);
    otherwise why not. The depositor reads this before completing the lock."""
    b = get_bond(dep, leg["chain"], bond_id(leg["depositor"], leg["id"]))
    if not b["exists"]:
        return "no bond"
    if leg["chain"] == "bittensor":
        lk = bt_lock(dep, leg["id"])
        terms = payin_terms(lk["kind"], lk["netuid"], lk["coldkey"], lk["hotkey"], lk["stake_hotkey"], lk["min_gamma"]) \
            if lk["kind"] else None
    else:
        lk = base_lock(dep, leg["id"], leg["chain"])
        terms = escrow_terms(lk["token_address"], lk["payee"])
    if terms != b["terms"] or lk["amount"] < b["min_amount"]:
        return "the lock is not the one bonded on"
    if lk["locked_at"] > b["lock_by"] or lk["deadline"] < lk["locked_at"] + b["window"]:
        return "the lock was made too late, or ends inside the window"
    return None


def finality(chain: str):
    """How a chain's block counts as final: a block tag ("finalized", "safe") or a number of
    confirmations. Anvil stands in with 0; Bittensor's EVM serves GRANDPA finality."""
    return BT_CONFIG.get("finality", "finalized") if chain == "bittensor" else CHAIN_CONFIG[chain].get("finality", 0)


def final_block(chain: str) -> int:
    f, ev = finality(chain), evm(chain)
    if isinstance(f, int):
        return ev.block_number() - f
    return int(ev.rpc_result("eth_getBlockByNumber", [f, False])["number"], 16)


def lock_block(dep: dict, chain: str, lid: bytes) -> int | None:
    topic = LOCKED_BT if chain == "bittensor" else LOCKED_BASE
    lg = last_log(dep, chain, [topic, hx(b32(lid))])
    return int(lg["blockNumber"], 16) if lg else None


def wait_final(dep: dict, chain: str, lid: bytes, timeout: float = 60) -> bool:
    """Waits until the lock is in a final block, so no reorg can take it away after one acts on it."""
    def f():
        b = lock_block(dep, chain, lid)
        return b is not None and final_block(chain) >= b
    return bool(wait(f, timeout, 0.25))


def token_blocked(dep: dict, chain: str, token: str, addrs: list[str]) -> str | None:
    """Why `token` on `chain` could not be paid to or from `addrs` now (paused, or an address
    blacklisted, as USDC and USDT can do), or None. A claim that fails after the secret is public
    loses the payee its coin, so parties check before locking."""
    addr = dep["chains"][chain]["tokens"][token]
    if addr == NATIVE:
        return None
    ev = OUTSIDE[chain]
    if ev.call(addr, "paused()", (), ("bool",)):
        return f"{token} on {chain} is paused"
    for who in addrs:
        if ev.call(addr, "isBlacklisted(address)", (who,), ("bool",)) or \
                ev.call(addr, "isBlackListed(address)", (who,), ("bool",)):
            return f"{who} is blacklisted by {token} on {chain}"
    return None


def order_usd(o: dict) -> int:
    """An order's size in millionths of a dollar (cash-outs at the pool's price)."""
    if o["kind"] == "pay_in":
        return usd6(o["token"], o["amount"], o["chain"])
    rao = o["tao"] if o.get("asset") == "tao" else sim_sell_alpha(o["netuid"], o["alpha"])
    return rao * prices.tao_usd() * 10**6 // (RAO_PER_TAO * RAO_PER_TAO)


BOND_PAID = "0x" + keccak(text="BondPaid(bytes32,address,uint128)").hex()


def bond_paid_to(dep: dict, chain: str, bid: bytes) -> str | None:
    """Who a bond was paid out to (lowercase address), or None if not yet."""
    lg = last_log(dep, chain, [BOND_PAID, hx(b32(bid))])
    return ("0x" + lg["topics"][2][-40:]).lower() if lg else None


def settle_bond_if_due(acct, dep: dict, chain: str, bid: bytes) -> dict | None:
    """Pays a bond out if its outcome is known (anyone may); None if not due or already paid."""
    c = contract(dep, chain)
    if call_error(evm(chain), c, acct.address, "settleBond(bytes32)", (b32(bid),)):
        return None
    try:
        return evm(chain).tx(acct, c, "settleBond(bytes32)", (b32(bid),))
    except RuntimeError as e:  # paid out by someone else just now, or about to be
        if done_by_another(e):
            return None
        raise
