"""Shared helpers for the nowdus prototype tests (local chain only). Chain access itself is in
services/chain.py, which the client installed from PyPI ships too; this module adds btcli, test
wallets and keys, and setup."""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
import time
from pathlib import Path

from eth_account import Account

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "services") not in sys.path:
    sys.path.insert(0, str(ROOT / "services"))

from chain import *  # noqa: E402,F403  (the step scripts import chain access from here)
from chain import (ADDRESS_MAPPING, ALPHA, ARTIFACTS, BT, CHAIN_CONFIG, GAMMA, NEURON, OUTSIDE, RAO, STAKING,  # noqa: E402,F401
                   gamma_deposit, gamma_deposit_count,
                   SUBNET, WALLETS, WEI_PER_RAO, h160_to_ss58, hotkey_owner, mapped_account, pool_at, pub, ss58_of,
                   stake_of, subnet_gamma_on, WS)

RPC = BT.url
EVM_KEYS = WALLETS / "evm"
BTCLI = str(ROOT / ".venv" / "bin" / "btcli")

TAO_USD_PRICE = 400_000_000_000  # 400 USD per TAO, in gamma units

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


def fresh_gamma_hotkey(wallet: str, prefix: str) -> str:
    """The name of a new hotkey of `wallet`, for a Gamma deposit of its coldkey. Each test run opens
    one, and the chain lets others open deposits for a coldkey only while it holds fewer than 32
    (MAX_THIRD_PARTY_GAMMA_DEPOSITS): past 24, the old ones are merged and closed first."""
    if (WALLETS / wallet / "coldkeypub.txt").exists() and gamma_deposit_count(pub(ss58_of(wallet))) >= 24:
        tidy_gamma_deposits(wallet)
    name = f"{prefix}{secrets.token_hex(3)}"
    ensure_hotkey(wallet, name)
    return name


def tidy_gamma_deposits(wallet: str) -> int:
    """Moves a test wallet's Gamma, on each subnet, into its fullest deposit there, and closes the
    others. Returns how many it closed."""
    deposits = btcli("gamma", "list", "-w", wallet, json_out=True)
    keep = {}
    for d in deposits:
        k = keep.get(d["netuid"])
        if k is None or float(d["balance_gamma"]) > float(k["balance_gamma"]):
            keep[d["netuid"]] = d
    closed = 0
    for d in deposits:
        n, sink = str(d["netuid"]), keep[d["netuid"]]["hotkey"]
        if d["hotkey"] == sink:
            continue
        if float(d["balance_gamma"]) > 0:
            btcli("gamma", "move", "--netuid", n, "--origin-hotkey", d["hotkey"], "--destination-hotkey", sink,
                  "--all", "-w", wallet, "-y")
        if gamma_deposit(d["netuid"], pub(d["hotkey"]))["exists"]:  # moving it all closes it too
            btcli("gamma", "close", "--netuid", n, "--hotkey", d["hotkey"], "-w", wallet, "-y")
        closed += 1
    say(f"  {wallet}: merged and closed {closed} old Gamma deposits (the chain allows 32 opened by others)")
    return closed


def feed_price() -> None:
    btcli("call", "SubtensorModule.feed_tao_usd_price", "--args",
          json.dumps({"price": TAO_USD_PRICE}), "-w", "oracle", "-y")


def price_age() -> int:
    return int(btcli("query", "tao-usd-price", json_out=True)["blocks_since_last_feed"])


# ---------- Bittensor-chain shortcuts used by the step scripts ----------

BASE_RPC = CHAIN_CONFIG["base"]["rpc"]
BASE = OUTSIDE["base"]
rpc, rpc_result, block_number, balance_wei = BT.rpc, BT.rpc_result, BT.block_number, BT.balance_wei
send, deploy = BT.send, BT.deploy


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
