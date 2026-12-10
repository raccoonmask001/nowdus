"""Shared helpers for the nowdus prototype tests (local chain only)."""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import time
import urllib.request
from pathlib import Path

from eth_abi import decode, encode
from eth_account import Account
from eth_utils import keccak, to_checksum_address

from bittensor.evm.addresses import h160_to_ss58, ss58_to_pubkey

ROOT = Path(__file__).resolve().parents[2]
RPC = "http://127.0.0.1:19944"
WS = "ws://127.0.0.1:19944"
WALLETS = ROOT / ".wallets"
EVM_KEYS = WALLETS / "evm"
ARTIFACTS = ROOT / "contracts" / "out"
BTCLI = str(ROOT / ".venv" / "bin" / "btcli")

TAO_USD_PRICE = 400_000_000_000  # 400 USD per TAO, in gamma units
RAO = 10**9  # rao per TAO, and gamma units per gamma
WEI_PER_RAO = 10**9

GAMMA = "0x0000000000000000000000000000000000000814"
NEURON = "0x0000000000000000000000000000000000000804"
STAKING = "0x0000000000000000000000000000000000000805"
ADDRESS_MAPPING = "0x000000000000000000000000000000000000080C"
SUBNET = "0x0000000000000000000000000000000000000803"

_ENV = {**os.environ, "BT_WALLET_PATH": str(WALLETS), "BT_NETWORK": WS}


# ---------- output ----------

def say(msg: str = "") -> None:
    print(msg, flush=True)


def section(title: str) -> None:
    say(f"\n== {title}")


class CheckFailed(Exception):
    pass


def check(ok: bool, what: str) -> None:
    say(f"  [{'ok' if ok else 'FAIL'}] {what}")
    if not ok:
        raise CheckFailed(what)


def gamma_str(units: int) -> str:
    return f"{units / RAO:,.9f}".rstrip("0").rstrip(".")


# ---------- btcli ----------

SHIELD_NOT_INCLUDED = ("shielded inner expiration is not yet finalized", "ShieldInnerExpired")


def btcli(*args: str, json_out: bool = False, check_rc: bool = True) -> str | dict | list:
    cmd = [BTCLI] + (["--json"] if json_out else []) + list(args)
    for _ in range(3):
        p = subprocess.run(cmd, env=_ENV, capture_output=True, text=True)
        # On the fast-block localnet a MEV-shielded call sometimes is not included before its
        # deadline. The SDK only reports this after checking it was not included: safe to resend.
        if not any(s in p.stdout + p.stderr for s in SHIELD_NOT_INCLUDED):
            break
        say("  (shielded call not included before its deadline; resending)")
    if check_rc and p.returncode != 0:
        raise RuntimeError(f"btcli {' '.join(args)} failed:\n{p.stdout}\n{p.stderr}")
    if json_out:
        return json.loads(p.stdout) if p.stdout.strip() else {}
    return p.stdout + p.stderr


def btcli_try(*args: str) -> tuple[bool, str]:
    p = subprocess.run([BTCLI] + list(args), env=_ENV, capture_output=True, text=True)
    return p.returncode == 0, p.stdout + p.stderr


def ss58_of(wallet: str, hotkey: str | None = None) -> str:
    f = WALLETS / wallet / ("hotkeys/" + hotkey + "pub.txt" if hotkey else "coldkeypub.txt")
    return json.loads(f.read_text())["ss58Address"]


def pub(ss58: str) -> bytes:
    return bytes.fromhex(ss58_to_pubkey(ss58)[2:])


def ensure_wallet(name: str, fund_tao: float = 0) -> str:
    if not (WALLETS / name / "coldkeypub.txt").exists():
        btcli("wallet", "create", "-w", name, "-H", "default", "--no-password")
    if fund_tao:
        btcli("tx", "transfer", "--dest", ss58_of(name), "--amount-tao", str(fund_tao), "-w", "alice", "-y")
    return ss58_of(name)


def ensure_hotkey(wallet: str, hotkey: str) -> str:
    if not (WALLETS / wallet / "hotkeys" / (hotkey + "pub.txt")).exists():
        btcli("wallet", "new-hotkey", "-w", wallet, "-H", hotkey)
    return ss58_of(wallet, hotkey)


def feed_price() -> None:
    btcli("call", "SubtensorModule.feed_tao_usd_price", "--args",
          json.dumps({"price": TAO_USD_PRICE}), "-w", "oracle", "-y")


def price_age() -> int:
    return int(btcli("query", "tao-usd-price", json_out=True)["blocks_since_last_feed"])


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
    return [decode(data_types, bytes.fromhex(l["data"][2:])) for l in rc["logs"] if l["topics"][0] == t]


def artifact(name: str) -> dict:
    return json.loads((ARTIFACTS / f"{name}.sol" / f"{name}.json").read_text())


class Evm:
    """JSON-RPC access to one EVM chain: the Bittensor chain's EVM, or anvil standing in for Base."""

    def __init__(self, url: str, base_fee_only: bool = False):
        self.url = url
        # Subtensor charges gas at the block's base fee; the receipt's effectiveGasPrice
        # shows the signed price, which is higher than what the sender pays.
        self.base_fee_only = base_fee_only

    def rpc(self, method: str, params: list) -> dict:
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
        req = urllib.request.Request(self.url, body, {"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)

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
            req = urllib.request.Request(self.url, json.dumps(body).encode(), {"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=30) as r:
                got.update({x["id"]: x for x in json.load(r)})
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
        if self.base_fee_only:
            gas_price = int(self.rpc_result("eth_gasPrice", []), 16) * 2
        else:
            # anvil suggests the last price paid, so doubling its suggestion compounds with every
            # transaction; pay twice the base fee plus a 1 gwei tip instead.
            latest = self.rpc_result("eth_getBlockByNumber", ["latest", False])
            gas_price = int(latest.get("baseFeePerGas", "0x0"), 16) * 2 + 10**9
        tx = {"from": acct.address, "data": "0x" + data.hex(), "value": hex(value_wei)}
        if to:
            tx["to"] = to
        if gas is None:
            est = self.rpc("eth_estimateGas", [tx])
            if "error" in est:
                raise RuntimeError(f"eth_estimateGas: {est['error']}")
            gas = int(int(est["result"], 16) * 1.3)
        unsigned = {"chainId": chain_id, "nonce": nonce, "gas": gas, "gasPrice": gas_price,
                    "value": value_wei, "data": data}
        if to:
            unsigned["to"] = to_checksum_address(to)
        signed = Account.sign_transaction(unsigned, acct.key)
        raw = getattr(signed, "raw_transaction", None) or signed.rawTransaction
        txh = self.rpc_result("eth_sendRawTransaction", ["0x" + raw.hex()])
        for _ in range(240):
            rc = self.receipt(txh)
            if rc:
                return rc
            time.sleep(0.25)
        raise RuntimeError(f"no receipt for {txh}")

    def tx(self, acct, to: str, sig: str, args: tuple = (), value_wei: int = 0, gas: int | None = None) -> dict:
        return self.send(acct, to, calldata(sig, args), value_wei=value_wei, gas=gas)

    def deploy(self, acct, name: str, ctor_types: list[str], ctor_args: list, gas: int | None = None) -> dict:
        code = bytes.fromhex(artifact(name)["bytecode"]["object"][2:])
        return self.send(acct, None, code + encode(ctor_types, ctor_args), gas=gas)


BT = Evm(RPC, base_fee_only=True)  # the Bittensor chain's EVM
# The outside EVM chains (Base, Arbitrum, BSC, ...): anvil instances here, from the config.
CHAIN_CONFIG = json.loads(Path(os.environ.get("NOWDUS_CONFIG") or ROOT / "config" / "nowdus.json").read_text())["chains"]
OUTSIDE = {name: Evm(c["rpc"]) for name, c in CHAIN_CONFIG.items()}
BASE_RPC = CHAIN_CONFIG["base"]["rpc"]
BASE = OUTSIDE["base"]

# Bittensor-chain shortcuts used by the step scripts.
rpc, rpc_result, block_number, balance_wei = BT.rpc, BT.rpc_result, BT.block_number, BT.balance_wei
send, deploy = BT.send, BT.deploy


def eth_call(to: str, sig: str, args: tuple = (), out: tuple = (), sender: str | None = None,
             block: int | None = None):
    return BT.call(to, sig, args, out, sender, block)


# ---------- EVM accounts ----------

def evm_key(name: str, fund_tao: float = 0):
    """Load or create a local test EVM key; optionally top up its Bittensor mirror from alice."""
    EVM_KEYS.mkdir(parents=True, exist_ok=True)
    f = EVM_KEYS / f"{name}.key"
    if not f.exists():
        f.write_text("0x" + secrets.token_hex(32))
        f.chmod(0o600)
    acct = Account.from_key(f.read_text().strip())
    if fund_tao:
        btcli("tx", "transfer", "--dest", h160_to_ss58(acct.address), "--amount-tao", str(fund_tao),
              "-w", "alice", "-y")
    return acct


# ---------- gamma views ----------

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


def hotkey_owner(hotkey: bytes):
    return eth_call(STAKING, "getHotkeyOwner(bytes32)", (hotkey,), ("bool", "bytes32"))


def mapped_account(addr: str) -> bytes:
    return eth_call(ADDRESS_MAPPING, "addressMapping(address)", (addr,), ("bytes32",))


def stake_of(hotkey: bytes, coldkey: bytes, netuid: int, block: int | None = None) -> int:
    return eth_call(STAKING, "getStake(bytes32,bytes32,uint256)", (hotkey, coldkey, netuid), ("uint256",),
                    block=block)


ALPHA = "0x0000000000000000000000000000000000000808"


def pool_at(netuid: int, block: int) -> dict:
    """The subnet pool's reserves and volume at a block."""
    return {"tao_in": eth_call(ALPHA, "getTaoInPool(uint16)", (netuid,), ("uint64",), block=block),
            "alpha_in": eth_call(ALPHA, "getAlphaInPool(uint16)", (netuid,), ("uint64",), block=block),
            "volume": eth_call(ALPHA, "getSubnetVolume(uint16)", (netuid,), ("uint256",), block=block)}



def pool_deltas(netuid: int, b: int) -> dict:
    """Per-block change of the pool's reserves and volume in blocks b-1, b and b+1 (waits for b+1).
    The pool gets emission every block, so "no trade in block b" means block b changed like its
    neighbours."""
    while block_number() < b + 1:
        time.sleep(0.25)
    p = {k: pool_at(netuid, k) for k in (b - 2, b - 1, b, b + 1)}
    return {k: {f: p[k][f] - p[k - 1][f] for f in p[k]} for k in (b - 1, b, b + 1)}


def no_trade_in(delta: dict, b: int, tol: int = 1_000) -> bool:
    """Whether block b changed the pool like its neighbours (emission only, no trade), from
    pool_deltas. The per-block emission swap can drift slowly, so block b may match the block
    before, the block after, or lie on the line between them, each within `tol` rao or 0.001% of
    the block's change, whichever is more (a trade moves the pool by far more). On a young subnet
    the drift is faster and curves a little, so the line allows 1% of the drift as well."""
    def near(x: int, y: int, slack: int = 0) -> bool:
        return abs(x - y) <= max(tol, abs(y) // 100_000) + slack
    return all(near(delta[b][f], delta[b - 1][f]) or near(delta[b][f], delta[b + 1][f])
               or near(2 * delta[b][f], delta[b - 1][f] + delta[b + 1][f],
                       abs(delta[b + 1][f] - delta[b - 1][f]) // 100)
               for f in ("volume", "tao_in"))


def wait_for_emission(hotkey: bytes, ref_coldkey: bytes, netuid: int, timeout: float = 60) -> int:
    """Wait for the next block in which stake on `hotkey` receives the subnet's emission, seen as a
    change in `ref_coldkey`'s stake (which nothing else may touch meanwhile), and return it.
    Sending a transaction right after keeps a before/after stake check clear of emission, which
    comes every 10 blocks on this localnet."""
    b = block_number()
    s = stake_of(hotkey, ref_coldkey, netuid, b)
    end = time.time() + timeout
    while time.time() < end:
        time.sleep(0.1)
        while b < block_number():
            b += 1
            nxt = stake_of(hotkey, ref_coldkey, netuid, b)
            if nxt != s:
                return b
            s = nxt
    raise CheckFailed("no emission seen on the hotkey")


def no_emission_in(block: int, hotkey: bytes, ref_coldkey: bytes, netuid: int) -> bool:
    return stake_of(hotkey, ref_coldkey, netuid, block) == stake_of(hotkey, ref_coldkey, netuid, block - 1)

def ensure_seller(netuid: int, min_alpha: int = 5 * RAO):
    """The test seller, a subnet validator with alpha: coldkey 'seller' with hotkey 'default'
    registered on the subnet, and alpha on that hotkey held by the seller's EVM key (moved there
    with transfer_stake: same subnet, no pool trade). Setup, not measured.
    Returns (coldkey ss58, hotkey pubkey, EVM key)."""
    seller = ensure_wallet("seller")
    hk_ss58 = ss58_of("seller", "default")
    hk = pub(hk_ss58)
    acct = evm_key("seller_evm")
    mirror = h160_to_ss58(acct.address)
    if stake_of(hk, pub(mirror), netuid) < min_alpha:
        btcli("tx", "transfer", "--dest", seller, "--amount-tao", "1500", "-w", "alice", "-y")
        btcli("tx", "transfer", "--dest", mirror, "--amount-tao", "10", "-w", "alice", "-y")
        if not hotkey_owner(hk)[0]:
            # btcli insists on MEV-shielding burned_register, and shielded calls are unreliable
            # on the fast-block localnet; EVM transactions are not shielded.
            rc = BT.tx(acct, NEURON, "burnedRegister(uint16,bytes32)", (netuid, hk))
            check(rc["status_ok"] and hotkey_owner(hk)[0], "seller's hotkey registered on the subnet")
        btcli("stake", "add", "--netuid", str(netuid), "--hotkey", hk_ss58, "--amount-tao", "300",
              "-w", "seller", "-y", "--no-slippage-protection", "--no-mev-shield")
        held = stake_of(hk, pub(seller), netuid)
        btcli("tx", "transfer-stake", "--dest", mirror, "--hotkey", hk_ss58, "--netuid", str(netuid),
              "--amount-alpha", f"{held / RAO * 0.99:.9f}", "-w", "seller", "-y", "--no-mev-shield")
    return seller, hk, acct

def sim_mint_gamma_with_stake(netuid: int, alpha: int):
    return eth_call(GAMMA, "simMintGammaWithStake(uint16,uint64)", (netuid, alpha), ("uint64", "uint64", "uint64"))


def sim_sell_alpha(netuid: int, alpha: int) -> int:
    """TAO (rao) the pool would pay for `alpha` now."""
    return eth_call(ALPHA, "simSwapAlphaForTao(uint16,uint64)", (netuid, alpha), ("uint256",))


def subnet_gamma_on(netuid: int) -> bool:
    return bool(eth_call(GAMMA, "getGammaEnabled()", (), ("bool",))) and bool(
        eth_call(SUBNET, "getSubnetGammaEnabled(uint16)", (netuid,), ("bool",)))


def ensure_subnet(wallet: str, what: str) -> tuple[int, bytes]:
    """A subnet owned by `wallet`, registered and started if there is none yet. Setup, not
    measured. Returns (netuid, owner hotkey pubkey)."""
    import bittensor as bt
    owner = ensure_wallet(wallet)
    s = bt.Subtensor(WS)

    def owned() -> list[int]:
        netuids = [r["netuid"] for r in btcli("subnets", "list", json_out=True)]
        return [n for n in netuids if n and str(s.query(("SubtensorModule", "SubnetOwner"), [n])) == owner]
    mine = owned()
    if not mine:
        btcli("tx", "transfer", "--dest", owner, "--amount-tao", "5000", "-w", "alice", "-y")
        btcli("tx", "register-subnet", "-w", wallet, "-H", "default", "-y")
        mine = owned()
        check(bool(mine), f"{what} registered")
    netuid = mine[0]
    if not s.query(("SubtensorModule", "SubtokenEnabled"), [netuid]):
        for _ in range(60):
            ok, out = btcli_try("tx", "start-call", "--netuid", str(netuid), "-w", wallet, "-y")
            if ok:
                break
            time.sleep(5)
        check(bool(s.query(("SubtensorModule", "SubtokenEnabled"), [netuid])), f"subnet {netuid} started")
    return netuid, pub(str(s.query(("SubtensorModule", "SubnetOwnerHotkey"), [netuid])))


def ensure_plain_subnet() -> tuple[int, bytes]:
    """A second test subnet, without Gamma: owned by wallet 'owner2'. Setup, not measured.
    Returns (netuid, owner hotkey pubkey)."""
    netuid, owner_hk = ensure_subnet("owner2", "second test subnet")
    check(not subnet_gamma_on(netuid), f"subnet {netuid} has Gamma off")
    return netuid, owner_hk


def ensure_stake_evm(acct, hotkey: bytes, netuid: int, min_alpha: int, tao: int) -> int:
    """Stake `tao` rao from an EVM key's own balance (staking precompile) if it holds less than
    `min_alpha` on the hotkey. Setup, not measured. Returns the alpha held."""
    ck = mapped_account(acct.address)
    if stake_of(hotkey, ck, netuid) < min_alpha:
        rc = BT.tx(acct, STAKING, "addStake(bytes32,uint256,uint256)", (hotkey, tao, netuid))
        check(rc["status_ok"], f"staked {tao / RAO} TAO on subnet {netuid} from the EVM key")
    return stake_of(hotkey, ck, netuid)
