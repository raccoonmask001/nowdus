"""Step 2, test B (the match): a seller's alpha becomes a buyer's Gamma, paid in USDC.

Needs the chain from scripts/step0.sh. Run: .venv/bin/python scripts/step2.py
Results go to runs/step2-<time>.json.
"""

from __future__ import annotations

import json
import secrets
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))
from nowdus import *  # noqa: E402,F403
from nowdus import ROOT, RAO, TAO_USD_PRICE  # noqa: E402
from bittensor.evm.addresses import h160_to_ss58  # noqa: E402

NETUID = int(sys.argv[1]) if len(sys.argv) > 1 else 2
ALPHA = "0x0000000000000000000000000000000000000808"
USDC = 10**6  # mock USDC base units per dollar
FEE_BPS = 50  # 0.5%
ORDER_USDC = 1_000 * USDC
MATCHED_EVENT = "Matched(uint256,address,bytes32,uint64,uint64,uint128,uint128)"
results: dict = {"netuid": NETUID, "flows": {}, "checks": []}


def record(name: str, rc: dict, **extra) -> None:
    results["flows"][name] = {"tx": rc["transactionHash"], "block": rc["block"], "gas": rc["gas"],
                              "status": "success" if rc["status_ok"] else "reverted", **extra}
    say(f"  {name}: tx {rc['transactionHash']} block {rc['block']} gas {rc['gas']} "
        f"{'success' if rc['status_ok'] else 'REVERTED'}")


def chk(ok: bool, what: str) -> None:
    results["checks"].append({"ok": bool(ok), "check": what})
    check(ok, what)


def tx(acct, to, sig, args=(), gas=None, name=None, **extra):
    rc = send(acct, to, calldata(sig, args), gas=gas)
    if name:
        record(name, rc, **extra)
    return rc


def usdc_of(token: str, addr: str) -> int:
    return eth_call(token, "balanceOf(address)", (addr,), ("uint256",))


def stake(hotkey: bytes, coldkey: bytes, block: int | None = None) -> int:
    data = "0x" + calldata("getStake(bytes32,bytes32,uint256)", (hotkey, coldkey, NETUID)).hex()
    r = rpc("eth_call", [{"to": STAKING, "data": data}, hex(block) if block is not None else "latest"])
    return int(r["result"], 16)


def pool_at(block: int) -> dict:
    out = {}
    for key, sig, typ in (("tao_in", "getTaoInPool(uint16)", "uint64"),
                          ("alpha_in", "getAlphaInPool(uint16)", "uint64"),
                          ("volume", "getSubnetVolume(uint16)", "uint256")):
        r = rpc("eth_call", [{"to": ALPHA, "data": "0x" + calldata(sig, (NETUID,)).hex()}, hex(block)])
        out[key] = int(r["result"], 16)
    return out


def nonce(ss58: str) -> int:
    return int(rpc_result("system_accountNextIndex", [ss58]))


def order_open(contract: str, oid: int) -> bool:
    return eth_call(contract, "orders(uint256)", (oid,),
                    ("address", "uint16", "bool", "bytes32", "bytes32", "uint128", "uint64"))[2]


def main() -> None:
    subprocess.run([str(ROOT / ".tools/foundry/forge"), "build", "-q", "--root", str(ROOT / "contracts")],
                   check=True)
    service_owner = ss58_of("owner")
    owner_nonces = (nonce(service_owner), nonce(ss58_of("owner", "default")))

    section("accounts")
    seller = ensure_wallet("seller")
    seller_hk_ss58 = ss58_of("seller", "default")
    seller_hk = pub(seller_hk_ss58)
    buyer_evm = evm_key("buyer_evm", fund_tao=10)
    seller_evm = evm_key("seller_evm", fund_tao=10)
    deployer = evm_key("payer", fund_tao=10)
    treasury = evm_key("treasury").address
    seller_mirror = h160_to_ss58(seller_evm.address)
    buyer_coldkey = pub(ss58_of("buyer"))
    hk_name = f"mt{secrets.token_hex(3)}"
    buyer_hk = pub(ensure_hotkey("buyer", hk_name))
    say(f"  buyer: EVM {buyer_evm.address}, Gamma to {ss58_of('buyer')} at buyer/{hk_name}")
    say(f"  seller: coldkey {seller}, hotkey {seller_hk_ss58}, EVM {seller_evm.address} (mirror {seller_mirror})")
    say(f"  treasury {treasury}")

    section("seller setup: a validator with alpha on the service subnet (setup, not measured)")
    if stake(seller_hk, pub(seller_mirror)) < 5 * RAO:
        btcli("tx", "transfer", "--dest", seller, "--amount-tao", "1500", "-w", "alice", "-y")
        if not hotkey_owner(seller_hk)[0]:
            # Register the seller's hotkey from its EVM key. btcli insists on MEV-shielding
            # burned_register, and shielded calls are unreliable on the fast-block localnet;
            # EVM transactions are not shielded.
            rc = tx(seller_evm, NEURON, "burnedRegister(uint16,bytes32)", (NETUID, seller_hk),
                    name="seller_burned_register")
            chk(rc["status_ok"] and hotkey_owner(seller_hk)[0], "seller's hotkey registered on the subnet")
        btcli("stake", "add", "--netuid", str(NETUID), "--hotkey", seller_hk_ss58, "--amount-tao", "300",
              "-w", "seller", "-y", "--no-slippage-protection", "--no-mev-shield")
        held = stake(seller_hk, pub(seller))
        say(f"  seller staked: {held / RAO:,.4f} alpha on its own hotkey")
        # Move the alpha to the seller's EVM key (same subnet: no pool trade).
        btcli("tx", "transfer-stake", "--dest", seller_mirror, "--hotkey", seller_hk_ss58,
              "--netuid", str(NETUID), "--amount-alpha", f"{held / RAO * 0.99:.9f}", "-w", "seller", "-y", "--no-mev-shield")
    seller_alpha = stake(seller_hk, pub(seller_mirror))
    say(f"  seller's EVM key holds {seller_alpha / RAO:,.4f} alpha on {seller_hk_ss58}")
    chk(seller_alpha > 0, "seller's EVM key holds alpha stake")

    section("deploy MockUSDC and Match")
    rc = deploy(deployer, "MockUSDC", [], [])
    record("deploy_mock_usdc", rc)
    token = rc["contractAddress"]
    pool_hotkey = secrets.token_bytes(32)
    rc = deploy(deployer, "Match", ["address", "address", "uint16", "bytes32"],
                [token, treasury, FEE_BPS, pool_hotkey])
    record("deploy_match", rc)
    match = rc["contractAddress"]
    chk(rc["status_ok"], "Match deployed")
    match_self = eth_call(match, "self()", (), ("bytes32",))
    chk(hotkey_owner(pool_hotkey) == (True, match_self), "pool hotkey owned on-chain by the Match contract")
    results.update(mock_usdc=token, match=match, treasury=treasury)

    section("buyer: get mock USDC, approve, place an order for 1,000 USDC of Gamma")
    tx(buyer_evm, token, "mint(address,uint256)", (buyer_evm.address, 10_000 * USDC), name="mint_usdc")
    tx(buyer_evm, token, "approve(address,uint256)", (match, 2**256 - 1), name="approve_usdc")
    min_gamma = 990 * RAO  # the buyer's price: 990 Gamma ($990 of alpha) for 1,000 USDC
    oid = eth_call(match, "nextOrderId()", (), ("uint256",))
    rc = tx(buyer_evm, match, "placeOrder(uint16,bytes32,bytes32,uint128,uint64)",
            (NETUID, buyer_coldkey, buyer_hk, ORDER_USDC, min_gamma), name="place_order",
            usdc=ORDER_USDC / USDC, min_gamma=min_gamma / RAO)
    chk(rc["status_ok"] and order_open(match, oid), f"order {oid} open, 1,000 USDC escrowed in the contract")
    chk(usdc_of(token, match) == ORDER_USDC, "contract holds the buyer's USDC")

    section("seller: approve the contract for alpha on the subnet")
    rc = tx(seller_evm, STAKING, "approve(address,uint256,uint256)", (match, NETUID, seller_alpha),
            name="approve_alpha")
    chk(rc["status_ok"], "stake allowance set")
    allowed = eth_call(STAKING, "allowance(address,address,uint256)", (seller_evm.address, match, NETUID),
                       ("uint256",))
    say(f"  allowance {allowed / RAO:,.4f} alpha")

    # How much alpha the order needs, from the with-stake quote (burning alpha trades nothing).
    feed_price()
    q_alpha, q_value, q_gamma = eth_call(GAMMA, "simMintGammaWithStake(uint16,uint64)", (NETUID, 10 * RAO),
                                         ("uint64", "uint64", "uint64"))
    alpha_needed = -(-min_gamma * q_alpha // q_gamma) * 1005 // 1000  # +0.5% margin
    say(f"  quote: 10 alpha -> {gamma_str(q_gamma)} Gamma; order needs about {alpha_needed / RAO:.6f} alpha")

    section("F1: too little alpha (half) -> whole fill reverts")
    # The seller's hotkey is registered, so its stake can grow from emission between reads.
    # "Nothing taken" therefore means: the seller's alpha did not fall.
    before = (stake(seller_hk, pub(seller_mirror)), usdc_of(token, seller_evm.address))
    rc = tx(seller_evm, match, "fill(uint256,bytes32,uint64)", (oid, seller_hk, alpha_needed // 2),
            gas=3_000_000, name="fill_too_little_alpha")
    chk(not rc["status_ok"], "reverted (mint below the order's minGamma)")
    chk(order_open(match, oid), "order still open, USDC still escrowed")
    chk(stake(seller_hk, pub(seller_mirror)) >= before[0] and usdc_of(token, seller_evm.address) == before[1],
        "seller's alpha not taken, USDC unchanged")

    section("F2: a caller with no alpha allowance -> reverts")
    rc = tx(buyer_evm, match, "fill(uint256,bytes32,uint64)", (oid, seller_hk, alpha_needed),
            gas=3_000_000, name="fill_without_allowance")
    chk(not rc["status_ok"], "reverted: the contract cannot take alpha nobody approved")
    chk(stake(seller_hk, pub(seller_mirror)) >= before[0], "seller's alpha not taken")

    section("THE MATCH: seller fills the order in one transaction")
    feed_price()
    order_tao_rao = (ORDER_USDC // USDC) * RAO * RAO // TAO_USD_PRICE  # 1,000 USD of TAO = 2.5 TAO
    pool_tao_quote = sim_mint_gamma(NETUID, order_tao_rao)
    sell_tao_quote = eth_call(ALPHA, "simSwapAlphaForTao(uint16,uint64)", (NETUID, alpha_needed), ("uint256",))
    # Price-independent comparison: the same alpha through the pool both ways (sell alpha for
    # TAO, then mint Gamma with that TAO) versus burning it directly in the match.
    roundtrip_gamma = sim_mint_gamma(NETUID, sell_tao_quote)[2]
    # getAlphaPrice's doc comment says rao per alpha; the value is TAO per alpha scaled by 1e18.
    spot = eth_call(ALPHA, "getAlphaPrice(uint16)", (NETUID,), ("uint256",)) // RAO  # -> rao per alpha
    burn_value_per_alpha = q_value * RAO // q_alpha  # rao of TAO value per alpha burned
    s = {"seller_alpha": stake(seller_hk, pub(seller_mirror)), "seller_usdc": usdc_of(token, seller_evm.address),
         "treasury_usdc": usdc_of(token, treasury), "match_usdc": usdc_of(token, match),
         "buyer_deposit": gamma_deposit(NETUID, buyer_hk)}
    rc = tx(seller_evm, match, "fill(uint256,bytes32,uint64)", (oid, seller_hk, alpha_needed), name="fill")
    chk(rc["status_ok"], "one transaction, success")
    ev = logs_of(rc, MATCHED_EVENT, ["bytes32", "uint64", "uint64", "uint128", "uint128"])
    _, alpha_burned, gamma, to_seller, fee = ev[0]
    results["flows"]["fill"].update(alpha_burned=alpha_burned / RAO, gamma=gamma / RAO,
                                    usdc_to_seller=to_seller / USDC, fee_usdc=fee / USDC)
    say(f"  burned {alpha_burned / RAO:.6f} alpha -> {gamma_str(gamma)} Gamma; seller paid "
        f"{to_seller / USDC:,.2f} USDC, fee {fee / USDC:,.2f} USDC")

    d = gamma_deposit(NETUID, buyer_hk)
    chk(d["exists"] and d["coldkey"] == buyer_coldkey and d["balance"] == gamma,
        "buyer has the Gamma, in a deposit owned by the buyer's coldkey")
    chk(gamma >= min_gamma, "at least the buyer's minimum (990 Gamma)")
    chk(usdc_of(token, seller_evm.address) - s["seller_usdc"] == to_seller == ORDER_USDC * (10_000 - FEE_BPS) // 10_000,
        "seller has the USDC minus the 0.5% fee (995 USDC)")
    chk(usdc_of(token, treasury) - s["treasury_usdc"] == fee == ORDER_USDC * FEE_BPS // 10_000,
        "treasury has the fee (5 USDC)")
    chk(usdc_of(token, match) == s["match_usdc"] - ORDER_USDC, "nothing left in escrow for this order")
    b = rc["block"]
    lost = stake(seller_hk, pub(seller_mirror), b - 1) - stake(seller_hk, pub(seller_mirror), b)
    say(f"  seller's stake, block {b - 1} -> {b}: -{lost / RAO:.9f} alpha (burned {alpha_burned / RAO:.9f})")
    results["stake_transfer_rounding_rao"] = lost - alpha_burned
    chk(0 <= lost - alpha_burned <= 1,
        "seller's stake fell by the alpha burned, up to 1 rao of stake-share rounding (blocks around the fill)")
    chk(stake(seller_hk, match_self) == 0, "contract holds no alpha afterwards (all burned)")
    chk(eth_call(match, "poolBalance(uint16)", (NETUID,), ("uint64",)) == 0, "contract holds no Gamma afterwards")
    chk(not order_open(match, oid), "order closed")

    section("pool: no trade in the subnet's pool")
    b = rc["block"]
    while block_number() < b + 1:
        time.sleep(0.25)
    p = {k: pool_at(k) for k in (b - 2, b - 1, b, b + 1)}
    delta = {k: {f: p[k][f] - p[k - 1][f] for f in p[k]} for k in (b - 1, b, b + 1)}
    for k in (b - 1, b, b + 1):
        say(f"  block {k}{' (fill)' if k == b else '       '}: TAO in pool {delta[k]['tao_in']:+,} rao, "
            f"alpha in pool {delta[k]['alpha_in']:+,}, volume {delta[k]['volume']:+,}")
    chk(delta[b]["volume"] == delta[b - 1]["volume"],
        "fill block's pool volume grew only by the block emission, as in the block before")
    chk(delta[b]["tao_in"] == delta[b - 1]["tao_in"],
        "fill block's TAO-in-pool change equals a normal block's (emission only)")
    results["pool_deltas"] = {str(k): v for k, v in delta.items()}

    section("the service subnet owner signed nothing")
    now = (nonce(service_owner), nonce(ss58_of("owner", "default")))
    chk(now == owner_nonces, f"owner coldkey and hotkey nonces unchanged {owner_nonces} -> {now}")

    section("price improvement")
    pool_gamma = pool_tao_quote[2]
    sell_usd = sell_tao_quote * TAO_USD_PRICE // RAO // 1000  # rao TAO -> USDC base units
    buyer_gain = gamma / pool_gamma - 1
    seller_gain = to_seller / sell_usd - 1
    say(f"  buyer: 1,000 USDC got {gamma_str(gamma)} Gamma; 2.5 TAO through the pool would give "
        f"{gamma_str(pool_gamma)} ({buyer_gain * 100:+.2f}%)")
    say(f"  seller: {alpha_burned / RAO:.6f} alpha got {to_seller / USDC:,.2f} USDC; selling it to the pool "
        f"would give {sell_tao_quote / RAO:.6f} TAO = {sell_usd / USDC:,.2f} USD ({seller_gain * 100:+.2f}%)")
    roundtrip_gain = gamma / roundtrip_gamma - 1
    say(f"  same alpha through the pool both ways (sell, then mint): {gamma_str(roundtrip_gamma)} Gamma; "
        f"burned directly: {gamma_str(gamma)} ({roundtrip_gain * 100:+.3f}%)")
    say(f"  alpha spot price {spot / RAO:.6f} TAO; a burn values alpha at {burn_value_per_alpha / RAO:.6f} TAO "
        f"(min of gamma price and spot: {burn_value_per_alpha / spot * 100:.1f}% of spot)")
    results["price_improvement"] = {
        "buyer_gamma_match": gamma / RAO, "buyer_gamma_pool": pool_gamma / RAO, "buyer_pct": buyer_gain * 100,
        "seller_usd_match": to_seller / USDC, "seller_usd_pool": sell_usd / USDC, "seller_pct": seller_gain * 100,
        "roundtrip_gamma": roundtrip_gamma / RAO, "roundtrip_pct": roundtrip_gain * 100,
        "spot_tao_per_alpha": spot / RAO, "burn_value_tao_per_alpha": burn_value_per_alpha / RAO}

    section("F3: double fill -> reverts")
    rc = tx(seller_evm, match, "fill(uint256,bytes32,uint64)", (oid, seller_hk, alpha_needed),
            gas=3_000_000, name="fill_twice")
    chk(not rc["status_ok"], "a filled order cannot be filled again")

    section("F4: Gamma transfer fails (buyer hotkey owned by another coldkey) -> everything reverts")
    bad_hk = pub(ss58_of("owner", "default"))
    oid2 = eth_call(match, "nextOrderId()", (), ("uint256",))
    tx(buyer_evm, match, "placeOrder(uint16,bytes32,bytes32,uint128,uint64)",
       (NETUID, buyer_coldkey, bad_hk, 100 * USDC, 99 * RAO), name="place_order_bad_hotkey")
    feed_price()
    before = (stake(seller_hk, pub(seller_mirror)), usdc_of(token, seller_evm.address), usdc_of(token, treasury))
    rc = tx(seller_evm, match, "fill(uint256,bytes32,uint64)", (oid2, seller_hk, alpha_needed // 9),
            gas=3_000_000, name="fill_bad_destination")
    chk(not rc["status_ok"], "fill reverted")
    chk(stake(seller_hk, pub(seller_mirror)) >= before[0], "seller kept the alpha (the pull and the burn were undone)")
    chk((usdc_of(token, seller_evm.address), usdc_of(token, treasury)) == before[1:], "no USDC moved")
    chk(order_open(match, oid2), "order still open")

    section("F5: buyer cancels the unfilled order -> USDC back")
    bal = usdc_of(token, buyer_evm.address)
    rc = tx(seller_evm, match, "cancelOrder(uint256)", (oid2,), gas=200_000, name="cancel_by_other")
    chk(not rc["status_ok"], "only the buyer can cancel")
    rc = tx(buyer_evm, match, "cancelOrder(uint256)", (oid2,), name="cancel_order")
    chk(rc["status_ok"] and usdc_of(token, buyer_evm.address) - bal == 100 * USDC, "buyer got the 100 USDC back")

    section("STEP 2 PASS")


if __name__ == "__main__":
    out = ROOT / "runs" / f"step2-{time.strftime('%Y%m%d-%H%M%S')}.json"
    out.parent.mkdir(exist_ok=True)
    try:
        main()
        results["pass"] = True
    except CheckFailed as e:
        results["pass"] = False
        say(f"\nSTEP 2 FAIL: {e}")
    finally:
        out.write_text(json.dumps(results, indent=2, default=lambda b: "0x" + b.hex()))
        say(f"results: {out}")
    sys.exit(0 if results["pass"] else 1)
