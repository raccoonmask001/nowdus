"""Hash-lock settlement: shared reads and checks of HashEscrow (on each outside chain: Base,
Arbitrum, BSC, ...) and HashPayIn (Bittensor). "Base lock" means the lock on the outside chain the
order names (`chain`, Base by default).

Used by the parties (buyers, sellers, fillers), the gateway and the scorer. Every check reads
the chain itself; nothing here holds or moves funds except through a party's own key.

A trade is locked on both chains under one hash of two secrets, one from each side:
hashlock = keccak256(keccak256(filler secret) ‖ keccak256(customer secret)). The customer locks
first (from a signed authorization the filler sends, or its own transaction); the filler locks
second, on the other chain, for longer. Once the customer has checked the filler's lock, it hands
over its secret; the filler takes the customer's lock with both secrets, which publishes them,
and anyone (the filler, a keeper) completes the filler's lock for the customer with them. The
customer never needs gas on the other chain, posts no bond, and can only ever get its coin back
or what it bought. No bonds: the gateway's strikes stand behind the parties' promises.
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
           "bytes32", "bytes32", "bytes32", "bytes32", "uint64")
KINDS = {1: "tao_to_gamma", 2: "alpha_to_gamma", 3: "alpha", 4: "tao"}
STATES = {0: "none", 1: "locked", 2: "revealed", 3: "delivered", 4: "refunded"}
ERRORS = {"0x" + selector(f"{e}()").hex(): e for e in (
    "BadLock", "IdTaken", "WrongState", "DeadlinePassed", "DeadlineNotPassed", "WrongSecret", "TooEarly", "NoFallback",
    "NothingMinted", "TransferFailed", "FeeTooHigh", "NoTreasury", "PoolHotkeyNotOwned")}
# A call anyone may send (claim, reveal, deliver, refund, lockWithAuthorization) refused with these
# was made by someone else first. Gas is estimated on the pending block, so that call may not be mined yet.
_DONE = [k[2:] for k, n in ERRORS.items() if n in ("WrongState", "IdTaken")]


def done_by_another(e: Exception) -> bool:
    return any(x in str(e) for x in _DONE)


REVEALED = "0x" + keccak(text="Revealed(bytes32,bytes32,bytes32)").hex()
CLAIMED = "0x" + keccak(text="Claimed(bytes32,address,uint128,uint128,bytes32,bytes32)").hex()
LOCKED_BASE = "0x" + keccak(text="Locked(bytes32,address,address,address,uint128,uint64,bytes32)").hex()
REFUNDED_BASE = "0x" + keccak(text="Refunded(bytes32,address,uint128)").hex()
LOCKED_BT = "0x" + keccak(text="Locked(bytes32,address,uint8,uint16,bytes32,uint64,uint64)").hex()
DELIVERED_BT = "0x" + keccak(text="Delivered(bytes32,uint64,bool)").hex()
LOCK_TAO = "lockTao(bytes32,uint16,bytes32,bytes32,uint64,uint64)"  # hotkey 0: plain TAO
LOCK_ALPHA = "lockAlpha(bytes32,uint16,bytes32,bytes32,bytes32,uint64,uint64,uint64)"  # hotkey 0: plain alpha
LOCK_SIG = "lock(address,bytes32,address,uint128,uint64)"
LOCK_WITH_AUTH = "lockWithAuthorization(address,address,bytes32,address,uint128,uint64,uint256,uint8,bytes32,bytes32)"
CLAIM = "claim(bytes32,bytes32,bytes32)"
REVEAL = "reveal(bytes32,bytes32,bytes32)"
ZERO32 = bytes(32)

# Fixed deadlines used where step 3h plays every party itself. The services use the config's
# "timing" through plan() instead.
CUSTOMER_DEADLINE_S = 600
COUNTER_DEADLINE_S = 300
MARGIN_S = 180
SAFE_S = 60

TIMING = CONFIG["timing"]
BT_CONFIG = CONFIG.get("bittensor", {})
MAX_USD = CONFIG["limits"]["max_usd"]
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
                    chain: str = "base", owner: str | None = None) -> list:
    """The calls on `chain` that lock `amount` of `token` for `payee`: (to, signature, args, value in wei).
    With `owner` (the payer), an allowance a failed lock left is cleared first: USDT refuses to
    approve over one that is not zero."""
    addr, esc = dep["chains"][chain]["tokens"][token], escrow(dep, chain)
    lock = (esc, LOCK_SIG, (addr, b32(hashlock), payee, amount, deadline))
    if addr == NATIVE:
        return [(*lock, amount)]
    calls = [(addr, "approve(address,uint256)", (esc, amount), 0), (*lock, 0)]
    if owner and OUTSIDE[chain].call(addr, "allowance(address,address)", (owner, esc), ("uint256",)):
        calls.insert(0, (addr, "approve(address,uint256)", (esc, 0), 0))
    return calls


def new_secret() -> tuple[bytes, bytes]:
    """One side's secret and its hash (the hash is shared; the secret only once the trade is safe)."""
    s = secrets.token_bytes(32)
    return s, keccak(s)


def hash_of(secret: bytes) -> bytes:
    return keccak(secret)


def lock_hash(filler_hash: bytes, customer_hash: bytes) -> bytes:
    """The hash both locks of a trade are made under, from the two sides' hashes."""
    return keccak(b32(filler_hash) + b32(customer_hash))


def secrets_open(filler_secret: bytes, customer_secret: bytes) -> bytes:
    """The hash the two secrets open (HashEscrow.hashOf, HashPayIn.hashOf)."""
    return lock_hash(keccak(b32(filler_secret)), keccak(b32(customer_secret)))


# ---------- a customer's lock from a signed authorization (EIP-3009, as USDC has it) ----------

def signs_for(chain: str, token: str) -> bool:
    """Whether a customer can lock `token` on `chain` by signing (no transaction, no gas): the
    config lists the tokens with EIP-3009 there. Others it locks with its own transactions."""
    return token in CHAIN_CONFIG[chain].get("signed_tokens", [])


_domains: dict[tuple[str, str], tuple[str, str]] = {}


def token_domain(dep: dict, chain: str, token: str) -> dict:
    """The token's EIP-712 domain, read from the token (name and version)."""
    addr = dep["chains"][chain]["tokens"][token]
    if (chain, addr) not in _domains:
        ev = OUTSIDE[chain]
        name = ev.call(addr, "name()", (), ("string",))
        version = ev.call(addr, "version()", (), ("string",))
        if not name or not version:
            raise RuntimeError(f"{token} on {chain} gave no EIP-712 name and version")
        _domains[(chain, addr)] = (name, version)
    name, version = _domains[(chain, addr)]
    return {"name": name, "version": version, "chainId": CHAIN_CONFIG[chain]["chain_id"], "verifyingContract": addr}


def lock_nonce(hashlock: bytes, payee: str, deadline: int) -> bytes:
    """HashEscrow.lockNonce: the authorization's nonce names the lock it may make."""
    return keccak(encode(["bytes32", "address", "uint64"], [b32(hashlock), payee, deadline]))


def authorization(dep: dict, chain: str, token: str, payer: str, hashlock: bytes, payee: str, amount: int,
                  deadline: int, valid_before: int) -> dict:
    """The EIP-712 typed data a customer signs (eth_signTypedData_v4) to lock `amount` of `token` for
    `payee` under `hashlock` until `deadline`: a ReceiveWithAuthorization to the escrow, which only
    the escrow can carry out, and only as that lock."""
    return {
        "types": {
            "EIP712Domain": [{"name": "name", "type": "string"}, {"name": "version", "type": "string"},
                             {"name": "chainId", "type": "uint256"}, {"name": "verifyingContract", "type": "address"}],
            "ReceiveWithAuthorization": [
                {"name": "from", "type": "address"}, {"name": "to", "type": "address"},
                {"name": "value", "type": "uint256"}, {"name": "validAfter", "type": "uint256"},
                {"name": "validBefore", "type": "uint256"}, {"name": "nonce", "type": "bytes32"}]},
        "primaryType": "ReceiveWithAuthorization",
        "domain": token_domain(dep, chain, token),
        "message": {"from": payer, "to": escrow(dep, chain), "value": int(amount), "validAfter": 0,
                    "validBefore": int(valid_before), "nonce": hx(lock_nonce(hashlock, payee, deadline))},
    }


def sign_authorization(acct, typed: dict) -> dict:
    """Signs the typed data with a local key: {"v", "r", "s"}."""
    from eth_account import Account
    from eth_account.messages import encode_typed_data
    sig = Account.sign_message(encode_typed_data(full_message=typed), acct.key)
    return {"v": sig.v, "r": hx(sig.r.to_bytes(32, "big")), "s": hx(sig.s.to_bytes(32, "big"))}


def split_signature(signature: str) -> dict:
    """A 65-byte signature (0x r ‖ s ‖ v, as wallets give it) as {"v", "r", "s"}."""
    b = bytes.fromhex(signature[2:] if signature.startswith("0x") else signature)
    if len(b) != 65:
        raise ValueError("a signature is 65 bytes")
    v = b[64] if b[64] >= 27 else b[64] + 27
    return {"v": v, "r": hx(b[:32]), "s": hx(b[32:64])}


def authorization_signer(typed: dict, sig: dict) -> str:
    """The address that signed the typed data (lowercase)."""
    from eth_account import Account
    from eth_account.messages import encode_typed_data
    r, s_ = int(sig["r"], 16), int(sig["s"], 16)
    return Account.recover_message(encode_typed_data(full_message=typed), vrs=(int(sig["v"]), r, s_)).lower()


def lock_with_authorization_call(dep: dict, chain: str, token: str, payer: str, hashlock: bytes, payee: str,
                                 amount: int, deadline: int, valid_before: int, sig: dict) -> tuple:
    """The call anyone sends to make the customer's lock from its signature: (to, signature, args)."""
    return (escrow(dep, chain), LOCK_WITH_AUTH,
            (dep["chains"][chain]["tokens"][token], payer, b32(hashlock), payee, amount, deadline, valid_before,
             int(sig["v"]), b32(sig["r"]), b32(sig["s"])))


def lock_id(locker: str, hashlock: bytes) -> bytes:
    """A HashPayIn lock's id on Bittensor."""
    return keccak(encode(["address", "bytes32"], [locker, b32(hashlock)]))


def escrow_id(payer: str, token: str, hashlock: bytes) -> bytes:
    """A HashEscrow lock's id: its payer, the token's address (NATIVE for the chain's own coin) and
    the hashlock, so no lock in another token can take it."""
    return keccak(encode(["address", "address", "bytes32"], [payer, token, b32(hashlock)]))


def token_address(dep: dict, chain: str, token: str) -> str:
    return dep["chains"][chain]["tokens"][token]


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


def owed(dep: dict, lid: bytes, chain: str = "base") -> int:
    """What a claimed escrow lock still owes its payee (the token refused it at the claim)."""
    return OUTSIDE[chain].call(escrow(dep, chain), "owed(bytes32)", (b32(lid),), ("uint256",)) or 0


def bt_lock(dep: dict, lid: bytes) -> dict:
    r = BT.call(dep["hashpayin"], "locks(bytes32)", (b32(lid),), BT_LOCK)
    if r is None:  # locks() never reverts: the node did not answer
        raise RuntimeError("could not read the lock on Bittensor")
    keys = ("kind", "state", "netuid", "locker", "deadline", "amount", "min_gamma", "revealed_at", "locked_at",
            "hashlock", "coldkey", "hotkey", "stake_hotkey", "registration")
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
        return None if registered else "the hotkey to stake on is not registered on Bittensor; leave it empty to stake on the subnet owner's hotkey"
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
        # A public RPC spreads calls over nodes: the one answering may be a block or two behind the
        # one that gave the head, or keep less history than the others. It refuses the range, so
        # ask again: another node, or the same one caught up, answers.
        if not any(m in str(r["error"]) for m in ("beyond current head", "pruned history")) or i == 5:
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
    """The newest log of the chain's contract that matches `topics` (a lock's events),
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


def revealed_secrets(dep: dict, lid: bytes, from_block: int | None = None) -> tuple[bytes, bytes] | None:
    """The two secrets a Bittensor lock was revealed with, read from the chain (None if not revealed)."""
    lg = last_log(dep, "bittensor", [REVEALED, hx(b32(lid))], from_block)
    return tuple(decode(["bytes32", "bytes32"], bytes.fromhex(lg["data"][2:]))) if lg else None


def delivery(dep: dict, lid: bytes, from_block: int | None = None) -> dict | None:
    """A Bittensor lock's delivery, read from the chain: amount, whether plain, block (None if not yet)."""
    lg = last_log(dep, "bittensor", [DELIVERED_BT, hx(b32(lid))], from_block)
    if not lg:
        return None
    data = bytes.fromhex(lg["data"][2:])
    return {"out": int.from_bytes(data[:32], "big"), "plain": bool(data[63]), "block": int(lg["blockNumber"], 16)}


def claimed_secrets(dep: dict, lid: bytes, chain: str = "base", from_block: int | None = None) \
        -> tuple[bytes, bytes] | None:
    """The two secrets a claim on `chain` published (None if not claimed)."""
    lg = last_log(dep, chain, [CLAIMED, hx(b32(lid))], from_block)
    if not lg:
        return None
    return tuple(decode(["uint128", "uint128", "bytes32", "bytes32"], bytes.fromhex(lg["data"][2:]))[2:])


# ---------- checks a party makes before acting ----------

def check_base_lock(dep: dict, lid: bytes, payee: str, token: str, amount: int, hashlock: bytes, min_left_s: int,
                    settled_ok: bool = False, chain: str = "base", min_deadline: int | None = None,
                    max_left_s: int | None = None) -> str | None:
    """None if the Base lock pays `payee` exactly `amount` of `token` under `hashlock` and is open for at
    least `min_left_s` more seconds (and until at least `min_deadline`, if given: a filler's lock
    must outlive the customer's); otherwise what is wrong. An observer (the gateway) passes
    settled_ok: a lock already claimed or refunded is then checked for its terms only. With
    `max_left_s`, a deadline further off than that is refused: locking against it would tie up
    our own lock as long (plan's max_customer_left)."""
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
    if min_deadline is not None and lk["deadline"] < min_deadline:
        return f"the {chain} lock ends too soon after the customer's"
    if max_left_s is not None and not lk["settled"] and lk["deadline"] > base_now(chain) + max_left_s:
        return f"the {chain} lock's deadline is too far off"
    return None


def check_bt_lock(dep: dict, lid: bytes, want: dict, min_left_s: int, min_deadline: int | None = None,
                  progressed_ok: bool = False, max_left_s: int | None = None) -> str | None:
    """None if the Bittensor lock is open, under the right hash, delivers what `want` describes
    and is open for at least `min_left_s` more seconds (and until at least `min_deadline`, if
    given: a filler's lock must outlive the customer's).
    `want`: kind, netuid, coldkey, hashlock, and as the kind needs: hotkey, stake_hotkey,
    min_amount, min_gamma. An observer passes progressed_ok: a lock already revealed or
    delivered is then checked for its terms only. `max_left_s`: as for check_base_lock."""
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
    if min_deadline is not None and lk["deadline"] < min_deadline:
        return "the Bittensor lock ends too soon after the customer's"
    if max_left_s is not None and not moved_on and lk["deadline"] > bt_now() + max_left_s:
        return "the Bittensor lock's deadline is too far off"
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


# ---------- the two legs of a trade, deadlines, finality ----------
#
# Each trade has the customer's lock on chain A and the other side's (the counter lock) on chain B:
# a pay-in locks the coin on the outside chain (A) and TAO or alpha on Bittensor (B); a cash-out the
# other way round. Order: the customer locks on A; the filler, once that lock is final, locks on B
# for longer; the customer, once that lock is final and right, hands over its secret; the filler
# takes A with both secrets (publishing them), then completes B for the customer, as anyone may.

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
    """Chains and times of an order's two legs.

    sign_s         a signed authorization is good for this long: the filler sends it at once
    lock_by        the filler must lock B within this of the customer's lock on A being made
    release        the customer hands over its secret within this of the filler's lock being final
    claim          the filler takes A within this of the customer's secret
    customer_life  the customer's lock lasts this from when it is made (or signed): the whole trade
    margin         the filler's lock lasts at least this past the customer's: once the filler takes
                   A (publishing both secrets, at the latest at A's deadline), anyone has this long
                   to complete B for the customer, through halts of chain B
    max_customer_left  the furthest a customer's lock may end, counted when it is checked: a
                   filler locks no longer than it needs to against it
    """
    a_chain, b_chain = (o["chain"], "bittensor") if o["kind"] == "pay_in" else ("bittensor", o["chain"])
    ta, tb, step = timing(a_chain), timing(b_chain), TIMING["step_s"]
    lock_by, release, claim = 3 * step, tb["window_s"], ta["claim_s"]
    life = step + lock_by + release + claim + ta["safe_s"]
    return {"a": a_chain, "b": b_chain, "step": step, "sign_s": step, "lock_by": lock_by, "release": release,
            "claim": claim, "customer_life": life, "max_customer_left": life + 2 * step,
            "margin": tb["margin_s"], "safe": tb["safe_s"]}


def counter_deadline(o: dict, customer_deadline: int) -> int:
    """The deadline a filler gives its lock on B: the customer's on A plus the margin, and a little."""
    p = plan(o)
    return customer_deadline + p["margin"] + p["safe"]


def legs(dep: dict, o: dict) -> dict:
    """The customer's lock and the counter lock of an awarded order: chain, locker, id."""
    a, h, chain = o["award"], b32(o["hashlock"]), o["chain"]
    if o["kind"] == "pay_in":
        customer = {"chain": chain, "locker": o["buyer"]}
        counter = {"chain": "bittensor", "locker": a["locker"]}
    else:
        customer = {"chain": "bittensor", "locker": o["seller"]}
        counter = {"chain": chain, "locker": a["payer"]}
    for leg in (customer, counter):
        leg["id"] = lock_id(leg["locker"], h) if leg["chain"] == "bittensor" else \
            escrow_id(leg["locker"], token_address(dep, chain, o["token"]), h)
    return {"customer": customer, "counter": counter}


def usd_to_rao(usd6_: int) -> int:
    return usd6_ * RAO_PER_TAO * RAO_PER_TAO // (10**6 * prices.tao_usd())


def native_wei(chain: str, usd6_: int) -> int:
    """`usd6_` millionths of a dollar in wei of `chain`'s native coin (TAO on Bittensor), in whole gwei."""
    if chain == "bittensor":
        return max(usd_to_rao(usd6_), 1) * GWEI
    return max(from_usd6(CHAIN_CONFIG[chain]["native"], usd6_, chain) // GWEI, 1) * GWEI


def try_send(acct, chain: str, to: str, sig: str, args: tuple, send_lock=None) -> dict | None:
    """Sends a call anyone may make (claim, reveal, deliver, refund, lockWithAuthorization) if it would
    succeed now, else None: someone else may have made it first."""
    from contextlib import nullcontext
    ev = evm(chain)
    with send_lock or nullcontext():
        if call_error(ev, to, acct.address, sig, args):
            return None
        try:
            return ev.tx(acct, to, sig, args)
        except RuntimeError as e:
            if done_by_another(e):
                return None
            raise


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
