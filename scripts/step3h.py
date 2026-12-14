"""Step 3h: the trades settled with hash locks, with no attester, no validator key and no bonds.

Each trade is locked on both chains under one hash of two secrets, one from each side:
keccak256(keccak256(filler's secret) ‖ keccak256(customer's secret)). Each side shares only the
hash of its own secret. The customer (buyer or seller) locks first. The filler locks second, on
the other chain, for longer. Once the customer has checked that lock, it hands over its secret;
the filler takes the customer's lock with both secrets, which publishes them, and anyone (the
filler, an outsider) completes the filler's lock for the customer with them. Neither side alone
can open a lock. If anyone stops halfway, every lock goes back to whoever made it after its
deadline. No key, ours or anyone's, can send locked money anywhere else.

  A pay-in     buyer locks USDC on Base by one signature (EIP-3009), which the filler sends and pays
               the gas for; filler locks TAO on Bittensor for the buyer's Gamma; buyer hands over
               its secret; filler claims the USDC on Base, then reveals on Bittensor (Gamma
               delivered). The buyer sends no transaction.
  B cash-out   seller locks alpha on Bittensor for the filler; filler locks USDC on Base for the
               seller; seller hands over its secret; filler reveals on Bittensor (alpha delivered),
               then claims its USDC lock for the seller.
  C match      buyer locks USDC on Base for the seller (its own approve and lock); seller locks alpha
               on Bittensor to be burned into the buyer's Gamma; buyer hands over its secret; seller
               claims the USDC; an outsider completes the burn with the published secrets.
  D failures   the filler never locks: a signed lock nobody sends lapses, a lock made by
               transaction comes back; the buyer never hands over its secret: both locks come back;
               the Gamma can't be minted when the filler's lock is completed (stale price): the
               buyer gets the TAO instead.
  E no access  contracts have no admin, upgrade or other way out; outsiders can't move funds.
  F any subnet one HashPayIn serves every subnet. On a second subnet without Gamma, a buyer pays
               USDC for alpha, another for TAO; a Gamma lock there (as if the subnet turned
               Gamma off) falls back to plain TAO.

The auction and matching (gateway, filler bots, step 5h) hold no funds; this step
tests only the settlement, so this script plays every party, each with its own key only. Here a
customer hands over its secret by passing it to the filler's code; in the service it goes
through the gateway (step 5h).
Run after step0.sh; makes the second subnet if needed. Usage: step3h.py [netuid]
"""

from __future__ import annotations

import json
import secrets
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services"))

import bittensor as bt  # noqa: E402
import hashlock as H  # noqa: E402
import harness as T  # noqa: E402

from common import CONFIG, USDC, hx  # noqa: E402
from nowdus import (fresh_gamma_hotkey, ALPHA, BASE, BT, CHAIN_CONFIG, OUTSIDE, RAO, ROOT, STAKING, WEI_PER_RAO, CheckFailed, artifact,  # noqa: E402
                    ensure_hotkey, ensure_plain_subnet, ensure_seller, ensure_stake_evm, eth_call, evm_key,
                    feed_price, gamma_deposit, gamma_str, logs_of, mapped_account, no_emission_in, no_trade_in,
                    pool_deltas, price_age, pub, say, section, sim_mint_gamma, sim_mint_gamma_with_stake, sim_sell_alpha,
                    ss58_of, stake_of, wait_for_emission, WS)

NETUID = T.NETUID
STAMP = time.strftime("%Y%m%d-%H%M%S")
RUN = ROOT / "runs" / f"step3h-{STAMP}"
FEE_BPS = CONFIG["escrow"]["fee_bps"]
FALLBACK_DELAY_S = 30  # test value; in production something like a day
SPREAD_BPS = 100  # filler-a's spread
# Mock coins on the outside-chain stand-ins (config "chains"): USDT's transfers return nothing.
NO_BOOL = {"USDT"}
ROOM_S = 300  # a filler wants this long left on the customer's lock: for the release and its claim

results = T.results
results.update(step="3h", flows={}, txs={})
dep = T.dep


def chk(ok: bool, what: str) -> None:
    T.chk(ok, what)


def note(flow: str, name: str, chain: str, rc: dict) -> dict:
    T.note_tx(flow, name, chain, rc)
    return rc


def lock_usdc(flow: str, payer, hashlock: bytes, payee: str, amount: int, deadline: int, who: str) -> bytes:
    for to, sig, args, value in H.base_lock_calls(dep, "USDC", hashlock, payee, amount, deadline):
        rc = note(flow, f"{sig.split('(')[0]} USDC ({who})", "base", BASE.tx(payer, to, sig, args, value_wei=value))
    check_ok(rc, f"{flow}: {who} locked {amount / USDC:,.2f} USDC on Base under the hash")
    return H.escrow_id(payer.address, dep["usdc"], hashlock)


def authorize_usdc(payer, hashlock: bytes, payee: str, amount: int, deadline: int, valid_s: int = 60) -> tuple:
    """`payer` signs its lock of `amount` USDC on Base (EIP-3009): no transaction, no gas. Returns
    the call anyone may send to make that lock, and only that one: (to, signature, args)."""
    valid_before = H.base_now() + valid_s
    typed = H.authorization(dep, "base", "USDC", payer.address, hashlock, payee, amount, deadline, valid_before)
    sig = H.sign_authorization(payer, typed)
    return H.lock_with_authorization_call(dep, "base", "USDC", payer.address, hashlock, payee, amount, deadline,
                                          valid_before, sig)


def new_trade() -> tuple[bytes, bytes, bytes]:
    """A trade's two secrets, the filler's and the customer's, and the hash both locks are made
    under (each side needs only the other's hash to make it)."""
    fs, fh = H.new_secret()
    cs, ch = H.new_secret()
    return fs, cs, H.lock_hash(fh, ch)


def counter_deadline(customer_deadline: int) -> int:
    """The filler's lock outlives the customer's by the margin: once the filler takes the customer's
    lock (publishing both secrets, at the latest at its deadline), anyone has the margin to complete
    the filler's lock for the customer."""
    return customer_deadline + H.MARGIN_S + H.SAFE_S


def check_ok(rc: dict, what: str) -> None:
    chk(rc["status_ok"], what)


def chk_none(err: str | None, what: str) -> None:
    chk(err is None, what + (f" ({err})" if err else ""))


def lock_id(locker: str, hashlock: bytes) -> bytes:
    """A lock's id on Bittensor."""
    return H.lock_id(locker, hashlock)


def usdc_id(payer: str, hashlock: bytes) -> bytes:
    """A USDC lock's id on Base."""
    return H.escrow_id(payer, dep["usdc"], hashlock)


def bt_now() -> int:
    return H.bt_now()


def bt_lock(lid: bytes) -> dict:
    return H.bt_lock(dep, lid)


def base_lock(lid: bytes) -> dict:
    return H.base_lock(dep, lid)


def revealed_secrets(lid: bytes) -> tuple[bytes, bytes]:
    """The two secrets, as anyone reads them from the Bittensor chain once a lock is revealed."""
    return H.revealed_secrets(dep, lid, max(0, BT.block_number() - 400))


def call_error(chain, to: str, sender: str, sig: str, args: tuple) -> str | None:
    return H.call_error(chain, to, sender, sig, args)


def hp_alpha(netuid: int, hotkey: bytes) -> int:
    """Alpha HashPayIn holds on a hotkey and on its own pool hotkey (where locked alpha waits)."""
    ck = mapped_account(dep["hashpayin"])
    return stake_of(hotkey, ck, netuid) + stake_of(H.pool_hotkey(dep), ck, netuid)


def coin_of(token: str, addr: str, chain: str = "base") -> int:
    """`token` held by an address. The escrow keeps the fees for the treasury until anyone sends
    them on, so the treasury's count includes them and the escrow's leaves them out."""
    escrow = H.escrow(dep, chain)
    held = OUTSIDE[chain].call(escrow, "fees(address)", (dep["chains"][chain]["tokens"][token],), ("uint256",))
    return H.balance(dep, token, addr, chain) + {dep["treasury"]: held, escrow: -held}.get(addr, 0)


def usdc_of(addr: str) -> int:
    return coin_of("USDC", addr)


_native = None


def tao_free(ss58: str) -> int:
    global _native
    if _native is None:
        _native = bt.Subtensor(WS)
    return int(_native.query(("System", "Account"), [ss58])["data"]["free"])


# ---------- setup ----------

def setup() -> dict:
    section("Outside chains (Base, Arbitrum, BSC, ...): an anvil each, mock coins, the same HashEscrow on each")
    k = {n: evm_key(n) for n in ("base_deployer", "buyer3", "filler-a", "treasury", "payer", "outsider")}
    seller, seller_hk, seller_evm = ensure_seller(NETUID)
    k["seller_evm"] = seller_evm
    chains = {}
    for name, c in CHAIN_CONFIG.items():
        if T.port_open(name):
            raise SystemExit(f"something already listens on the {name} RPC port; stop it first")
        T.start(f"anvil-{name}", T.ANVIL, "--port", c["rpc"].rsplit(":", 1)[1], "--chain-id", str(c["chain_id"]),
                "--dump-state", str(RUN / f"anvil-{name}-state.json"))
    for name, c in CHAIN_CONFIG.items():
        ev = OUTSIDE[name]
        T.wait_for(f"anvil-{name}", lambda ev=ev, c=c: int(ev.rpc_result("eth_chainId", []), 16) == c["chain_id"])
        for acct in k.values():
            ev.rpc_result("anvil_setBalance", [acct.address, hex(100 * 10**18)])
        tokens = {c["native"]: H.NATIVE}
        for sym, decimals in c["tokens"].items():
            rc = ev.deploy(k["base_deployer"], "MockToken", ["string", "uint8", "bool", "uint16"],
                           [sym, decimals, sym not in NO_BOOL, 0])
            note("setup", f"deploy mock {sym} on {name}", name, rc)
            tokens[sym] = rc["contractAddress"]
            for n, amount in (("buyer3", 10_000), ("filler-a", 5_000), ("outsider", 1_000)):
                ev.tx(k["base_deployer"], tokens[sym], "mint(address,uint256)", (k[n].address, amount * 10**decimals))
        # The native coin's USD price: a Chainlink-style feed (8 decimals), as on the real chains.
        rc = ev.deploy(k["base_deployer"], "MockPriceFeed", ["uint8", "int256"],
                       [8, round(H.PRICES[c["native"]] * 10**8)])
        note("setup", f"deploy {c['native']}/USD price feed on {name}", name, rc)
        feeds = {c["native"]: rc["contractAddress"]}
        rc = ev.deploy(k["base_deployer"], "HashEscrow", ["address", "uint16"], [k["treasury"].address, FEE_BPS])
        note("setup", f"deploy HashEscrow on {name}", name, rc)
        chains[name] = {"chain_id": c["chain_id"], "escrow": rc["contractAddress"], "tokens": tokens,
                        "from_block": rc["block"], "feeds": feeds}
        say(f"  {name} (chain id {c['chain_id']}): coins {sorted(tokens)}, HashEscrow {rc['contractAddress']} "
            f"(fee {FEE_BPS} bps)")
    dep["chains"] = chains
    usdc, tokens, escrow = chains["base"]["tokens"]["USDC"], chains["base"]["tokens"], chains["base"]["escrow"]

    section("Bittensor chain: HashPayIn (one for every subnet), filler funds, a second subnet without Gamma")
    feed_price()
    plain, plain_hk = ensure_plain_subnet()
    say(f"  second subnet: {plain} (Gamma off), owner hotkey {hx(plain_hk)[:12]}…")
    # The buyer needs no TAO to buy: the filler, or anyone, completes the filler's lock for it. It
    # gets a little so a client (step 5h) can complete one itself as a backup.
    for n, tao in (("payer", 20), ("filler-a", 40), ("seller_evm", 5), ("buyer3", 1)):
        T.fund_bt(k[n], tao)
    # filler-a holds alpha on the second subnet to sell to buyers there (staked from its EVM key).
    one_tao = eth_call(ALPHA, "simSwapTaoForAlpha(uint16,uint64)", (plain, RAO), ("uint256",))
    held = ensure_stake_evm(k["filler-a"], plain_hk, plain, one_tao // 2, 2 * RAO)
    say(f"  filler-a holds {held / RAO:.6f} alpha on subnet {plain}")
    pool = secrets.token_bytes(32)
    rc = BT.deploy(k["payer"], "HashPayIn", ["bytes32", "uint64"], [pool, FALLBACK_DELAY_S])
    note("setup", "deploy HashPayIn", "bittensor", rc)
    hp = rc["contractAddress"]
    say(f"  HashPayIn {hp} (fallback after {FALLBACK_DELAY_S} s, test value)")
    dep.update(usdc=usdc, tokens=tokens, escrow=escrow, hashpayin=hp, treasury=k["treasury"].address, netuid=NETUID,
               plain_netuid=plain, chains=chains, pool_hotkey=hx(pool), fee_bps=FEE_BPS,
               fallback_delay_s=FALLBACK_DELAY_S, from_block=rc["block"])
    H.DEPLOY_FILE.write_text(json.dumps(dep, indent=1, default=hx))
    results["plain_netuid"] = plain
    k.update(seller_coldkey=seller, seller_hk=seller_hk, plain=plain, plain_hk=plain_hk)
    return k


# ---------- E (static part): no way out but the lock's parties ----------

def opcodes(code: bytes) -> set[int]:
    """Opcodes that can run in deployed bytecode: skipping PUSH data, the trailing metadata, and
    data the compiler appends. After an instruction that ends execution (STOP, JUMP, RETURN,
    REVERT, INVALID, SELFDESTRUCT) only a JUMPDEST can be reached, so bytes up to the next 0x5B
    are skipped, one at a time (a 0x5B inside data only makes the scan include more)."""
    if len(code) > 2:
        code = code[:-(int.from_bytes(code[-2:], "big") + 2)]
    ops, i, live = set(), 0, True
    while i < len(code):
        op = code[i]
        if not live:
            live, i = op == 0x5B, i + (0 if op == 0x5B else 1)
            continue
        ops.add(op)
        live = op not in (0x00, 0x56, 0xF3, 0xFD, 0xFE, 0xFF)
        i += 1 + (op - 0x5F if 0x60 <= op <= 0x7F else 0)
    return ops


def scenario_no_access() -> None:
    section("E  no access: what the contracts can do with locked money")
    want = {"HashEscrow": {"treasury", "feeBps", "locks", "fees", "hashOf", "lockNonce", "lock", "lockWithAuthorization",
                           "claim", "refund", "sendFees", "owed", "pay"},
            "HashPayIn": {"fallbackDelay", "locks", "MIN_AMOUNT", "lockTao", "lockAlpha", "hashOf", "reveal", "deliver",
                          "deliverPlain", "refund", "poolHotkey", "self", "poolBalance"}}
    for name, chain, addr in (("HashEscrow", BASE, dep["escrow"]), ("HashPayIn", BT, dep["hashpayin"])):
        fns = {e["name"] for e in artifact(name)["abi"] if e["type"] == "function"}
        say(f"  {name} functions: {', '.join(sorted(fns))}")
        chk(fns == want[name], f"{name} has no owner, admin, upgrade, pause or withdraw function")
        code = bytes.fromhex(chain.rpc_result("eth_getCode", [addr, "latest"])[2:])
        bad = opcodes(code) & {0xF4, 0xF2, 0xFF}  # DELEGATECALL, CALLCODE, SELFDESTRUCT
        chk(not bad, f"{name} deployed code has no DELEGATECALL, CALLCODE or SELFDESTRUCT (it cannot be swapped "
            "or removed)")
    codes = {c: OUTSIDE[c].rpc_result("eth_getCode", [H.escrow(dep, c), "latest"]) for c in dep["chains"]}
    chk(len(set(codes.values())) == 1, f"every outside chain ({', '.join(codes)}) runs byte-for-byte the same "
        "HashEscrow: one audit covers them all")
    results["flows"]["E_no_access"] = {"functions": {n: sorted(v) for n, v in want.items()}}


# ---------- A pay-in ----------

def scenario_pay_in(k: dict, buyer_cold: bytes, buyer_hk: bytes) -> dict:
    section("A  pay-in: 100 USDC for Gamma, settled by hash locks; the buyer signs once and sends nothing")
    flow = "A_pay_in"
    results["flows"][flow] = {}
    x = 100 * USDC
    buyer, filler, out = k["buyer3"], k["filler-a"], k["outsider"]
    fs, cs, h = new_trade()
    rao = T.usdc_to_rao(x * (10_000 - FEE_BPS) * (10_000 - SPREAD_BPS) // 10_000**2)
    quote = sim_mint_gamma(NETUID, rao)[2]
    ref = sim_mint_gamma(NETUID, T.usdc_to_rao(x))[2]
    say(f"  filler-a quotes {gamma_str(quote)} Gamma (the pool: {gamma_str(ref)} for 100 USD of TAO)")
    bal = {"buyer": usdc_of(buyer.address), "filler": usdc_of(filler.address), "treasury": usdc_of(k["treasury"].address),
           "deposit": gamma_deposit(NETUID, buyer_hk)["balance"], "filler_tao": BT.balance_wei(filler.address),
           "buyer_eth": BASE.balance_wei(buyer.address), "buyer_tao": BT.balance_wei(buyer.address)}
    opens = (BASE.call(dep["escrow"], "hashOf(bytes32,bytes32)", (fs, cs), ("bytes32",)),
             eth_call(dep["hashpayin"], "hashOf(bytes32,bytes32)", (fs, cs), ("bytes32",)))
    chk(H.secrets_open(fs, cs) == h and opens == (h, h),
        "the trade's hash is made of the two sides' hashes; both contracts open it with the two secrets")

    # The buyer signs its lock; filler-a sends it and pays the gas. The signature makes no other lock.
    t1 = T.base_now() + H.CUSTOMER_DEADLINE_S
    to, fn, args = authorize_usdc(buyer, h, filler.address, x, t1)
    err = call_error(BASE, to, out.address, fn, (*args[:3], out.address, *args[4:]))
    chk(err == "TransferFailed", f"the buyer's signature sent for a lock that pays an outsider: reverts {err}")
    rc_a = note(flow, "lockWithAuthorization USDC (the buyer's signature, sent by filler-a)", "base",
                BASE.tx(filler, to, fn, args))
    check_ok(rc_a, f"{flow}: the buyer locked 100 USDC on Base by one signature; filler-a sent it and paid the gas")
    bid = usdc_id(buyer.address, h)

    # The filler checks the lock on Base itself, then locks its TAO on Bittensor, for longer.
    chk_none(H.check_base_lock(dep, bid, filler.address, "USDC", x, h, ROOM_S),
             "filler checked the buyer's lock on Base: payee, amount, hash, deadline")
    locked_rao = rao * 1_005 // 1_000  # a small cushion for the price moving before the reveal
    rc = note(flow, "lockTao (filler-a)", "bittensor",
              BT.tx(filler, dep["hashpayin"], H.LOCK_TAO,
                    (h, NETUID, buyer_cold, buyer_hk, quote, counter_deadline(t1)), value_wei=locked_rao * WEI_PER_RAO))
    check_ok(rc, "filler-a locked its TAO on Bittensor for the buyer's deposit, under the same hash, for longer")
    tid = lock_id(filler.address, h)

    # The buyer checks the filler's lock on Bittensor before handing over its secret.
    want = {"kind": "tao_to_gamma", "netuid": NETUID, "coldkey": buyer_cold, "hotkey": buyer_hk, "hashlock": h,
            "min_gamma": quote}
    chk_none(H.check_bt_lock(dep, tid, want, 120, t1 + H.MARGIN_S),
             "buyer checked the filler's lock: its deposit, at least the quote, same hash, open past its own by the margin")
    err = call_error(BT, dep["hashpayin"], buyer.address, H.REVEAL, (tid, secrets.token_bytes(32), cs))
    chk(err == "WrongSecret", f"the buyer alone (its secret and a guess) can't take the filler's lock: reverts {err}")
    err = call_error(BASE, dep["escrow"], filler.address, H.CLAIM, (bid, fs, secrets.token_bytes(32)))
    chk(err == "WrongSecret", f"filler-a alone (its secret and a guess) can't take the buyer's USDC: reverts {err}")
    err = call_error(BASE, dep["escrow"], out.address, "refund(bytes32)", (bid,))
    chk(err == "DeadlineNotPassed", f"refund before the deadline: reverts {err}")
    err = call_error(BT, dep["hashpayin"], out.address, "refund(bytes32)", (tid,))
    chk(err == "DeadlineNotPassed", f"refund of the filler's lock before its deadline: reverts {err}")
    err = call_error(BT, dep["hashpayin"], out.address, "deliver(bytes32)", (tid,))
    chk(err == "WrongState", f"deliver before the reveal: reverts {err}")

    # The buyer hands over its secret; the filler takes the USDC with both, which publishes them.
    rc_c = note(flow, "claim (filler-a)", "base", BASE.tx(filler, dep["escrow"], H.CLAIM, (bid, fs, cs)))
    check_ok(rc_c, "the buyer handed over its secret; filler-a claimed the USDC on Base with both secrets")
    chk(H.claimed_secrets(dep, bid) == (fs, cs), "the claim published both secrets on Base")

    # The filler completes its own lock for the buyer with them, as anyone could.
    rc_r = note(flow, "reveal (filler-a)", "bittensor", BT.tx(filler, dep["hashpayin"], H.REVEAL, (tid, fs, cs)))
    rc_d = note(flow, "deliver (filler-a)", "bittensor", BT.tx(filler, dep["hashpayin"], "deliver(bytes32)", (tid,)))
    chk(rc_r["status_ok"] and rc_d["status_ok"], "filler-a revealed both secrets on Bittensor and the Gamma was delivered")
    got = gamma_deposit(NETUID, buyer_hk)["balance"] - bal["deposit"]
    fee = x * FEE_BPS // 10_000
    say(f"  buyer got {gamma_str(got)} Gamma for 100 USDC (quote {gamma_str(quote)})")
    chk(got >= quote, "buyer's deposit got at least the quoted Gamma")
    chk(usdc_of(buyer.address) - bal["buyer"] == -x and usdc_of(filler.address) - bal["filler"] == x - fee
        and usdc_of(k["treasury"].address) - bal["treasury"] == fee,
        "buyer paid 100 USDC; filler-a got 99.50; treasury got the 0.50 fee")
    chk(BASE.balance_wei(buyer.address) == bal["buyer_eth"] and BT.balance_wei(buyer.address) == bal["buyer_tao"],
        "the buyer sent no transaction: it spent no ETH and no TAO, only the USDC")
    spent = (bal["filler_tao"] - BT.balance_wei(filler.address)) // WEI_PER_RAO
    gas = sum(r["fee_wei"] for r in (rc, rc_r, rc_d)) // WEI_PER_RAO
    chk(abs(spent - locked_rao - gas) <= 3, "filler-a paid exactly the TAO it locked, plus gas")
    chk(BT.balance_wei(dep["hashpayin"]) == 0 and usdc_of(dep["escrow"]) == 0
        and eth_call(dep["hashpayin"], "poolBalance(uint16)", (NETUID,), ("uint64",)) == 0,
        "nothing left in either contract")
    err = call_error(BASE, dep["escrow"], out.address, H.CLAIM, (bid, fs, cs))
    chk(err == "WrongState", f"claiming again with the now public secrets: reverts {err}")
    results["flows"][flow].update(usdc=x / USDC, gamma=got / RAO, quote_gamma=quote / RAO, pool_gamma=ref / RAO,
                                  tao_locked=locked_rao / RAO, fee_usdc=fee / USDC, signed_lock=True)
    return {"fee": fee}


# ---------- B cash-out ----------

def scenario_cash_out(k: dict) -> dict:
    section("B  cash-out: a seller sells about 75 USD of alpha for USDC, settled by hash locks")
    flow = "B_cash_out"
    results["flows"][flow] = {}
    seller, filler, hk = k["seller_evm"], k["filler-a"], k["seller_hk"]
    alpha = T.alpha_for_usd(75)
    usdc_out = T.rao_to_usdc(sim_sell_alpha(NETUID, alpha)) * (10_000 - SPREAD_BPS) // 10_000
    fs, cs, h = new_trade()
    filler_cold = mapped_account(filler.address)
    say(f"  {alpha / RAO:.6f} alpha; filler-a bids {usdc_out / USDC:,.2f} USDC")
    bal = {"seller": usdc_of(seller.address), "filler": usdc_of(filler.address),
           "treasury": usdc_of(k["treasury"].address), "seller_eth": BASE.balance_wei(seller.address)}

    note(flow, "approve alpha for HashPayIn (seller)", "bittensor",
         BT.tx(seller, STAKING, "approve(address,uint256,uint256)", (dep["hashpayin"], NETUID, alpha)))
    t1 = bt_now() + H.CUSTOMER_DEADLINE_S
    rc = note(flow, "lockAlpha (seller)", "bittensor",
              BT.tx(seller, dep["hashpayin"], H.LOCK_ALPHA, (h, NETUID, filler_cold, H.ZERO32, hk, alpha, 0, t1)))
    check_ok(rc, "seller locked its alpha on Bittensor for filler-a's coldkey, under the hash")
    sid = lock_id(seller.address, h)

    bl = bt_lock(sid)
    want = {"kind": "alpha", "netuid": NETUID, "coldkey": filler_cold, "stake_hotkey": hk, "hashlock": h,
            "min_amount": alpha - 1}
    chk_none(H.check_bt_lock(dep, sid, want, ROOM_S),
             "filler-a checked the seller's lock on Bittensor: its coldkey, the alpha, the hash, the deadline")
    fid = lock_usdc(flow, filler, h, seller.address, usdc_out, counter_deadline(t1), "filler-a")
    chk_none(H.check_base_lock(dep, fid, seller.address, "USDC", usdc_out, h, 120, min_deadline=t1 + H.MARGIN_S),
             "seller checked filler-a's lock on Base: it pays the seller, the hash, open past its own by the margin")

    # The seller hands over its secret; the filler takes the alpha with both, which publishes them.
    rc_r = note(flow, "reveal (filler-a)", "bittensor", BT.tx(filler, dep["hashpayin"], H.REVEAL, (sid, fs, cs)))
    ref_ck = pub(k["seller_coldkey"])  # another staker on the hotkey, untouched here
    wait_for_emission(hk, ref_ck, NETUID)  # deliver right after an emission block, so none lands in it
    rc_d = note(flow, "deliver (filler-a)", "bittensor", BT.tx(filler, dep["hashpayin"], "deliver(bytes32)", (sid,)))
    chk(rc_r["status_ok"] and rc_d["status_ok"],
        "the seller handed over its secret; filler-a revealed both on Bittensor and took the alpha")

    # The filler pays the seller with the secrets its reveal published, as anyone could.
    rc_c = note(flow, "claim for the seller (filler-a)", "base",
                BASE.tx(filler, dep["escrow"], H.CLAIM, (fid, *revealed_secrets(sid))))
    check_ok(rc_c, "filler-a read both secrets on Bittensor and claimed its USDC lock for the seller")
    b = rc_d["block"]
    moved = stake_of(hk, filler_cold, NETUID, b) - stake_of(hk, filler_cold, NETUID, b - 1)
    delivered = logs_of(rc_d, "Delivered(bytes32,uint64,bool)", ["uint64", "bool"])[0][0]
    say(f"  locked {bl['amount']:,} rao of alpha on the pool hotkey; delivered {delivered:,}")
    chk(no_emission_in(b, hk, ref_ck, NETUID) and abs(moved - delivered) <= 1 and delivered >= bl["amount"] - 2,
        f"filler-a's coldkey got the locked alpha (block {b}, no emission in it, ±2 rao from the moves)")
    chk(hp_alpha(NETUID, hk) == 0, "HashPayIn holds no alpha afterwards")
    fee = usdc_out * FEE_BPS // 10_000
    chk(usdc_of(seller.address) - bal["seller"] == usdc_out - fee and bal["filler"] - usdc_of(filler.address) == usdc_out
        and usdc_of(k["treasury"].address) - bal["treasury"] == fee,
        "seller got the bid minus the 0.5% fee; filler-a paid its bid; treasury got the fee")
    chk(BASE.balance_wei(seller.address) == bal["seller_eth"], "the seller sent nothing on Base: no gas there")
    chk(usdc_of(dep["escrow"]) == 0, "nothing left in the escrow")
    results["flows"][flow].update(alpha=alpha / RAO, usdc_bid=usdc_out / USDC, fee_usdc=fee / USDC)
    return {"fee": fee}


# ---------- C match ----------

def scenario_match(k: dict, buyer_cold: bytes, buyer_hk: bytes) -> dict:
    section("C  match: 200 USDC against a seller's alpha, burned into the buyer's Gamma; settled by hash locks")
    flow = "C_match"
    results["flows"][flow] = {}
    buyer, seller, hk, out = k["buyer3"], k["seller_evm"], k["seller_hk"], k["outsider_bt"]
    x = 200 * USDC
    spot = eth_call(ALPHA, "getAlphaPrice(uint16)", (NETUID,), ("uint256",)) // RAO
    limit = T.rao_to_usdc(spot) * 998 // 1_000
    alpha = -(-(x * (10_000 - FEE_BPS) // 10_000) * RAO // limit)
    min_gamma = sim_mint_gamma_with_stake(NETUID, alpha)[2] * 9_950 // 10_000
    fs, cs, h = new_trade()  # the seller fills: fs is its secret, cs the buyer's
    bal = {"buyer": usdc_of(buyer.address), "seller": usdc_of(seller.address), "outsider_tao": BT.balance_wei(out.address),
           "treasury": usdc_of(k["treasury"].address), "deposit": gamma_deposit(NETUID, buyer_hk)["balance"]}
    say(f"  seller sells {alpha / RAO:.6f} alpha at {limit / USDC:,.2f} USD/alpha; buyer gets at least "
        f"{gamma_str(min_gamma)} Gamma")
    t1 = T.base_now() + H.CUSTOMER_DEADLINE_S
    bid = lock_usdc(flow, buyer, h, seller.address, x, t1, "buyer")
    chk_none(H.check_base_lock(dep, bid, seller.address, "USDC", x, h, ROOM_S),
             "seller checked the buyer's lock on Base")
    note(flow, "approve alpha for HashPayIn (seller)", "bittensor",
         BT.tx(seller, STAKING, "approve(address,uint256,uint256)", (dep["hashpayin"], NETUID, alpha)))
    rc = note(flow, "lockAlphaForGamma (seller)", "bittensor",
              BT.tx(seller, dep["hashpayin"], H.LOCK_ALPHA,
                    (h, NETUID, buyer_cold, buyer_hk, hk, alpha, min_gamma, counter_deadline(t1))))
    check_ok(rc, "seller locked its alpha on Bittensor, to be burned into the buyer's Gamma, for longer")
    sid = lock_id(seller.address, h)
    bl = bt_lock(sid)
    want = {"kind": "alpha_to_gamma", "netuid": NETUID, "coldkey": buyer_cold, "hotkey": buyer_hk,
            "stake_hotkey": hk, "hashlock": h, "min_gamma": min_gamma}
    chk_none(H.check_bt_lock(dep, sid, want, 120, t1 + H.MARGIN_S),
             "buyer checked the seller's lock: its deposit, the minimum Gamma, the hash, open past its own by the margin")
    rc_c = note(flow, "claim (seller)", "base", BASE.tx(seller, dep["escrow"], H.CLAIM, (bid, fs, cs)))
    check_ok(rc_c, "the buyer handed over its secret; the seller claimed the USDC with both secrets")
    # Anyone may complete the seller's lock with the published secrets; only the buyer gets it. Here an
    # outsider does.
    s2 = H.claimed_secrets(dep, bid)
    rc_r = note(flow, "reveal for the buyer (sent by an outsider)", "bittensor",
                BT.tx(out, dep["hashpayin"], H.REVEAL, (sid, *s2)))
    rc_d = note(flow, "deliver for the buyer (sent by an outsider)", "bittensor",
                BT.tx(out, dep["hashpayin"], "deliver(bytes32)", (sid,)))
    chk(rc_r["status_ok"] and rc_d["status_ok"],
        "an outsider read both secrets on Base and completed the seller's lock: its alpha was burned into the "
        "buyer's Gamma")
    fee = x * FEE_BPS // 10_000
    got = gamma_deposit(NETUID, buyer_hk)["balance"] - bal["deposit"]
    chk(got >= min_gamma, f"buyer's deposit got {gamma_str(got)} Gamma, at least the minimum")
    paid = (bal["outsider_tao"] - BT.balance_wei(out.address)) // WEI_PER_RAO
    chk(usdc_of(seller.address) - bal["seller"] == x - fee
        and abs(paid - (rc_r["fee_wei"] + rc_d["fee_wei"]) // WEI_PER_RAO) <= 2
        and usdc_of(k["treasury"].address) - bal["treasury"] == fee and usdc_of(buyer.address) - bal["buyer"] == -x,
        "the seller got 199.00 USDC, the outsider who completed the burn got nothing and paid only its gas, the "
        "treasury got the fee")
    b = rc_d["block"]
    delta = pool_deltas(NETUID, b)
    chk(no_trade_in(delta, b), "no trade in the subnet's pool in the burn block (it changed like its neighbours)")
    chk(hp_alpha(NETUID, hk) == 0 and eth_call(dep["hashpayin"], "poolBalance(uint16)", (NETUID,),
                                                        ("uint64",)) == 0, "HashPayIn holds no alpha and no Gamma")
    results["flows"][flow].update(usdc=x / USDC, alpha=bl["amount"] / RAO, gamma=got / RAO,
                                  min_gamma=min_gamma / RAO, fee_usdc=fee / USDC)
    return {"fee": fee}


# ---------- F any subnet: a second subnet without Gamma ----------

def buyer_locks_usdc(flow: str, k: dict, h: bytes, x: int) -> tuple[bytes, int]:
    """The buyer locks USDC for filler-a; filler-a checks it. Returns (lock id, buyer's deadline)."""
    t1 = T.base_now() + H.CUSTOMER_DEADLINE_S
    bid = lock_usdc(flow, k["buyer3"], h, k["filler-a"].address, x, t1, "buyer")
    chk_none(H.check_base_lock(dep, bid, k["filler-a"].address, "USDC", x, h, ROOM_S),
             "filler-a checked the buyer's lock on Base")
    return bid, t1


def filler_takes(flow: str, k: dict, bid: bytes, fs: bytes, cs: bytes) -> None:
    """The buyer has handed over its secret: filler-a claims the USDC with both, which publishes them."""
    rc = note(flow, "claim (filler-a)", "base", BASE.tx(k["filler-a"], dep["escrow"], H.CLAIM, (bid, fs, cs)))
    check_ok(rc, "the buyer handed over its secret; filler-a claimed the USDC on Base with both secrets")


def filler_completes(flow: str, k: dict, bid: bytes, tid: bytes, before_deliver=None) -> dict:
    """filler-a completes its lock for the buyer with the secrets its claim published, as anyone could."""
    filler = k["filler-a"]
    rc_r = note(flow, "reveal (filler-a)", "bittensor",
                BT.tx(filler, dep["hashpayin"], H.REVEAL, (tid, *H.claimed_secrets(dep, bid))))
    if before_deliver:
        before_deliver()
    rc_d = note(flow, "deliver (filler-a)", "bittensor", BT.tx(filler, dep["hashpayin"], "deliver(bytes32)", (tid,)))
    chk(rc_r["status_ok"] and rc_d["status_ok"],
        "filler-a revealed the published secrets on Bittensor and its lock was delivered to the buyer")
    return rc_d


def usdc_moved(k: dict, bal: dict, x: int) -> bool:
    fee = x * FEE_BPS // 10_000
    return (usdc_of(k["buyer3"].address) - bal["buyer"] == -x and usdc_of(k["filler-a"].address) - bal["filler"] == x - fee
            and usdc_of(k["treasury"].address) - bal["treasury"] == fee and usdc_of(dep["escrow"]) == 0)


def usdc_bal(k: dict) -> dict:
    return {"buyer": usdc_of(k["buyer3"].address), "filler": usdc_of(k["filler-a"].address),
            "treasury": usdc_of(k["treasury"].address)}


def scenario_any_subnet(k: dict, buyer_cold: bytes, buyer_hk: bytes) -> int:
    plain, plain_hk = k["plain"], k["plain_hk"]
    filler = k["filler-a"]
    filler_ck = mapped_account(filler.address)
    buyer_ss58 = ss58_of("buyer")
    fees = 0

    section(f"F1 subnet {plain} (no Gamma): 50 USDC for alpha, delivered to the buyer's coldkey")
    flow = "F1_alpha_other_subnet"
    results["flows"][flow] = {}
    chk(not H.gamma_on(plain) and H.gamma_on(NETUID),
        f"subnet {plain} has Gamma off and subnet {NETUID} on; the same HashPayIn serves both")
    x = 50 * USDC
    rao = T.usdc_to_rao(x * (10_000 - FEE_BPS) * (10_000 - SPREAD_BPS) // 10_000**2)
    alpha = eth_call(ALPHA, "simSwapTaoForAlpha(uint16,uint64)", (plain, rao), ("uint256",))
    say(f"  filler-a quotes {alpha / RAO:.9f} alpha on subnet {plain}")
    fs, cs, h = new_trade()
    bal = usdc_bal(k)
    bid, t1 = buyer_locks_usdc(flow, k, h, x)
    note(flow, "approve alpha for HashPayIn (filler-a)", "bittensor",
         BT.tx(filler, STAKING, "approve(address,uint256,uint256)", (dep["hashpayin"], plain, alpha)))
    rc = note(flow, "lockAlpha (filler-a)", "bittensor",
              BT.tx(filler, dep["hashpayin"], H.LOCK_ALPHA, (h, plain, buyer_cold, H.ZERO32, plain_hk, alpha, 0,
                                                             counter_deadline(t1))))
    check_ok(rc, f"filler-a locked alpha of subnet {plain} for the buyer's coldkey, under the same hash")
    tid = lock_id(filler.address, h)
    want = {"kind": "alpha", "netuid": plain, "coldkey": buyer_cold, "stake_hotkey": plain_hk, "hashlock": h,
            "min_amount": alpha - 1}
    chk_none(H.check_bt_lock(dep, tid, want, 120, t1 + H.MARGIN_S),
             "buyer checked the filler's lock: its coldkey, the subnet, the alpha, the hash, the deadline")
    filler_takes(flow, k, bid, fs, cs)
    rc_d = filler_completes(flow, k, bid, tid, lambda: wait_for_emission(plain_hk, filler_ck, plain))
    b = rc_d["block"]
    delivered = logs_of(rc_d, "Delivered(bytes32,uint64,bool)", ["uint64", "bool"])[0][0]
    moved = stake_of(plain_hk, buyer_cold, plain, b) - stake_of(plain_hk, buyer_cold, plain, b - 1)
    quiet = no_emission_in(b, plain_hk, filler_ck, plain)  # else the stake change also holds the emission
    chk((abs(moved - delivered) <= 1 if quiet else moved >= delivered - 1) and delivered >= alpha - 2,
        f"the buyer's coldkey got {delivered / RAO:.9f} alpha on subnet {plain}, at least the quote less the "
        f"moves' rounding (block {b}{'' if quiet else ', with an emission in it'})")
    chk(hp_alpha(plain, plain_hk) == 0, f"HashPayIn holds no alpha on subnet {plain}")
    chk(usdc_moved(k, bal, x), "buyer paid 50 USDC; filler-a got 49.75; treasury got the fee")
    fees += x * FEE_BPS // 10_000
    results["flows"][flow].update(netuid=plain, usdc=x / USDC, alpha_quoted=alpha / RAO, alpha=delivered / RAO)

    section(f"F2 subnet {plain}: 50 USDC for TAO, sent to the buyer's coldkey")
    flow = "F2_tao"
    results["flows"][flow] = {}
    fs, cs, h = new_trade()
    bal = usdc_bal(k)
    bid, t1 = buyer_locks_usdc(flow, k, h, x)
    rc = note(flow, "lockTao (filler-a)", "bittensor",
              BT.tx(filler, dep["hashpayin"], H.LOCK_TAO, (h, 0, buyer_cold, H.ZERO32, 0, counter_deadline(t1)),
                    value_wei=rao * WEI_PER_RAO))
    check_ok(rc, "filler-a locked TAO for the buyer's coldkey, under the same hash")
    tid = lock_id(filler.address, h)
    want = {"kind": "tao", "coldkey": buyer_cold, "hashlock": h, "min_amount": rao}
    chk_none(H.check_bt_lock(dep, tid, want, 120, t1 + H.MARGIN_S), "buyer checked the filler's TAO lock")
    before = tao_free(buyer_ss58)
    filler_takes(flow, k, bid, fs, cs)
    filler_completes(flow, k, bid, tid)
    got = tao_free(buyer_ss58) - before
    chk(got == rao, f"the buyer's coldkey got exactly the {rao / RAO:.9f} TAO locked")
    chk(usdc_moved(k, bal, x) and BT.balance_wei(dep["hashpayin"]) == 0, "USDC and fee as agreed; nothing left in "
        "either contract")
    fees += x * FEE_BPS // 10_000
    results["flows"][flow].update(usdc=x / USDC, tao=rao / RAO)

    section(f"F3 a Gamma lock on subnet {plain}, where Gamma is off: the buyer gets the TAO after {FALLBACK_DELAY_S} s")
    flow = "F3_gamma_off"
    results["flows"][flow] = {}
    x = 20 * USDC
    rao = T.usdc_to_rao(x * (10_000 - FEE_BPS) * (10_000 - SPREAD_BPS) // 10_000**2)
    fs, cs, h = new_trade()
    bal = usdc_bal(k)
    bid, t1 = buyer_locks_usdc(flow, k, h, x)
    rc = note(flow, "lockTaoForGamma (filler-a)", "bittensor",
              BT.tx(filler, dep["hashpayin"], H.LOCK_TAO,
                    (h, plain, buyer_cold, buyer_hk, 0, counter_deadline(t1)), value_wei=rao * WEI_PER_RAO))
    check_ok(rc, "filler-a locked TAO for Gamma on the subnet without Gamma (as if Gamma were turned off later)")
    tid = lock_id(filler.address, h)
    filler_takes(flow, k, bid, fs, cs)
    rc_r = note(flow, "reveal (filler-a)", "bittensor",
                BT.tx(filler, dep["hashpayin"], H.REVEAL, (tid, *H.claimed_secrets(dep, bid))))
    rc_d = note(flow, "deliver (filler-a, Gamma off)", "bittensor",
                BT.tx(filler, dep["hashpayin"], "deliver(bytes32)", (tid,), gas=1_000_000))
    chk(rc_r["status_ok"] and not rc_d["status_ok"] and bt_lock(tid)["state"] == "revealed",
        "the reveal stands; deliver fails (no Gamma to mint) and changes nothing")
    while bt_now() < bt_lock(tid)["revealed_at"] + FALLBACK_DELAY_S:
        time.sleep(1)
    before = tao_free(buyer_ss58)
    rc_p = note(flow, "deliverPlain (anyone)", "bittensor",
                BT.tx(k["outsider_bt"], dep["hashpayin"], "deliverPlain(bytes32)", (tid,)))
    got = tao_free(buyer_ss58) - before
    chk(rc_p["status_ok"] and got == rao, f"the buyer's coldkey got the {rao / RAO:.9f} TAO instead")
    chk(usdc_moved(k, bal, x) and BT.balance_wei(dep["hashpayin"]) == 0, "USDC and fee as agreed; nothing left")
    fees += x * FEE_BPS // 10_000
    results["flows"][flow].update(usdc=x / USDC, tao_to_buyer=rao / RAO)
    return fees


# ---------- D failures ----------

def scenario_failures(k: dict, buyer_cold: bytes, buyer_hk: bytes, feeder_stop: threading.Event) -> int:
    buyer, filler = k["buyer3"], k["filler-a"]
    x = 100 * USDC

    section("D1 the filler never locks: a signed lock nobody sends lapses; a lock made by transaction comes back")
    flow = "D1_no_filler_lock"
    results["flows"][flow] = {}
    before = usdc_of(buyer.address)
    _, _, h = new_trade()
    to, fn, args = authorize_usdc(buyer, h, filler.address, x, T.base_now() + H.CUSTOMER_DEADLINE_S, valid_s=30)
    fs, cs, h2 = new_trade()
    bid = lock_usdc(flow, buyer, h2, filler.address, x, T.base_now() + 60, "buyer")
    BASE.rpc_result("evm_increaseTime", [61])
    BASE.rpc_result("evm_mine", [])
    err = call_error(BASE, to, filler.address, fn, args)
    chk(err == "TransferFailed" and not base_lock(usdc_id(buyer.address, h))["exists"],
        f"the buyer's signature, never sent, has lapsed: sending it now reverts {err}; it made no lock")
    rc = note(flow, "refund (buyer)", "base", BASE.tx(buyer, dep["escrow"], "refund(bytes32)", (bid,)))
    chk(rc["status_ok"] and usdc_of(buyer.address) == before, "refund after the deadline: the buyer has all 100 USDC back")
    err = call_error(BASE, dep["escrow"], filler.address, H.CLAIM, (bid, fs, cs))
    chk(err == "WrongState", f"even with both secrets, nobody can claim it afterwards: reverts {err}")

    section("D2 the buyer never hands over its secret: both locks go back after their deadlines")
    flow = "D2_no_release"
    results["flows"][flow] = {}
    fs, cs, h = new_trade()
    before = {"buyer": usdc_of(buyer.address), "filler_tao": BT.balance_wei(filler.address)}
    bid = lock_usdc(flow, buyer, h, filler.address, x, H.base_now() + 20, "buyer")
    rao = T.usdc_to_rao(x) // 2
    rc_l = note(flow, "lockTao (filler-a, 30 s deadline: longer than the buyer's 20 s)", "bittensor",
                BT.tx(filler, dep["hashpayin"], H.LOCK_TAO,
                      (h, NETUID, buyer_cold, buyer_hk, 0, bt_now() + 30), value_wei=rao * WEI_PER_RAO))
    tid = lock_id(filler.address, h)
    while bt_now() <= bt_lock(tid)["deadline"]:
        time.sleep(1)
    err = call_error(BT, dep["hashpayin"], filler.address, H.REVEAL, (tid, fs, cs))
    chk(err == "DeadlinePassed", f"a reveal after the filler's deadline, even with both secrets: reverts {err}")
    rc_f = note(flow, "refund (filler-a)", "bittensor", BT.tx(filler, dep["hashpayin"], "refund(bytes32)", (tid,)))
    paid = (before["filler_tao"] - BT.balance_wei(filler.address)) // WEI_PER_RAO
    chk(rc_f["status_ok"] and abs(paid - (rc_l["fee_wei"] + rc_f["fee_wei"]) // WEI_PER_RAO) <= 2,
        "filler-a got its TAO back (it paid only gas)")
    BASE.rpc_result("evm_increaseTime", [21])
    BASE.rpc_result("evm_mine", [])
    err = call_error(BASE, dep["escrow"], filler.address, H.CLAIM, (bid, fs, cs))
    chk(err == "DeadlinePassed", f"a claim after the buyer's deadline, even with both secrets: reverts {err}")
    rc = note(flow, "refund (buyer)", "base", BASE.tx(buyer, dep["escrow"], "refund(bytes32)", (bid,)))
    chk(rc["status_ok"] and usdc_of(buyer.address) == before["buyer"], "the buyer got its 100 USDC back")

    section("D3 the Gamma can't be minted when the filler's lock is completed (stale price): the buyer gets the TAO "
            "instead")
    flow = "D3_mint_fails"
    results["flows"][flow] = {}
    fs, cs, h = new_trade()
    rao = T.usdc_to_rao(x * (10_000 - FEE_BPS) * (10_000 - SPREAD_BPS) // 10_000**2)
    quote = sim_mint_gamma(NETUID, rao)[2]
    t1 = T.base_now() + 900
    bid = lock_usdc(flow, buyer, h, filler.address, x, t1, "buyer")
    note(flow, "lockTao (filler-a)", "bittensor",
         BT.tx(filler, dep["hashpayin"], H.LOCK_TAO,
               (h, NETUID, buyer_cold, buyer_hk, quote, counter_deadline(t1)), value_wei=rao * WEI_PER_RAO))
    tid = lock_id(filler.address, h)
    feeder_stop.set()
    say("  the price feed stops; waiting for it to be more than 300 blocks old")
    while price_age() <= 300:
        time.sleep(5)
    rc_c = note(flow, "claim (filler-a)", "base", BASE.tx(filler, dep["escrow"], H.CLAIM, (bid, fs, cs)))
    check_ok(rc_c, "the buyer handed over its secret; filler-a claimed the USDC with both secrets, as it is owed")
    rc_r = note(flow, "reveal (filler-a, price stale)", "bittensor",
                BT.tx(filler, dep["hashpayin"], H.REVEAL, (tid, *H.claimed_secrets(dep, bid))))
    chk(rc_r["status_ok"], "the reveal succeeds although no Gamma can be minted now")
    rc_d = note(flow, "deliver (filler-a, price stale)", "bittensor",
                BT.tx(filler, dep["hashpayin"], "deliver(bytes32)", (tid,), gas=1_000_000))
    chk(not rc_d["status_ok"] and bt_lock(tid)["state"] == "revealed",
        "deliver fails while the price is stale and changes nothing; it can be retried")
    err = call_error(BT, dep["hashpayin"], buyer.address, "deliverPlain(bytes32)", (tid,))
    chk(err == "TooEarly", f"the plain TAO fallback before {FALLBACK_DELAY_S} s: reverts {err}")
    while bt_now() < bt_lock(tid)["revealed_at"] + FALLBACK_DELAY_S:
        time.sleep(1)
    before_tao = tao_free(ss58_of("buyer"))
    rc_p = note(flow, "deliverPlain (anyone; TAO to the buyer's coldkey)", "bittensor",
                BT.tx(k["outsider_bt"], dep["hashpayin"], "deliverPlain(bytes32)", (tid,)))
    got = tao_free(ss58_of("buyer")) - before_tao
    chk(rc_p["status_ok"] and got == rao, f"the buyer's coldkey got the {rao / RAO:.6f} TAO the filler locked")
    chk(BT.balance_wei(dep["hashpayin"]) == 0, "nothing left in HashPayIn")
    feed_price()
    results["flows"][flow].update(tao_to_buyer=rao / RAO, fallback_delay_s=FALLBACK_DELAY_S)
    return x * FEE_BPS // 10_000


def main() -> int:
    RUN.mkdir(parents=True, exist_ok=True)
    T.RUN = RUN
    stop_feed = threading.Event()

    def feeder():
        while not stop_feed.wait(15):
            try:
                feed_price()
            except Exception as e:
                say(f"  (price feed failed: {e})")

    ok = False
    try:
        k = setup()
        k["outsider_bt"] = k["payer"]  # a third party on Bittensor, not part of any trade
        threading.Thread(target=feeder, daemon=True).start()
        buyer_cold = pub(ss58_of("buyer"))
        hk_name = fresh_gamma_hotkey("buyer", "h")
        buyer_hk = pub(ensure_hotkey("buyer", hk_name))
        say(f"\n  buyer: Base {k['buyer3'].address}; Gamma to {ss58_of('buyer')} at buyer/{hk_name}")
        scenario_no_access()
        fees = scenario_pay_in(k, buyer_cold, buyer_hk)["fee"]
        fees += scenario_cash_out(k)["fee"]
        fees += scenario_match(k, buyer_cold, buyer_hk)["fee"]
        fees += scenario_any_subnet(k, buyer_cold, buyer_hk)
        fees += scenario_failures(k, buyer_cold, buyer_hk, stop_feed)
        chk(usdc_of(k["treasury"].address) == fees, f"the fees held for the treasury are exactly the trades' fees "
            f"({fees / USDC} USDC)")
        note("fees", "sendFees USDC (anyone)", "base",
             BASE.tx(k["outsider"], dep["escrow"], "sendFees(address)", (dep["usdc"],)))
        chk(T.usdc_of(k["treasury"].address) == fees and T.usdc_of(dep["escrow"]) == 0,
            "anyone can send the fees on: the treasury got exactly them, and the escrow is empty")
        ok = all(c["ok"] for c in results["checks"])
        section("STEP 3h PASS" if ok else "STEP 3h FAIL")
    except CheckFailed as e:
        section(f"STEP 3h FAIL: {e}")
    finally:
        stop_feed.set()
        for n in list(T.procs):
            T.stop(n)
        results["deployment"] = dep
        (RUN / "step3h.json").write_text(json.dumps(results, indent=1, default=hx))
        say(f"  results: {RUN.relative_to(ROOT)}/step3h.json")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
