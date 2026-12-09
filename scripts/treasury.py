"""Applies the fee policy (config/nowdus.json "fee_policy") to the fees, in every coin.

hold          keep the coins (default).
buy_alpha     swap the coins for TAO and buy the nowdus subnet's alpha.
buy_and_burn  the same, then burn the alpha.

The nowdus subnet is not registered in this prototype (brief, section 7), so buy_alpha and
buy_and_burn only report what they would do and exit with code 3.
Prints one JSON line.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services"))

import hashlock as H  # noqa: E402
from common import CONFIG  # noqa: E402
from nowdus import BASE  # noqa: E402


def main() -> int:
    dep = H.deployment()
    policy = CONFIG["fee_policy"]
    # Per coin: what the treasury holds, and the fees the escrow keeps for it (anyone can send them on).
    coins = {t: {"treasury": H.balance(dep, t, dep["treasury"]) / 10 ** H.TOKENS[t]["decimals"],
                 "held_in_escrow": BASE.call(dep["escrow"], "fees(address)", (a,), ("uint256",))
                 / 10 ** H.TOKENS[t]["decimals"]} for t, a in dep["tokens"].items()}
    out = {"policy": policy, "treasury": dep["treasury"], "coins": coins}
    if policy == "hold":
        out["action"] = "hold: fees stay in the coins they were paid in"
        print(json.dumps(out))
        return 0
    steps = ["bridge or swap the coins to TAO", "buy nowdus alpha from its pool"]
    if policy == "buy_and_burn":
        steps.append("burn the alpha")
    out["action"] = "not available: the nowdus subnet is not registered in this prototype"
    out["would_do"] = steps
    print(json.dumps(out))
    return 3


if __name__ == "__main__":
    sys.exit(main())
