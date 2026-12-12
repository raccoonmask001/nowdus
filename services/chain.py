"""Chain access for the nowdus client and services: the Bittensor chain's EVM, its precompiles, the
outside EVM chains from the config, and ss58 addresses.

The test helpers in scripts/lib/nowdus.py build on this module, and the client installed from PyPI
ships it.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path

from common import CONFIG, HEADERS, PACKAGED, ROOT
from eth_abi import decode, encode
from eth_account import Account
from eth_utils import keccak, to_checksum_address

RAO = 10**9  # rao per TAO, and gamma units per gamma
WEI_PER_RAO = 10**9

# Precompiles of the Bittensor chain's EVM.
SUBNET = "0x0000000000000000000000000000000000000803"
NEURON = "0x0000000000000000000000000000000000000804"
STAKING = "0x0000000000000000000000000000000000000805"
ALPHA = "0x0000000000000000000000000000000000000808"
ADDRESS_MAPPING = "0x000000000000000000000000000000000000080C"
GAMMA = "0x0000000000000000000000000000000000000814"

ARTIFACTS = ROOT / "contracts" / "out"
# Bittensor wallets: the repository's own in .wallets; installed, the usual place (or BT_WALLET_PATH).
WALLETS = (Path(os.environ.get("BT_WALLET_PATH") or "~/.bittensor/wallets").expanduser() if PACKAGED
           else ROOT / ".wallets")


# ---------- ss58 addresses ----------

_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
SS58_FORMAT = 42


def _b58encode(b: bytes) -> str:
    n, s = int.from_bytes(b, "big"), ""
    while n:
        n, r = divmod(n, 58)
        s = _B58[r] + s
    return "1" * (len(b) - len(b.lstrip(b"\0"))) + s


def _b58decode(s: str) -> bytes:
    n = 0
    for ch in s:
        if ch not in _B58:
            raise ValueError(f"not base58: {s!r}")
        n = n * 58 + _B58.index(ch)
    return b"\0" * (len(s) - len(s.lstrip("1"))) + n.to_bytes((n.bit_length() + 7) // 8, "big")


def _ss58_sum(data: bytes) -> bytes:
    return hashlib.blake2b(b"SS58PRE" + data, digest_size=64).digest()[:2]


def ss58_encode(key: bytes, ss58_format: int = SS58_FORMAT) -> str:
    """The ss58 address of a 32-byte public key."""
    if len(key) != 32 or not 0 <= ss58_format < 64:
        raise ValueError("ss58_encode takes a 32-byte key and a format below 64")
    data = bytes([ss58_format]) + key
    return _b58encode(data + _ss58_sum(data))


def ss58_decode(address: str) -> bytes:
    """The 32-byte public key of an ss58 address of any format; ValueError if its checksum fails."""
    raw = _b58decode(address)
    head = 2 if raw[:1] and raw[0] & 0x40 else 1
    if len(raw) != head + 34 or raw[0] & 0x80:
        raise ValueError(f"not an ss58 address of a 32-byte key: {address!r}")
    if _ss58_sum(raw[:-2]) != raw[-2:]:
        raise ValueError(f"bad ss58 checksum: {address!r}")
    return raw[head:-2]


def pub(ss58: str) -> bytes:
    return ss58_decode(ss58)


def h160_to_ss58(address: str) -> str:
    """The Bittensor account that mirrors an EVM address: ss58(blake2_256("evm:" + address))."""
    a = bytes.fromhex(address.removeprefix("0x"))
    if len(a) != 20:
        raise ValueError(f"not an EVM address: {address!r}")
    return ss58_encode(hashlib.blake2b(b"evm:" + a, digest_size=32).digest())


def ss58_of(wallet: str, hotkey: str | None = None) -> str:
    """The ss58 address of a local wallet's coldkey, or of one of its hotkeys."""
    f = WALLETS / wallet / ("hotkeys/" + hotkey + "pub.txt" if hotkey else "coldkeypub.txt")
    return json.loads(f.read_text())["ss58Address"]


# ---------- EVM chains ----------

def selector(sig: str) -> bytes:
    return keccak(text=sig)[:4]


def calldata(sig: str, args: tuple = ()) -> bytes:
    types = sig[sig.index("(") + 1:-1]
    types_list = [t for t in types.split(",") if t] if types else []
    return selector(sig) + encode(types_list, list(args))


def event_topic(sig: str) -> str:
    return "0x" + keccak(text=sig).hex()


def logs_of(rc: dict, sig: str, data_types: list[str]) -> list[tuple]:
    t = event_topic(sig)
    return [decode(data_types, bytes.fromhex(x["data"][2:])) for x in rc["logs"] if x["topics"][0] == t]


def artifact(name: str) -> dict:
    return json.loads((ARTIFACTS / f"{name}.sol" / f"{name}.json").read_text())


def post_json(url: str, body, tries: int = 8):
    """POST a JSON-RPC body and read the answer. A public node answers 429 (or 502-504) when it
    is busy or a client asks too often: wait, as long as it says if it says, and try again."""
    data = json.dumps(body).encode()
    for i in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, data, HEADERS), timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code not in (429, 502, 503, 504) or i == tries - 1:
                raise
            wait = e.headers.get("Retry-After", "")
            time.sleep(min(float(wait), 30) if wait.replace(".", "", 1).isdigit() else min(2 ** i, 20))
        except (urllib.error.URLError, ConnectionError):  # a node (or the local pacer) restarting
            if i >= 3:
                raise
            time.sleep(1 + i)


class Evm:
    """JSON-RPC access to one EVM chain: the Bittensor chain's EVM, or an outside chain."""

    def __init__(self, url: str, base_fee_only: bool = False):
        self.url = url
        # Subtensor charges gas at the block's base fee; the receipt's effectiveGasPrice
        # shows the signed price, which is higher than what the sender pays.
        self.base_fee_only = base_fee_only
        self.sent: dict[str, int] = {}  # the last nonce this process sent, by address

    def rpc(self, method: str, params: list) -> dict:
        return post_json(self.url, {"jsonrpc": "2.0", "id": 1, "method": method, "params": params})

    def rpc_result(self, method: str, params: list):
        r = self.rpc(method, params)
        if "error" in r:
            raise RuntimeError(f"{method}: {r['error']}")
        return r["result"]

    def block_number(self) -> int:
        return int(self.rpc_result("eth_blockNumber", []), 16)

    def call(self, to: str, sig: str, args: tuple = (), out: tuple = (), sender: str | None = None,
             block: int | None = None):
        """eth_call; None if it reverts."""
        tx = {"to": to, "data": "0x" + calldata(sig, args).hex()}
        if sender:
            tx["from"] = sender
        r = self.rpc("eth_call", [tx, hex(block) if block is not None else "latest"])
        if "error" in r:
            return None
        res = decode(list(out), bytes.fromhex(r["result"][2:]))
        return res[0] if len(out) == 1 else res

    def call_many(self, calls: list[tuple], chunk: int = 100) -> list:
        """Many eth_calls in few batch requests. Each call is (to, sig, args, out); None for a revert."""
        got = {}
        for start in range(0, len(calls), chunk):
            body = [{"jsonrpc": "2.0", "id": start + i, "method": "eth_call",
                     "params": [{"to": to, "data": "0x" + calldata(sig, args).hex()}, "latest"]}
                    for i, (to, sig, args, _) in enumerate(calls[start:start + chunk])]
            got.update({x["id"]: x for x in post_json(self.url, body)})
        res = []
        for i, (*_, out) in enumerate(calls):
            r = got.get(i, {})
            if "result" not in r:
                res.append(None)
                continue
            v = decode(list(out), bytes.fromhex(r["result"][2:]))
            res.append(v[0] if len(out) == 1 else v)
        return res

    def balance_wei(self, addr: str) -> int:
        return int(self.rpc_result("eth_getBalance", [addr, "latest"]), 16)

    def tip_wei(self) -> int:
        """The chain's suggested priority fee, at most 1 gwei; 1 gwei if it has none to give."""
        r = self.rpc("eth_maxPriorityFeePerGas", [])
        return min(int(r["result"], 16), 10**9) if r.get("result") else 10**9

    def receipt(self, txh: str) -> dict | None:
        rc = self.rpc_result("eth_getTransactionReceipt", [txh])
        if rc:
            rc["status_ok"] = int(rc["status"], 16) == 1
            rc["gas"] = int(rc["gasUsed"], 16)
            rc["block"] = int(rc["blockNumber"], 16)
            price = int(rc.get("effectiveGasPrice", "0x0"), 16)
            if self.base_fee_only:
                blk = self.rpc_result("eth_getBlockByNumber", [rc["blockNumber"], False])
                price = int(blk.get("baseFeePerGas", "0x0"), 16)
            rc["fee_wei"] = rc["gas"] * price
        return rc

    def send(self, acct, to: str | None, data: bytes = b"", value_wei: int = 0, gas: int | None = None) -> dict:
        """Sign and send a transaction; wait for its receipt. `gas` skips estimation (needed
        for calls expected to revert: subtensor's eth_estimateGas rejects any revert)."""
        chain_id = int(self.rpc_result("eth_chainId", []), 16)
        nonce = int(self.rpc_result("eth_getTransactionCount", [acct.address, "pending"]), 16)
        # A public RPC spreads calls over several nodes, and one may not have seen our last
        # transaction yet: never reuse a nonce this process has sent.
        nonce = max(nonce, self.sent.get(acct.address, -1) + 1)
        if self.base_fee_only:
            gas_price = int(self.rpc_result("eth_gasPrice", []), 16) * 2
        else:
            # anvil suggests the last price paid, so doubling its suggestion compounds with every
            # transaction; pay twice the base fee plus the chain's suggested tip (at most 1 gwei)
            # instead. A fixed 1 gwei tip costs a hundred times the going price on Base or Arbitrum.
            latest = self.rpc_result("eth_getBlockByNumber", ["latest", False])
            gas_price = int(latest.get("baseFeePerGas", "0x0"), 16) * 2 + self.tip_wei()
        tx = {"from": acct.address, "data": "0x" + data.hex(), "value": hex(value_wei)}
        if to:
            tx["to"] = to
        if gas is None:
            est = self.rpc("eth_estimateGas", [tx])
            if "error" in est:
                raise RuntimeError(f"eth_estimateGas: {est['error']}")
            gas = int(int(est["result"], 16) * 1.3)
        for _ in range(4):
            unsigned = {"chainId": chain_id, "nonce": nonce, "gas": gas, "gasPrice": gas_price,
                        "value": value_wei, "data": data}
            if to:
                unsigned["to"] = to_checksum_address(to)
            signed = Account.sign_transaction(unsigned, acct.key)
            raw = getattr(signed, "raw_transaction", None) or signed.rawTransaction
            r = self.rpc("eth_sendRawTransaction", ["0x" + raw.hex()])
            err = str(r.get("error", "")).lower()
            if "nonce too low" in err:  # the node that gave the nonce was behind: take the next one
                m = re.search(r"next nonce (\d+)", err)
                nonce = max(nonce + 1, int(m.group(1)) if m else 0)
                continue
            if err and "known" not in err:  # known: a retried send that got there
                raise RuntimeError(f"eth_sendRawTransaction: {r['error']}")
            break
        else:
            raise RuntimeError(f"eth_sendRawTransaction: {r['error']}")
        txh = "0x" + keccak(bytes(raw)).hex()
        self.sent[acct.address] = nonce
        end, pause = time.time() + 120, 0.25
        while time.time() < end:
            rc = self.receipt(txh)
            if rc:
                return rc
            time.sleep(pause)
            pause = min(pause * 1.5, 2)  # a public node rate-limits a client that asks too often
        self.sent.pop(acct.address, None)  # it may have been dropped: let the node say the nonce again
        raise RuntimeError(f"no receipt for {txh}")

    def tx(self, acct, to: str, sig: str, args: tuple = (), value_wei: int = 0, gas: int | None = None) -> dict:
        return self.send(acct, to, calldata(sig, args), value_wei=value_wei, gas=gas)

    def deploy(self, acct, name: str, ctor_types: list[str], ctor_args: list, gas: int | None = None) -> dict:
        code = bytes.fromhex(artifact(name)["bytecode"]["object"][2:])
        return self.send(acct, None, code + encode(ctor_types, ctor_args), gas=gas)


BT = Evm(CONFIG["bittensor_rpc"], base_fee_only=True)  # the Bittensor chain's EVM
# The same node over websocket, for the Bittensor SDK (validators, the metagraph).
WS = CONFIG.get("bittensor_ws") or re.sub(r"^http", "ws", CONFIG["bittensor_rpc"])
CHAIN_CONFIG = CONFIG["chains"]  # the outside EVM chains: Base, Arbitrum, BSC, ...
OUTSIDE = {name: Evm(c["rpc"]) for name, c in CHAIN_CONFIG.items()}


def eth_call(to: str, sig: str, args: tuple = (), out: tuple = (), sender: str | None = None,
             block: int | None = None):
    return BT.call(to, sig, args, out, sender, block)


# ---------- precompile views ----------

def gamma_deposit(netuid: int, hotkey: bytes) -> dict:
    r = eth_call(GAMMA, "getGammaDeposit(uint16,bytes32)", (netuid, hotkey),
                 ("bool", "bytes32", "uint64", "bool", "uint64", "uint64"))
    exists, coldkey, balance, has_cap, cap, spendable = r
    return {"exists": exists, "coldkey": coldkey, "balance": balance, "has_cap": has_cap,
            "cap": cap, "spendable": spendable}


def gamma_spent(netuid: int, service: bytes, hotkey: bytes) -> int:
    return eth_call(GAMMA, "getGammaSpent(uint16,bytes32,bytes32)", (netuid, service, hotkey), ("uint64",))


def sim_mint_gamma(netuid: int, rao: int):
    return eth_call(GAMMA, "simMintGamma(uint16,uint64)", (netuid, rao), ("uint64", "uint64", "uint64"))


def sim_mint_gamma_with_stake(netuid: int, alpha: int):
    return eth_call(GAMMA, "simMintGammaWithStake(uint16,uint64)", (netuid, alpha), ("uint64", "uint64", "uint64"))


def sim_sell_alpha(netuid: int, alpha: int) -> int:
    """TAO (rao) the pool would pay for `alpha` now."""
    return eth_call(ALPHA, "simSwapAlphaForTao(uint16,uint64)", (netuid, alpha), ("uint256",))


def subnet_gamma_on(netuid: int) -> bool:
    return bool(eth_call(GAMMA, "getGammaEnabled()", (), ("bool",))) and bool(
        eth_call(SUBNET, "getSubnetGammaEnabled(uint16)", (netuid,), ("bool",)))


def hotkey_owner(hotkey: bytes):
    return eth_call(STAKING, "getHotkeyOwner(bytes32)", (hotkey,), ("bool", "bytes32"))


def mapped_account(addr: str) -> bytes:
    return eth_call(ADDRESS_MAPPING, "addressMapping(address)", (addr,), ("bytes32",))


def stake_of(hotkey: bytes, coldkey: bytes, netuid: int, block: int | None = None) -> int:
    return eth_call(STAKING, "getStake(bytes32,bytes32,uint256)", (hotkey, coldkey, netuid), ("uint256",),
                    block=block)


def pool_at(netuid: int, block: int) -> dict:
    """The subnet pool's reserves and volume at a block."""
    return {"tao_in": eth_call(ALPHA, "getTaoInPool(uint16)", (netuid,), ("uint64",), block=block),
            "alpha_in": eth_call(ALPHA, "getAlphaInPool(uint16)", (netuid,), ("uint64",), block=block),
            "volume": eth_call(ALPHA, "getSubnetVolume(uint16)", (netuid,), ("uint256",), block=block)}


# ---------- Subtensor storage, read over the same JSON-RPC ----------

_M = 2**64 - 1
_P1, _P2, _P3, _P4, _P5 = (11400714785074694791, 14029467366897019727, 1609587929392839161, 9650029242287828579,
                           2870177450012600261)


def _rotl(x: int, r: int) -> int:
    return ((x << r) | (x >> (64 - r))) & _M


def _round(acc: int, lane: int) -> int:
    return (_rotl((acc + lane * _P2) & _M, 31) * _P1) & _M


def _xxh64(data: bytes, seed: int) -> int:
    n, i = len(data), 0
    if n >= 32:
        v = [(seed + _P1 + _P2) & _M, (seed + _P2) & _M, seed, (seed - _P1) & _M]
        while i + 32 <= n:
            for j in range(4):
                v[j] = _round(v[j], int.from_bytes(data[i + 8 * j:i + 8 * j + 8], "little"))
            i += 32
        h = (_rotl(v[0], 1) + _rotl(v[1], 7) + _rotl(v[2], 12) + _rotl(v[3], 18)) & _M
        for x in v:
            h = (((h ^ _round(0, x)) * _P1) + _P4) & _M
    else:
        h = (seed + _P5) & _M
    h = (h + n) & _M
    while i + 8 <= n:
        h = ((_rotl(h ^ _round(0, int.from_bytes(data[i:i + 8], "little")), 27) * _P1) + _P4) & _M
        i += 8
    if i + 4 <= n:
        h = ((_rotl(h ^ (int.from_bytes(data[i:i + 4], "little") * _P1 & _M), 23) * _P2) + _P3) & _M
        i += 4
    while i < n:
        h = (_rotl(h ^ (data[i] * _P5 & _M), 11) * _P1) & _M
        i += 1
    h = ((h ^ (h >> 33)) * _P2) & _M
    h = ((h ^ (h >> 29)) * _P3) & _M
    return h ^ (h >> 32)


def twox128(data: bytes) -> bytes:
    return _xxh64(data, 0).to_bytes(8, "little") + _xxh64(data, 1).to_bytes(8, "little")


def storage(pallet: str, item: str, key: bytes = b"", block: int | None = None) -> bytes | None:
    """A storage value of the Bittensor chain, SCALE-encoded; `key` is a map's hashed key. At
    `block` if given, else now."""
    k = twox128(pallet.encode()) + twox128(item.encode()) + key
    params = ["0x" + k.hex()] + ([BT.rpc_result("chain_getBlockHash", [block])] if block is not None else [])
    r = BT.rpc_result("state_getStorage", params)
    return None if r is None else bytes.fromhex(r[2:])


def _compact(b: bytes) -> tuple[int, int]:
    """A SCALE compact integer at the start of `b`: (value, bytes it took)."""
    mode = b[0] & 3
    if mode < 3:
        size = (1, 2, 4)[mode]
        return int.from_bytes(b[:size], "little") >> 2, size
    size = (b[0] >> 2) + 4
    return int.from_bytes(b[1:1 + size], "little"), 1 + size


def staking_hotkeys(coldkey: bytes) -> list[bytes]:
    """The hotkeys a coldkey has stake on (SubtensorModule.StakingHotkeys)."""
    raw = storage("SubtensorModule", "StakingHotkeys", hashlib.blake2b(coldkey, digest_size=16).digest() + coldkey)
    if not raw:
        return []
    n, at = _compact(raw)
    return [raw[at + 32 * i:at + 32 * (i + 1)] for i in range(n)]


def netuids() -> list[int]:
    """Every subnet's netuid (the keys of SubtensorModule.NetworksAdded, an Identity-hashed map)."""
    prefix = "0x" + (twox128(b"SubtensorModule") + twox128(b"NetworksAdded")).hex()
    out, start = [], None
    while True:
        keys = BT.rpc_result("state_getKeysPaged", [prefix, 1000, start]) or []
        out += [int.from_bytes(bytes.fromhex(k[len(prefix):]), "little") for k in keys]
        if len(keys) < 1000:
            return sorted(out)
        start = keys[-1]


def storage_many(pallet: str, item: str, keys: list[bytes]) -> list[bytes | None]:
    """Many values of one storage item at once, in the order of `keys`: state_getStorage calls in
    JSON-RPC batches (a public node fails state_queryStorageAt now and then, and counts a batch as
    one request)."""
    prefix = twox128(pallet.encode()) + twox128(item.encode())
    full = ["0x" + (prefix + k).hex() for k in keys]
    out: list[bytes | None] = []
    for i in range(0, len(full), 100):
        body = [{"jsonrpc": "2.0", "id": n, "method": "state_getStorage", "params": [k]}
                for n, k in enumerate(full[i:i + 100])]
        got = {x.get("id"): x for x in post_json(BT.url, body)}
        for n in range(len(body)):
            r = got.get(n) or {"error": "no answer"}
            if "error" in r:
                raise RuntimeError(f"state_getStorage: {r['error']}")
            out.append(bytes.fromhex(r["result"][2:]) if r.get("result") else None)
    return out


# Others may open a Gamma deposit for a coldkey only while it holds fewer than this, on all subnets
# together (the runtime's MAX_THIRD_PARTY_GAMMA_DEPOSITS). A pay-in to a new hotkey opens one.
MAX_THIRD_PARTY_GAMMA_DEPOSITS = 32


def gamma_deposit_count(coldkey: bytes) -> int:
    """How many Gamma deposits a coldkey holds, on every subnet (SubtensorModule.ColdkeyGammaHotkeys)."""
    tail = hashlib.blake2b(coldkey, digest_size=16).digest() + coldkey
    vals = storage_many("SubtensorModule", "ColdkeyGammaHotkeys", [n.to_bytes(2, "little") + tail for n in netuids()])
    return sum(_compact(v)[0] for v in vals if v)


def total_networks() -> int:
    raw = storage("SubtensorModule", "TotalNetworks")
    return int.from_bytes(raw, "little") if raw else 0
