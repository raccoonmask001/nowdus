"""Applies the fee policy (config/nowdus.json "fee_policy") to the USDC fees in the treasury.

hold          keep the USDC in the treasury (default).
buy_alpha     swap the USDC for TAO and buy the nowdus subnet's alpha.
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
from common import CONFIG, USDC  # noqa: E402
from nowdus import BASE  # noqa: E402


def main() -> int:
    dep = H.deployment()
    policy = CONFIG["fee_policy"]
    balance = BASE.call(dep["usdc"], "balanceOf(address)", (dep["treasury"],), ("uint256",))
    out = {"policy": policy, "treasury": dep["treasury"], "usdc": balance / USDC}
    if policy == "hold":
        out["action"] = "hold: fees stay in the treasury as USDC"
        print(json.dumps(out))
        return 0
    steps = ["bridge or swap the USDC to TAO", "buy nowdus alpha from its pool"]
    if policy == "buy_and_burn":
        steps.append("burn the alpha")
    out["action"] = "not available: the nowdus subnet is not registered in this prototype"
    out["would_do"] = steps
    print(json.dumps(out))
    return 3


if __name__ == "__main__":
    sys.exit(main())
