"""What a trade would get at the subnet's pool now, and what an address holds: for the web page and
agents. A pool estimate is the price a filler must beat to earn score; the filler's quote is what
the trade gets.
"""

from __future__ import annotations

import hashlock as H
import prices
from common import hx

from bittensor.evm.addresses import h160_to_ss58
from nowdus import ALPHA, BT, RAO, STAKING, WS, eth_call, mapped_account, pub, sim_mint_gamma, sim_sell_alpha

WANTS = ("gamma", "alpha", "tao")


def buy(netuid: int, chain: str, token: str, amount: int, want: str = "gamma") -> dict:
    """`amount` base units of `token` on `chain`, for Gamma, alpha or TAO on `netuid`."""
    if want not in WANTS:
        raise ValueError(f"want is one of {WANTS}")
    usd6 = H.usd6(token, amount, chain)
    rao = H.usd_to_rao(usd6)
    if want == "tao":
        got = rao
    elif want == "alpha":
        got = eth_call(ALPHA, "simSwapTaoForAlpha(uint16,uint64)", (netuid, rao), ("uint256",))
    else:
        sim = sim_mint_gamma(netuid, rao)
        if sim is None:
            raise ValueError(f"subnet {netuid} has Gamma off: want alpha or tao")
        got = sim[2]
    return {"kind": "buy", "netuid": netuid, "chain": chain, "token": token,
            "amount": amount / 10 ** H.decimals(chain, token), "usd": usd6 / 10**6, "want": want, "tao": rao / RAO,
            "pool_out": got / RAO}


def sell(netuid: int, asset: str, amount: int, chain: str, token: str) -> dict:
    """`amount` rao of alpha on `netuid` (or of TAO), for `token` on `chain`."""
    if asset not in ("alpha", "tao"):
        raise ValueError("asset is alpha or tao")
    rao = amount if asset == "tao" else sim_sell_alpha(netuid, amount)
    usd6 = rao * prices.tao_usd() // (RAO * 1000)
    coin = H.from_usd6(token, usd6, chain)
    return {"kind": "sell", "netuid": netuid, "asset": asset, "amount": amount / RAO, "chain": chain, "token": token,
            "tao": rao / RAO, "usd": usd6 / 10**6, "pool_out": coin / 10 ** H.decimals(chain, token)}


def holdings(address: str) -> dict:
    """An EVM address's coins on each chain, its TAO on Bittensor, and its alpha: the stake of the
    account it maps to on Bittensor, by hotkey and subnet."""
    import bittensor as bt
    dep = H.deployment()
    coins = {chain: {sym: H.balance(dep, sym, address, chain) / 10 ** H.decimals(chain, sym) for sym in c["tokens"]}
             for chain, c in dep["chains"].items()}
    ck, ss58 = mapped_account(address), h160_to_ss58(address)
    s = bt.Subtensor(WS)
    hotkeys = s.query(("SubtensorModule", "StakingHotkeys"), [ss58]) or []
    nets = range(int(s.query(("SubtensorModule", "TotalNetworks"), []) or 0))
    keys = [(str(hk), n) for hk in hotkeys for n in nets]
    got = BT.call_many([(STAKING, "getStake(bytes32,bytes32,uint256)", (pub(hk), ck, n), ("uint256",)) for hk, n in keys])
    alpha = [{"netuid": n, "hotkey": hk, "hotkey_hex": hx(pub(hk)), "alpha": v / RAO}
             for (hk, n), v in zip(keys, got) if v]
    return {"address": address, "coldkey": ss58, "coldkey_hex": hx(ck), "tao": BT.balance_wei(address) / 10**18,
            "coins": coins, "alpha": sorted(alpha, key=lambda x: (x["netuid"], -x["alpha"]))}
