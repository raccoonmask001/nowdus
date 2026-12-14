"""The treasury: what happens to the fees the escrows take (fee_bps of each trade's coin side).

The treasury is one address, the same on every chain, fixed when the escrows are deployed: they
send their fees nowhere else. It only ever holds fees, never a customer's coins, so it can be a
hardware wallet or a multisig. With fee_policy hold (the default) the coins stay there, to be
handled by hand from a wallet.

  status   what the escrows hold for the treasury, and what the treasury holds
  collect  sendFees on every escrow and coin: the fees go to the treasury. Any key with a little
           gas can send them (--key-file), so the treasury's own key can stay offline.
  buy      fee_policy buy_alpha or buy_and_burn, with the treasury's key (it signs the trades),
           so only for a treasury kept as a key on a server: the treasury's coins, beyond a reserve of each
           chain's own coin for gas, buy our subnet's alpha through nowdus itself, staked on our
           subnet owner's hotkey (or treasury.stake_hotkey); buy_and_burn then burns it
           (StakingV2.burnAlpha). At most treasury.max_buy_usd a run, so the buying is spread out
           and moves the pool less. hold keeps the coins.
  run      collect, then buy

Keys: --key-file, or NOWDUS_KEY_FILE, or the local key named treasury.key. Every step is safe to
repeat.

Buying our alpha with the fees puts TAO into our subnet's pool, behind the alpha miners are paid
in. The treasury's own trades pay the fee like any other, back to the treasury. Each is journaled
with its secret in STATE_DIR/treasury/trades, so `agent.py --state DIR resume ID` can finish one
after a crash. Its buys are kept in STATE_DIR/treasury/ledger.json. Prints one JSON object.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

import agent as A
import hashlock as H
import hl_client as C
import identity
from common import CONFIG, STATE_DIR, hx
from eth_account import Account

from chain import BT, OUTSIDE, RAO, STAKING, mapped_account, ss58_encode, stake_of, storage
from nowdus import EVM_KEYS

TREASURY = {"key": "treasury", "min_buy_usd": 20.0, "max_buy_usd": 1000.0, "gas_reserve_usd": 5.0, "stake_hotkey": None,
            **CONFIG.get("treasury", {})}
POLICY = CONFIG["fee_policy"]
LEDGER = STATE_DIR / "treasury" / "ledger.json"  # the buys
A.STATE = STATE_DIR / "treasury" / "trades"  # the treasury's trades, journaled with their secrets
OURS = identity.NETUID
USD6 = 10**6
MIN_TRADE6 = USD6 // 10  # no trade under 0.10 USD


def load_ledger() -> dict:
    if LEDGER.exists():
        return json.loads(LEDGER.read_text())
    return {"buys": []}


def save_ledger(led: dict) -> None:
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    tmp = LEDGER.with_suffix(".tmp")
    tmp.write_text(json.dumps(led, indent=1, default=hx))
    os.replace(tmp, LEDGER)


def load_key(path: str | None, treasury: bool = True):
    """The key to sign with; `treasury`: it must be the treasury's own (buy signs its trades)."""
    path = path or os.environ.get("NOWDUS_KEY_FILE")
    f = Path(path).expanduser() if path else EVM_KEYS / f"{TREASURY['key']}.key"
    if not f.exists():
        raise SystemExit(f"no key at {f}: give --key-file")
    key = Account.from_key(f.read_text().strip())
    if treasury and key.address.lower() != H.deployment()["treasury"].lower():
        raise SystemExit(f"{key.address} is not the treasury the escrows pay ({H.deployment()['treasury']})")
    return key


def our_hotkey() -> bytes:
    if TREASURY["stake_hotkey"]:
        return A.key32(TREASURY["stake_hotkey"])
    hk = storage("SubtensorModule", "SubnetOwnerHotkey", OURS.to_bytes(2, "little"))
    if not hk or hk == bytes(32):
        raise SystemExit(f"subnet {OURS} has no owner hotkey: set treasury.stake_hotkey")
    return hk


def holdings(dep: dict, addr: str) -> list[dict]:
    """The treasury's coins, each with its USD value and what of it may be spent (a chain's own
    coin keeps gas_reserve_usd for gas)."""
    out = []
    for chain, c in dep["chains"].items():
        for sym, token in c["tokens"].items():
            amount = H.balance(dep, sym, addr, chain)
            usd = H.usd6(sym, amount, chain) if amount else 0
            spendable = amount
            if token.lower() == H.NATIVE:
                keep = H.from_usd6(sym, int(TREASURY["gas_reserve_usd"] * USD6), chain)
                spendable = max(0, amount - keep)
            out.append({"chain": chain, "token": sym, "amount": amount, "usd6": usd, "spendable": spendable,
                        "spendable_usd6": H.usd6(sym, spendable, chain) if spendable else 0})
    return sorted(out, key=lambda h: -h["spendable_usd6"])


# ---------- steps ----------

def status(_key=None) -> dict:
    dep = H.deployment()
    held = {chain: {sym: OUTSIDE[chain].call(c["escrow"], "fees(address)", (a,), ("uint256",)) / 10 ** H.decimals(chain, sym)
                    for sym, a in c["tokens"].items()} for chain, c in dep["chains"].items()}
    return {"policy": POLICY, "treasury": dep["treasury"], "our_netuid": OURS, "held_in_escrows": held,
            "treasury_coins": [{**{k: h[k] for k in ("chain", "token")},
                                "amount": h["amount"] / 10 ** H.decimals(h["chain"], h["token"]), "usd": h["usd6"] / USD6}
                               for h in holdings(dep, dep["treasury"]) if h["amount"]],
            "bought_usd": sum(b["usd"] for b in load_ledger()["buys"] if b["status"] == "delivered")}


def collect(key) -> dict:
    """Sends every escrow's fees on to the treasury."""
    dep, sent = H.deployment(), []
    for chain, c in dep["chains"].items():
        for sym, token in c["tokens"].items():
            fee = OUTSIDE[chain].call(c["escrow"], "fees(address)", (token,), ("uint256",))
            if not fee:
                continue
            row = {"chain": chain, "token": sym, "amount": fee / 10 ** H.decimals(chain, sym)}
            try:
                rc = OUTSIDE[chain].tx(key, c["escrow"], "sendFees(address)", (token,))
                row.update(ok=rc["status_ok"], tx=rc["transactionHash"])
            except Exception as e:  # no gas on that chain, or its RPC is down: the fees wait there
                row.update(ok=False, error=str(e)[:200])
            sent.append(row)
    return {"sent": sent}


def trade(key, netuid: int, h: dict, amount: int, coldkey: bytes, hotkey: bytes | None, want: str, purpose: str) -> dict:
    s, sh = H.new_secret()
    A.save({"kind": "pay_in", "secret_hash": hx(sh), "t0": time.time(), "status": "posting", "purpose": purpose}, s)
    rec = C.buy(key, netuid, amount, coldkey, hotkey, want, 0, token=h["token"], chain=h["chain"], secret=s,
                journal=A.journaled(s))
    rec["purpose"] = purpose
    A.save(rec, s)
    return A.shown(rec)


def spend(key, usd6: int, netuid: int, coldkey: bytes, hotkey: bytes | None, want: str, purpose: str) -> list[dict]:
    """Spends `usd6` of the treasury's coins, the largest first, in trades of at most the size limit."""
    dep, done = H.deployment(), []
    for h in holdings(dep, key.address):
        while usd6 >= MIN_TRADE6 and h["spendable_usd6"] >= MIN_TRADE6:
            take = min(usd6, h["spendable_usd6"], H.MAX_USD * USD6)
            amount = min(h["spendable"], H.from_usd6(h["token"], take, h["chain"]))
            rec = trade(key, netuid, h, amount, coldkey, hotkey, want, purpose)
            rec.update(chain=h["chain"], token=h["token"], usd=take / USD6)
            done.append(rec)
            if rec["status"] != "delivered":  # e.g. no gas on that chain: go on with the next coin
                break
            usd6 -= take
            h["spendable"] -= amount
            h["spendable_usd6"] -= take
        if usd6 < MIN_TRADE6:
            break
    return done


def buy(key) -> dict:
    if POLICY == "hold":
        return {"bought": [], "action": "hold: the fees stay in the coins they were paid in"}
    dep, led = H.deployment(), load_ledger()
    free = sum(h["spendable_usd6"] for h in holdings(dep, key.address))
    if free < TREASURY["min_buy_usd"] * USD6:
        return {"bought": [], "action": f"under {TREASURY['min_buy_usd']} USD to spend ({max(free, 0) / USD6:.2f})"}
    hk, ck = our_hotkey(), mapped_account(key.address)
    out = []
    free = min(free, int(TREASURY["max_buy_usd"] * USD6))
    for rec in spend(key, free, OURS, ck, hk, "alpha", f"buy subnet {OURS} alpha"):
        b = {"usd": rec["usd"], "status": rec["status"], "order": rec.get("order"), "alpha": rec.get("delivered", 0) / RAO,
             "t": time.time()}
        if rec["status"] == "delivered" and POLICY == "buy_and_burn":
            alpha = rec["delivered"]
            before = stake_of(hk, ck, OURS)
            rc = BT.tx(key, STAKING, "burnAlpha(bytes32,uint256,uint256)", (hk, alpha, OURS))
            b.update(burned=rc["status_ok"] and before - stake_of(hk, ck, OURS) >= alpha, burn_tx=rc["transactionHash"])
        led["buys"].append(b)
        out.append(b)
        save_ledger(led)
    return {"bought": out, "stake_hotkey": ss58_encode(hk)}


def run(key) -> dict:
    return {"collect": collect(key), "buy": buy(key)}


STEPS = {"status": status, "collect": collect, "buy": buy, "run": run}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("step", choices=STEPS)
    ap.add_argument("--key-file")
    a = ap.parse_args(argv)
    key = None if a.step == "status" else load_key(a.key_file, treasury=a.step != "collect")
    print(json.dumps(STEPS[a.step](key), indent=1, default=hx))
    return 0


if __name__ == "__main__":
    sys.exit(main())
