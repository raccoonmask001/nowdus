"""Step 1, test A (pay in): a contract buys Gamma for a user in one transaction.

Needs the chain from scripts/step0.sh. Run: .venv/bin/python scripts/step1.py
Results go to runs/step1-<time>.json.
"""

from __future__ import annotations

import json
import secrets
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))
from nowdus import *  # noqa: E402,F403
from nowdus import ROOT, WEI_PER_RAO, RAO  # noqa: E402
from bittensor.evm.addresses import pubkey_to_ss58  # noqa: E402

NETUID = int(sys.argv[1]) if len(sys.argv) > 1 else 2
PAYIN_SIG = "payIn(bytes32,bytes32,uint64)"
PAIDIN_EVENT = "PaidIn(address,bytes32,bytes32,uint64,uint64)"
results: dict = {"netuid": NETUID, "flows": {}, "checks": []}


def record(name: str, rc: dict, **extra) -> None:
    results["flows"][name] = {"tx": rc["transactionHash"], "block": rc["block"], "gas": rc["gas"],
                              "status": "success" if rc["status_ok"] else "reverted", **extra}
    say(f"  tx {rc['transactionHash']} block {rc['block']} gas {rc['gas']} "
        f"{'success' if rc['status_ok'] else 'REVERTED'}")


def chk(ok: bool, what: str) -> None:
    results["checks"].append({"ok": bool(ok), "check": what})
    check(ok, what)


def pay_in(payer, contract: str, coldkey: bytes, hotkey: bytes, tao: float, min_gamma: int,
           gas: int | None = None) -> dict:
    data = calldata(PAYIN_SIG, (coldkey, hotkey, min_gamma))
    return send(payer, contract, data, value_wei=int(tao * RAO) * WEI_PER_RAO, gas=gas)


def main() -> None:
    section("chain")
    say(f"  evm chain id {int(rpc_result('eth_chainId', []), 16)}, block {block_number()}")
    chk(eth_call(GAMMA, "getGammaEnabled()", (), ("bool",)), "gamma on network-wide")
    chk(eth_call(SUBNET, "getSubnetGammaEnabled(uint16)", (NETUID,), ("bool",)),
        f"gamma on for service subnet {NETUID}")
    service = pub(ss58_of("owner", "default"))

    section("accounts")
    payer = evm_key("payer", fund_tao=100)
    say(f"  payer (EVM) {payer.address}, balance {balance_wei(payer.address) / 1e18:.4f} TAO")
    buyer = pub(ss58_of("buyer"))
    hk_name = f"pay{secrets.token_hex(3)}"  # a fresh deposit hotkey for this run
    hk_ss58 = ensure_hotkey("buyer", hk_name)
    hk = pub(hk_ss58)
    say(f"  buyer coldkey {ss58_of('buyer')}, new deposit hotkey buyer/{hk_name} {hk_ss58}")

    section("deploy PayIn")
    pool = secrets.token_bytes(32)
    rc = deploy(payer, "PayIn", ["uint16", "bytes32"], [NETUID, pool])
    contract = rc["contractAddress"]
    record("deploy_payin", rc, contract=contract)
    chk(rc["status_ok"], "PayIn deployed")
    self_acct = eth_call(contract, "self()", (), ("bytes32",))
    chk(self_acct == mapped_account(contract), "self() is the contract's mapped account")
    owned, owner = hotkey_owner(pool)
    chk(owned and owner == self_acct, "pool hotkey owned on-chain by the contract (tryAssociateHotkey)")
    results["contract"] = contract
    results["pool_hotkey"] = pubkey_to_ss58(pool)

    section("A1: pay in 10 TAO, contract opens the user's deposit")
    feed_price()
    alpha, value, quote = sim_mint_gamma(NETUID, 10 * RAO)
    say(f"  quote: 10 TAO -> {gamma_str(quote)} gamma (alpha {alpha / RAO:.6f}, value {value / RAO:.6f} TAO)")
    before = gamma_deposit(NETUID, hk)
    chk(not before["exists"], "user has no deposit at the new hotkey yet")
    rc = pay_in(payer, contract, buyer, hk, 10, quote * 95 // 100)
    ev = logs_of(rc, PAIDIN_EVENT, ["uint64", "uint64"])
    minted = ev[0][1] if ev else 0
    record("payin_new_deposit", rc, tao=10, minted_gamma=minted, quote_gamma=quote)
    chk(rc["status_ok"], "one transaction, success")
    after = gamma_deposit(NETUID, hk)
    say(f"  minted {gamma_str(minted)} gamma; quote was {gamma_str(quote)} "
        f"({(minted - quote) / quote * 100:+.3f}%)")
    chk(after["exists"] and after["coldkey"] == buyer, "deposit opened and belongs to the user's coldkey")
    chk(after["balance"] == minted, "user's deposit holds exactly the minted amount")
    chk(not after["has_cap"] and after["spendable"] == minted, "no daily cap, all spendable")
    chk(abs(minted - quote) <= quote * 5 // 100, "minted within 5% of the quote")
    chk(eth_call(contract, "poolBalance(uint16)", (NETUID,), ("uint64",)) == 0, "contract's own deposit is empty again")
    payin_gas = rc["gas"]

    section("A2: pay in 5 TAO to the same deposit")
    feed_price()
    quote2 = sim_mint_gamma(NETUID, 5 * RAO)[2]
    rc = pay_in(payer, contract, buyer, hk, 5, quote2 * 95 // 100)
    minted2 = logs_of(rc, PAIDIN_EVENT, ["uint64", "uint64"])[0][1]
    record("payin_existing_deposit", rc, tao=5, minted_gamma=minted2, quote_gamma=quote2)
    chk(rc["status_ok"], "success")
    bal = gamma_deposit(NETUID, hk)["balance"]
    chk(bal == minted + minted2, f"deposit grew by exactly {gamma_str(minted2)} gamma")

    section("A3: the user's hotkey spends 1 gamma at the service (CLI, native spend)")
    spent_before = gamma_spent(NETUID, service, hk)
    out = btcli("gamma", "spend", "--netuid", str(NETUID), "--service-hotkey", ss58_of("owner", "default"),
                "--amount-gamma", "1", "-w", "buyer", "-H", hk_name, "-y")
    spent_after = gamma_spent(NETUID, service, hk)
    say(f"  getGammaSpent: {gamma_str(spent_before)} -> {gamma_str(spent_after)}")
    chk(spent_after - spent_before == RAO, "getGammaSpent at the service grew by 1 gamma")
    chk(gamma_deposit(NETUID, hk)["balance"] == minted + minted2 - RAO, "deposit down by 1 gamma")
    results["flows"]["spend_native"] = {"blocks": 1, "fee": "0 (native spend pays no fee)"}

    section("A4: failed transfer undoes the mint (destination hotkey owned by another coldkey)")
    other_hk = pub(ss58_of("owner", "default"))  # owned by the owner coldkey, not the buyer
    feed_price()
    bal_before = balance_wei(payer.address)
    quote_before = sim_mint_gamma(NETUID, 10 * RAO)[2]
    rc = pay_in(payer, contract, buyer, other_hk, 10, 1, gas=payin_gas * 3)
    record("payin_bad_destination", rc, tao=10)
    chk(not rc["status_ok"], "transaction reverted")
    lost = bal_before - balance_wei(payer.address)
    say(f"  payer lost {lost / 1e18:.9f} TAO (fee {rc['fee_wei'] / 1e18:.9f})")
    chk(lost == rc["fee_wei"], "payer lost only the gas fee: the 10 TAO came back")
    chk(eth_call(contract, "poolBalance(uint16)", (NETUID,), ("uint64",)) == 0, "no Gamma left in the contract")
    chk(not gamma_deposit(NETUID, other_hk)["exists"], "no deposit opened at the other hotkey")
    quote_after = sim_mint_gamma(NETUID, 10 * RAO)[2]
    say(f"  quote for 10 TAO before {gamma_str(quote_before)}, after {gamma_str(quote_after)}")

    section("A5: minimum not met reverts")
    feed_price()
    quote = sim_mint_gamma(NETUID, 1 * RAO)[2]
    rc = pay_in(payer, contract, buyer, hk, 1, quote * 2, gas=payin_gas * 3)
    record("payin_min_not_met", rc, tao=1)
    chk(not rc["status_ok"], "reverted when minGamma is above what the mint gives")

    section("Q3: why the pool hotkey must be owned by the contract")
    griefer = ensure_wallet("griefer", fund_tao=50)
    feed_price()
    # Raw calls, so the chain (not btcli's pre-check) decides.
    def raw_mint(hotkey: bytes) -> tuple[bool, str]:
        ok, out = btcli_try("call", "SubtensorModule.mint_gamma", "--args", json.dumps({
            "hotkey": pubkey_to_ss58(hotkey), "netuid": NETUID, "amount": RAO, "min_amount_out": 0,
            "daily_spend_cap": None}), "-w", "griefer", "-y", "--no-mev-shield")
        err = next((w for w in ("NonAssociatedColdKey", "Invalid") if w in out), out[-200:])
        return ok, err

    ok, err = raw_mint(secrets.token_bytes(32))
    say(f"  control, griefer mints into a fresh unowned hotkey: {'accepted' if ok else 'refused: ' + err}")
    chk(ok, "the same raw mint works at an unowned hotkey")
    feed_price()
    ok, err = raw_mint(pool)
    say(f"  griefer mints into the contract's pool hotkey: {'accepted' if ok else 'refused: ' + err}")
    chk(not ok, "another coldkey cannot open a deposit at the contract's owned pool hotkey")
    results["griefer_mint_into_pool"] = "accepted" if ok else f"refused by the chain ({err})"

    taken = secrets.token_bytes(32)
    btcli("tx", "associate-hotkey", "--hotkey", pubkey_to_ss58(taken), "-w", "griefer", "-y")
    chk(hotkey_owner(taken)[1] == pub(griefer), "griefer owns a hotkey before the contract claims it")
    rc = deploy(payer, "PayIn", ["uint16", "bytes32"], [NETUID, taken], gas=3_000_000)
    record("deploy_payin_taken_hotkey", rc)
    chk(not rc["status_ok"], "deploy with a hotkey another coldkey owns reverts (PoolHotkeyNotOwned)")

    section("Q5: stale TAO/USD price")
    say("  waiting for the feed to pass 300 blocks ...")
    while (age := price_age()) <= 300:
        time.sleep(max(1, (301 - age) * 0.25))
    say(f"  price age {price_age()} blocks")
    sim = sim_mint_gamma(NETUID, 1 * RAO)
    chk(sim is None, "simMintGamma fails once the feed is older than 300 blocks")
    rc = pay_in(payer, contract, buyer, hk, 1, 1, gas=payin_gas * 3)
    record("payin_stale_price", rc, tao=1)
    chk(not rc["status_ok"], "payIn reverts on a stale price (TAO refunded)")
    feed_price()
    chk(sim_mint_gamma(NETUID, 1 * RAO) is not None, "a new feed makes minting work again")

    section("STEP 1 PASS")


if __name__ == "__main__":
    out = ROOT / "runs" / f"step1-{time.strftime('%Y%m%d-%H%M%S')}.json"
    out.parent.mkdir(exist_ok=True)
    try:
        main()
        results["pass"] = True
    except CheckFailed as e:
        results["pass"] = False
        say(f"\nSTEP 1 FAIL: {e}")
    finally:
        out.write_text(json.dumps(results, indent=2, default=lambda b: "0x" + b.hex()))
        say(f"results: {out}")
    sys.exit(0 if results["pass"] else 1)
