"""nowdus agent CLI: buy and sell through the gateway with one EVM key, from a program or a shell.

Every command prints one JSON object on stdout. The key is read from a file (--key-file, or the
file named by NOWDUS_KEY_FILE: a 0x-prefixed hex private key) and is never printed. Before
anything is locked, each trade is journaled with its secret in the state folder (--state, default
~/.nowdus/trades; files only the user can read), so `resume` can finish it after a crash. Keep the
journal until the trade ends: without the secret, a trade can't finish (every lock then goes back
after its deadline). A buy with USDC needs one signature and no gas; other coins need gas for the
approve and lock. Run `keeper` alongside to complete or refund this key's own locks if it stops.

  whoami                                   the key's address, its Bittensor coldkey, balances
  orders                                   live orders at the gateway
  order ID                                 one order, as the gateway has it
  estimate --netuid N --usd X [--want W]   what the subnet's pool gives for X dollars (the price a
                                           filler must beat to earn score)
  buy --netuid N --amount X --coldkey C [--hotkey H] [--want gamma|alpha|tao] [--token USDC]
      [--chain base] [--min-out X]         pay X of the coin; Gamma, alpha or TAO to C (and H)
  sell --netuid N (--alpha X --stake-hotkey H | --tao X) [--token USDC] [--chain base]
      [--min-amount X] [--payout-key-file F] [--rest]
                                           sell alpha (this key's stake on H) or TAO for the coin
  resume ID                                finish a journaled trade: check the filler's lock, hand
                                           over the secret, see it paid
  cancel ID                                withdraw an open or resting order
  trades                                   the journaled trades and their last status
  keeper [--every S]                       complete or refund this key's locks, forever

C and H are ss58 addresses, 0x public keys, or WALLET and WALLET/HOTKEY of a local wallet. Amounts
are in whole units (12.5 USDC; 0.3 alpha); --min-out is in Gamma, alpha or TAO.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from decimal import Decimal
from pathlib import Path

import hashlock as H
import hl_client as C
from common import gateway_url, http, hx
from eth_account import Account

from chain import ALPHA, RAO, eth_call, mapped_account, pub, sim_mint_gamma, ss58_of

STATE = Path(os.environ.get("NOWDUS_STATE") or Path.home() / ".nowdus" / "trades")


def out(obj) -> int:
    print(json.dumps(obj, indent=1, default=hx))
    return 0 if not (isinstance(obj, dict) and obj.get("error") and not obj.get("status")) else 1


class Refused(Exception):
    """The command can't run as asked (bad arguments, no key): the message says why."""


def load_key(path: str | None):
    path = path or os.environ.get("NOWDUS_KEY_FILE")
    if not path:
        raise Refused("give --key-file, or NOWDUS_KEY_FILE")
    return Account.from_key(Path(path).expanduser().read_text().strip())


def key32(x: str) -> bytes:
    """An ss58 address, a 0x public key, WALLET or WALLET/HOTKEY of a local wallet."""
    if x.startswith("0x"):
        b = bytes.fromhex(x[2:])
        if len(b) != 32:
            raise Refused(f"{x}: not 32 bytes")
        return b
    if "/" in x:
        return pub(ss58_of(*x.split("/", 1)))
    if len(x) < 40:  # a wallet name
        return pub(ss58_of(x))
    return pub(x)


def units(x: str, decimals: int) -> int:
    v = Decimal(x) * (Decimal(10) ** decimals)
    if v != v.to_integral_value() or v < 0:
        raise Refused(f"{x}: more decimals than the coin has ({decimals}), or negative")
    return int(v)


# ---------- the journal ----------

def journal_path(rec: dict) -> Path:
    return STATE / f"{rec['secret_hash'][2:18]}.json"


def save(rec: dict, secret: bytes) -> None:
    """Atomically, readable only by the user: the record with the secret."""
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = journal_path(rec)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({**rec, "secret": hx(secret), "saved": time.time()}, f, default=hx)
    os.replace(tmp, path)


def find(ident: str) -> tuple[dict, bytes]:
    for f in sorted(STATE.glob("*.json")):
        j = json.loads(f.read_text())
        if ident in (j.get("order"), f.stem, j.get("secret_hash")):
            return j, bytes.fromhex(j.pop("secret")[2:])
    raise Refused(f"no journaled trade {ident} in {STATE}")


def shown(rec: dict) -> dict:
    """The record without the secret and the full order."""
    r = {k: v for k, v in rec.items() if k not in ("secret", "o")}
    a = r.get("award")
    if a:
        r["award"] = {k: a.get(k) for k in ("by", "uid", "out", "amount", "lock_kind", "payee", "deliver_to", "filler_hash")
                      if k in a}
    return r


def journaled(secret: bytes):
    def j(rec: dict) -> None:
        save(rec, secret)
    return j


# ---------- commands ----------

def whoami(a) -> dict:
    """The key's address, the Bittensor coldkey it maps to, its coins, TAO and alpha."""
    import estimates
    return estimates.holdings(load_key(a.key_file).address)


def orders(_a) -> dict:
    st, r = http("GET", gateway_url("/orders"))
    return r if st == 200 else {"error": r}


def order(a) -> dict:
    st, r = http("GET", gateway_url(f"/orders/{a.id}"))
    return r if st == 200 else {"error": r.get("error", r)}


def estimate(a) -> dict:
    rao = H.usd_to_rao(units(a.usd, 6))
    if a.want == "tao":
        got = rao
    elif a.want == "alpha":
        got = eth_call(ALPHA, "simSwapTaoForAlpha(uint16,uint64)", (a.netuid, rao), ("uint256",))
    else:
        got = sim_mint_gamma(a.netuid, rao)[2]
    return {"netuid": a.netuid, "usd": a.usd, "want": a.want or "gamma", "tao": rao / RAO, "pool_out": got / RAO}


def buy(a) -> dict:
    key = load_key(a.key_file)
    s, h = H.new_secret()
    rec0 = {"kind": "pay_in", "secret_hash": hx(h), "t0": time.time(), "status": "posting"}
    save(rec0, s)  # before the order exists: the secret is never only in memory
    rec = C.buy(key, a.netuid, units(a.amount, H.decimals(a.chain, a.token)), key32(a.coldkey),
                key32(a.hotkey) if a.hotkey else None, a.want, units(a.min_out, 9), token=a.token, chain=a.chain,
                release=not a.stop_after_lock, secret=s, journal=journaled(s))
    save(rec, s)
    return shown(rec)


def sell(a) -> dict:
    key = load_key(a.key_file)
    payout = load_key(a.payout_key_file) if a.payout_key_file else key
    if (a.alpha is None) == (a.tao is None):
        raise Refused("give --alpha with --stake-hotkey, or --tao")
    if a.alpha is not None and not a.stake_hotkey:
        raise Refused("--alpha needs --stake-hotkey")
    s, h = H.new_secret()
    save({"kind": "cash_out", "secret_hash": hx(h), "t0": time.time(), "status": "posting"}, s)
    amount = units(a.alpha if a.alpha is not None else a.tao, 9)
    rec = C.sell(key, a.netuid, amount, key32(a.stake_hotkey) if a.alpha is not None else None, payout,
                 units(a.min_amount, H.decimals(a.chain, a.token)), rest=a.rest, token=a.token, chain=a.chain,
                 release=not a.stop_after_lock, secret=s, journal=journaled(s))
    save(rec, s)
    return shown(rec)


def resume(a) -> dict:
    rec, s = find(a.id)
    key = load_key(a.key_file)
    if rec.get("kind") == "cash_out":
        payout = load_key(a.payout_key_file) if a.payout_key_file else key
        rec = C.resume_sell(key, payout, rec, s)
    else:
        rec = C.resume_buy(key, rec, s)
    save(rec, s)
    return shown(rec)


def cancel(a) -> dict:
    st, r = C.cancel(load_key(a.key_file), a.id)
    return r if st == 200 else {"error": r.get("error", r)}


def trades(_a) -> dict:
    rows = []
    for f in sorted(STATE.glob("*.json")):
        j = json.loads(f.read_text())
        rows.append({"id": f.stem, "order": j.get("order"), "kind": j.get("kind"), "status": j.get("status"),
                     "error": j.get("error"), "saved": j.get("saved")})
    return {"state": str(STATE), "trades": rows}


def keeper(a) -> int:
    from keeper import Keeper
    key = load_key(a.key_file)
    k = Keeper(f"agent-{key.address[2:10].lower()}-keeper", key, H.deployment(),
               only={key.address, hx(mapped_account(key.address))})
    k.run(a.every)
    return 0


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="nowdus-agent", description=__doc__.split("\n")[0])
    ap.add_argument("--key-file", help="file with the EVM private key (default: $NOWDUS_KEY_FILE)")
    ap.add_argument("--state", help=f"journal folder (default: {STATE})")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("whoami").set_defaults(fn=whoami)
    sub.add_parser("orders").set_defaults(fn=orders)
    p = sub.add_parser("order")
    p.add_argument("id")
    p.set_defaults(fn=order)
    p = sub.add_parser("estimate")
    p.add_argument("--netuid", type=int, required=True)
    p.add_argument("--usd", required=True)
    p.add_argument("--want", choices=("gamma", "alpha", "tao"))
    p.set_defaults(fn=estimate)
    p = sub.add_parser("buy")
    p.add_argument("--netuid", type=int, required=True)
    p.add_argument("--amount", required=True)
    p.add_argument("--coldkey", required=True)
    p.add_argument("--hotkey")
    p.add_argument("--want", choices=("gamma", "alpha", "tao"))
    p.add_argument("--token", default="USDC")
    p.add_argument("--chain", default="base")
    p.add_argument("--min-out", default="0")
    p.add_argument("--stop-after-lock", action="store_true", help=argparse.SUPPRESS)  # tests of resume
    p.set_defaults(fn=buy)
    p = sub.add_parser("sell")
    p.add_argument("--netuid", type=int, required=True)
    p.add_argument("--alpha")
    p.add_argument("--stake-hotkey")
    p.add_argument("--tao")
    p.add_argument("--token", default="USDC")
    p.add_argument("--chain", default="base")
    p.add_argument("--min-amount", default="0")
    p.add_argument("--payout-key-file")
    p.add_argument("--rest", action="store_true", help="rest for matching if no quote meets --min-amount")
    p.add_argument("--stop-after-lock", action="store_true", help=argparse.SUPPRESS)  # tests of resume
    p.set_defaults(fn=sell)
    p = sub.add_parser("resume")
    p.add_argument("id")
    p.add_argument("--payout-key-file")
    p.set_defaults(fn=resume)
    p = sub.add_parser("cancel")
    p.add_argument("id")
    p.set_defaults(fn=cancel)
    sub.add_parser("trades").set_defaults(fn=trades)
    p = sub.add_parser("keeper")
    p.add_argument("--every", type=float, default=2.0)
    p.set_defaults(fn=keeper)
    return ap


def run(argv: list[str]) -> dict | int:
    """Runs one command; its result. Raises Refused when it can't run as asked."""
    global STATE
    a = parser().parse_args(argv)
    if a.state:
        STATE = Path(a.state).expanduser()
    return a.fn(a)


def main(argv: list[str] | None = None) -> int:
    try:
        r = run(sys.argv[1:] if argv is None else argv)
    except Refused as e:
        print(json.dumps({"error": str(e)}))
        return 1
    return r if isinstance(r, int) else out(r)


if __name__ == "__main__":
    sys.exit(main())
