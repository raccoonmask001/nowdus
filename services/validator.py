"""Test validator: checks a delivery on the Bittensor chain and signs it for the escrow.

PLACEHOLDER for the prototype: one test key attests deliveries so the Base escrow can
release USDC. In production this is replaced by an existing cross-chain messaging layer.

POST /attest {"escrow_id", "terms": {kind, netuid, a, b, amount}, "evidence": {...}}
  evidence for gamma / gamma_burn: {"evm_tx": "0x…"}  (a PayIn transaction on the Bittensor EVM)
  evidence for alpha:              {"block_hash": "0x…", "extrinsic_idx": n}  (a native transfer_stake)
Returns {"signature", "digest", "delivery": {...}} or 4xx {"error"}.
"""

from __future__ import annotations

import json
import re
import threading
import time

from common import (CONFIG, ROOT, JsonServer, b32, deployment, hx, log, terms_hash)
from eth_account import Account
from eth_account.messages import encode_defunct
from eth_utils import keccak

import bittensor as bt
from bittensor.evm.addresses import pubkey_to_ss58
from nowdus import BASE, BT, evm_key

NAME = "validator"
USED_FILE = ROOT / "runs" / "validator-used.json"
ATTEST_LOG = ROOT / "runs" / "validator-attestations.jsonl"
PAID_IN = "0x" + keccak(text="PaidIn(address,bytes32,bytes32,uint64,uint64)").hex()
PAID_IN_STAKE = "0x" + keccak(text="PaidInWithStake(address,bytes32,bytes32,bytes32,uint64,uint64)").hex()
LOCK_OUT = ("address", "uint64", "bool", "address", "uint128", "bytes32")

key = evm_key("validator")  # PLACEHOLDER attester key
dep = deployment()
used: set[str] = set(json.loads(USED_FILE.read_text())) if USED_FILE.exists() else set()
lock = threading.Lock()
_client = None


class Refused(Exception):
    pass


def native():
    global _client
    if _client is None:
        _client = bt.Subtensor("ws://" + CONFIG["bittensor_rpc"].split("://")[1])
    return _client


def finalized_number() -> int:
    h = BT.rpc_result("chain_getFinalizedHead", [])
    return int(BT.rpc_result("chain_getHeader", [h])["number"], 16)


def wait_final(block: int, timeout: float = 60) -> None:
    end = time.time() + timeout
    while finalized_number() < block:
        if time.time() > end:
            raise Refused(f"delivery block {block} not finalized yet")
        time.sleep(0.5)


HASH = re.compile(r"0x[0-9a-fA-F]{64}")


def check_gamma(terms: dict, ev: dict) -> dict:
    txh = ev.get("evm_tx") or ""
    if not HASH.fullmatch(txh):
        raise Refused("evidence must name the delivery transaction (evm_tx)")
    rc = BT.receipt(txh)
    if not rc or not rc["status_ok"]:
        raise Refused("delivery transaction not found or failed")
    payin = dep["payin"].lower()
    if (rc.get("to") or "").lower() != payin:
        raise Refused("delivery was not made through the known PayIn contract")
    if BT.call(dep["payin"], "netuid()", (), ("uint16",)) != terms["netuid"]:
        raise Refused("PayIn contract is for another subnet")
    if rc["block"] <= int(terms["after"]):
        raise Refused("delivery is older than the order")
    allowed = {PAID_IN_STAKE} if terms["kind"] == "gamma_burn" else {PAID_IN, PAID_IN_STAKE}
    for lg in rc["logs"]:
        if lg["address"].lower() != payin or lg["topics"][0] not in allowed:
            continue
        payer, coldkey, hotkey = b32(lg["topics"][1]), b32(lg["topics"][2]), b32(lg["topics"][3])
        if payer != b32(terms["c"]):
            raise Refused("delivery was not made by the awarded filler")
        data = bytes.fromhex(lg["data"][2:])
        gamma = int.from_bytes(data[-32:], "big")
        if coldkey == b32(terms["a"]) and hotkey == b32(terms["b"]) and gamma >= int(terms["amount"]):
            wait_final(rc["block"])
            ts = int(BT.rpc_result("eth_getBlockByNumber", [rc["blockNumber"], False])["timestamp"], 16)
            return {"key": f"evm:{txh.lower()}", "block": rc["block"], "timestamp": ts, "gamma": gamma,
                    "burned_alpha": lg["topics"][0] == PAID_IN_STAKE, "payer": "0x" + lg["topics"][1][-40:]}
    need = "burned-alpha delivery (PaidInWithStake)" if terms["kind"] == "gamma_burn" else "delivery"
    raise Refused(f"no {need} of at least {terms['amount']} gamma units to that deposit in the transaction")


def check_alpha(terms: dict, ev: dict) -> dict:
    bh, idx = ev.get("block_hash") or "", ev.get("extrinsic_idx")
    if not HASH.fullmatch(bh) or not isinstance(idx, int):
        raise Refused("evidence must name the delivery block_hash and extrinsic_idx")
    header = BT.rpc_result("chain_getHeader", [bh])
    if not header:
        raise Refused("delivery block not found")
    number = int(header["number"], 16)
    if BT.rpc_result("chain_getBlockHash", [number]) != bh:
        raise Refused("delivery block is not on the canonical chain")
    if number <= int(terms["after"]):
        raise Refused("delivery is older than the order")
    c = native()
    block = c.block_info(number)
    if not (0 <= idx < len(block.extrinsics)) or block.extrinsics[idx] is None:
        raise Refused("no such extrinsic")
    call = block.extrinsics[idx]["call"]
    args = {a["name"]: a["value"] for a in call["call_args"]}
    if (call["call_module"], call["call_function"]) != ("SubtensorModule", "transfer_stake"):
        raise Refused("delivery is not a transfer_stake")
    if as_ss58(block.extrinsics[idx].get("address")) != pubkey_to_ss58(b32(terms["c"])):
        raise Refused("transfer_stake was not sent by the seller")
    if not (args["destination_coldkey"] == pubkey_to_ss58(b32(terms["a"]))
            and args["hotkey"] == pubkey_to_ss58(b32(terms["b"]))
            and args["origin_netuid"] == args["destination_netuid"] == terms["netuid"]
            and int(args["alpha_amount"]) >= int(terms["amount"])):
        raise Refused("transfer_stake does not match the terms")
    events = [e for e in c.query(("System", "Events"), None, block=number) if e.get("extrinsic_idx") == idx]
    if not any(e["event_id"] == "ExtrinsicSuccess" for e in events):
        raise Refused("transfer_stake did not succeed")
    wait_final(number)
    return {"key": f"bt:{bh.lower()}:{idx}", "block": number, "timestamp": unix_seconds(block.timestamp),
            "alpha": int(args["alpha_amount"]), "from": block.extrinsics[idx].get("address")}


def as_ss58(addr) -> str | None:
    if isinstance(addr, (bytes, bytearray)):
        return pubkey_to_ss58(bytes(addr))
    if isinstance(addr, str) and addr.startswith("0x") and len(addr) == 66:
        return pubkey_to_ss58(b32(addr))
    return addr


def unix_seconds(ts) -> int | None:
    if ts is None:
        return None
    if hasattr(ts, "timestamp"):
        return int(ts.timestamp())
    ts = int(ts)
    return ts // 1000 if ts > 10**12 else ts


def attest(_m, body: dict):
    try:
        eid, terms, ev = b32(body["escrow_id"]), body["terms"], body.get("evidence") or {}
        esc = dep["escrow"]
        payer, deadline, settled, payee, amount, th = BASE.call(esc, "locks(bytes32)", (eid,), LOCK_OUT)
        if int(payer, 16) == 0:
            raise Refused("no such lock in the escrow")
        if settled:
            raise Refused("lock already settled")
        now = int(BASE.rpc_result("eth_getBlockByNumber", ["latest", False])["timestamp"], 16)
        if now > deadline:
            raise Refused("lock deadline passed")
        if terms_hash(terms) != th:
            raise Refused("terms do not match the lock")
        delivery = check_gamma(terms, ev) if terms["kind"] in ("gamma", "gamma_burn") else check_alpha(terms, ev)
        with lock:
            if delivery["key"] in used:
                raise Refused("this delivery was already used for another claim")
            used.add(delivery["key"])
            USED_FILE.write_text(json.dumps(sorted(used)))
        digest = BASE.call(esc, "digest(bytes32)", (eid,), ("bytes32",))
        sig = Account.sign_message(encode_defunct(primitive=digest), key.key).signature
        rec = {"escrow_id": hx(eid), "payee": payee, "amount": amount, "terms": terms, "evidence": ev,
               "delivery": delivery, "attested_at": time.time()}
        with lock, ATTEST_LOG.open("a") as f:
            f.write(json.dumps(rec) + "\n")
        log(NAME, f"attested {hx(eid)[:10]}… {terms['kind']} delivery {delivery['key'][:24]}…")
        return 200, {"signature": hx(sig), "digest": hx(digest), "delivery": delivery}
    except Refused as e:
        log(NAME, f"refused {body.get('escrow_id', '?')[:10]}…: {e}")
        return 409, {"error": str(e)}


def health(_m, _b):
    return 200, {"ok": True, "attester": key.address}


if __name__ == "__main__":
    v = CONFIG["validator"]
    log(NAME, f"PLACEHOLDER attester {key.address}")
    JsonServer(NAME, v["host"], v["port"], {("POST", "/attest"): attest, ("GET", "/health"): health}).serve()
