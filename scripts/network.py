"""Write a network file: what the client installed from PyPI needs to trade on one network.

The package ships one as nowdus/network.json (packaging/build.py puts it there). It holds the
client's part of a config and the deployment's contract addresses: nothing secret, and nothing the
client doesn't read. Public RPCs and the gateway's public URL replace the local ones.

  network.py [--config FILE] [--deploy FILE] --gateway-url URL [--bittensor-rpc URL]
             [--rpc CHAIN=URL ...] [--name NAME] --out FILE

--config defaults to $NOWDUS_CONFIG or config/nowdus.json, --deploy to the config's
state_dir/hashlock-deploy.json.
"""

from __future__ import annotations

import argparse
import json
import os
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# The config keys the client reads (services/common, chain, hashlock, prices, subnets).
CLIENT_KEYS = ("bittensor_rpc", "chains", "timing", "bonds", "limits", "escrow", "prices_usd", "price_max_age_s",
               "bittensor", "subnets", "logs", "fee_policy")
# A key with one of these words in its name has no place in a file that ships to everyone.
SECRET_HINT = re.compile(r"private|secret|mnemonic|seed|password", re.I)


def build(config: dict, deploy: dict, gateway_url: str, bittensor_rpc: str | None, rpcs: dict, name: str) -> dict:
    unknown = set(rpcs) - set(config["chains"])
    if unknown:
        raise SystemExit(f"--rpc names chains the config doesn't have: {', '.join(sorted(unknown))}")
    net = {"name": name, "note": f"The {name} network for the nowdus client: contract addresses and public endpoints."}
    net |= {k: config[k] for k in CLIENT_KEYS if k in config}
    net["chains"] = {c: {**v, "rpc": rpcs.get(c, v["rpc"])} for c, v in config["chains"].items()}
    if bittensor_rpc:
        net["bittensor_rpc"] = bittensor_rpc
    net["gateway"] = {"url": gateway_url.rstrip("/")}  # of the gateway's settings, the client needs only where it is
    net["deployment"] = deploy
    for path in _keys(net):
        if SECRET_HINT.search(path):
            raise SystemExit(f"refusing to write {path}: it looks secret")
    return net


def _keys(x, at: str = "") -> list[str]:
    if isinstance(x, dict):
        return [p for k, v in x.items() for p in [f"{at}.{k}", *_keys(v, f"{at}.{k}")]]
    return []


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--config", default=os.environ.get("NOWDUS_CONFIG") or str(ROOT / "config" / "nowdus.json"))
    ap.add_argument("--deploy", help="the deployment file (default: STATE_DIR/hashlock-deploy.json)")
    ap.add_argument("--gateway-url", required=True, help="the gateway's URL, as clients reach it")
    ap.add_argument("--bittensor-rpc", help="the Bittensor chain's JSON-RPC URL (default: the config's)")
    ap.add_argument("--rpc", action="append", default=[], metavar="CHAIN=URL", help="an outside chain's JSON-RPC URL")
    ap.add_argument("--name", default="local")
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    config = json.loads(Path(a.config).read_text())
    deploy_file = Path(a.deploy) if a.deploy else ROOT / config.get("state_dir", "runs") / "hashlock-deploy.json"
    rpcs = dict(r.split("=", 1) for r in a.rpc)
    net = build(config, json.loads(deploy_file.read_text()), a.gateway_url, a.bittensor_rpc, rpcs, a.name)
    Path(a.out).write_text(json.dumps(net, indent=2) + "\n")
    print(json.dumps({"out": a.out, "name": a.name, "gateway": net["gateway"]["url"],
                      "chains": {c: v["rpc"] for c, v in net["chains"].items()}, "bittensor_rpc": net["bittensor_rpc"]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
