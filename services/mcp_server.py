"""nowdus MCP server: the agent CLI's commands (services/agent.py) as tools, over stdio, for agent
frameworks that speak the Model Context Protocol.

The key never passes through the model: the server reads it from the file NOWDUS_KEY_FILE names,
and journals each trade's secret in NOWDUS_STATE (default ~/.nowdus/trades), as the CLI does.
Each tool answers the command's JSON. Tools run one at a time; a buy or a sale takes about a
minute.

Configure it in an MCP client as a stdio server, for example:
  {"command": "/path/to/nowdus/.venv/bin/python", "args": ["/path/to/nowdus/services/mcp_server.py"],
   "env": {"NOWDUS_KEY_FILE": "/path/to/key", "NOWDUS_CONFIG": "/path/to/config.json"}}
or, installed from PyPI (pip install nowdus), {"command": "nowdus-mcp", "env": {"NOWDUS_KEY_FILE": "/path/to/key"}}.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import traceback

PROTOCOL = "2025-06-18"
KNOWN = {"2024-11-05", "2025-03-26", "2025-06-18"}
NETUID = {"type": "integer", "description": "the subnet"}
AMOUNT = {"type": "string", "description": "in whole units, as text: \"12.5\""}
KEY = {"type": "string", "description": "an ss58 address or a 0x public key"}
CHAIN = {"type": "string", "description": "the coin's chain: ethereum, base, arbitrum, bsc", "default": "base"}
TOKEN = {"type": "string", "description": "the coin: USDC, USDT, DAI, ETH, BNB", "default": "USDC"}


def obj(props: dict, required: tuple = ()) -> dict:
    return {"type": "object", "properties": props, "required": list(required), "additionalProperties": False}


# name -> (description, input schema, the CLI command, positional argument names)
TOOLS = {
    "whoami": ("This key's address, the Bittensor coldkey it maps to, its coins on each chain, its TAO, and its "
               "alpha by subnet and hotkey.", obj({}), "whoami", ()),
    "orders": ("Live orders at the gateway.", obj({}), "orders", ()),
    "order": ("One order, as the gateway has it.", obj({"id": {"type": "string"}}, ("id",)), "order", ("id",)),
    "estimate": ("What a subnet's pool gives now for a dollar amount: compare fillers' quotes with it.",
                 obj({"netuid": NETUID, "usd": AMOUNT, "want": {"enum": ["gamma", "alpha", "tao"]}}, ("netuid", "usd")),
                 "estimate", ()),
    "buy": ("Buy Gamma, alpha or TAO on a subnet with a coin: USDC needs one signature and no gas; other coins "
            "need gas for the approve and lock. Waits until it is delivered (a few minutes) and answers the trade's "
            "record; status 'delivered' or 'settled' is done. The secret is journaled first, so 'resume' can finish it.",
            obj({"netuid": NETUID, "amount": {**AMOUNT, "description": "of the coin, in whole units"},
                 "coldkey": {**KEY, "description": "who receives: an ss58 address or a 0x public key"},
                 "hotkey": {**KEY, "description": "the Gamma deposit's hotkey, or the hotkey to stake alpha on (for alpha, leave out to stake with the subnet's best-paying validator)"},
                 "want": {"enum": ["gamma", "alpha", "tao"]}, "token": TOKEN, "chain": CHAIN,
                 "min_out": {**AMOUNT, "description": "the least Gamma, alpha or TAO to accept; never less than what the pool gives now after the fee, less 2%"}},
                ("netuid", "amount", "coldkey")), "buy", ()),
    "sell": ("Sell alpha (this key's stake on a hotkey) or TAO for a coin, paid to this key's address. Waits "
             "until the coin is paid (a few minutes); status 'claimed' is done.",
             obj({"netuid": NETUID, "alpha": AMOUNT, "stake_hotkey": {**KEY, "description": "the hotkey the alpha is staked on"},
                  "tao": AMOUNT, "token": TOKEN, "chain": CHAIN,
                  "min_amount": {**AMOUNT, "description": "the least of the coin to accept; never less than what the pool gives now after the fee, less 2%"},
                  "rest": {"type": "boolean", "description": "rest for matching if no quote meets min_amount"}},
                 ("netuid",)), "sell", ()),
    "resume": ("Finish a journaled trade after a crash or a stop: check the filler's lock, hand over the secret, "
               "and see it paid. "
               "Safe to run more than once.", obj({"id": {"type": "string", "description": "the order id"}}, ("id",)),
               "resume", ("id",)),
    "cancel": ("Withdraw an open or resting order of this key's.", obj({"id": {"type": "string"}}, ("id",)), "cancel", ("id",)),
    "trades": ("The journaled trades and their last status.", obj({}), "trades", ()),
}


def argv_of(name: str, args: dict) -> list[str]:
    _, schema, cmd, positional = TOOLS[name]
    unknown = set(args) - set(schema["properties"])
    if unknown:
        raise ValueError(f"unknown arguments: {', '.join(sorted(unknown))}")
    missing = [r for r in schema["required"] if r not in args]
    if missing:
        raise ValueError(f"missing arguments: {', '.join(missing)}")
    argv = [cmd, *(str(args[p]) for p in positional)]
    for k, v in args.items():
        if k in positional or v is None:
            continue
        flag = "--" + k.replace("_", "-")
        if isinstance(v, bool):
            argv += [flag] if v else []
        else:
            argv += [flag, str(v)]
    return argv


def call(name: str, args: dict) -> tuple[dict, bool]:
    """Runs a tool; (its JSON, whether it is an error)."""
    import agent
    if name not in TOOLS:
        return {"error": f"no tool {name}"}, True
    try:
        argv = argv_of(name, args or {})
        with contextlib.redirect_stdout(sys.stderr):  # the services log to stdout; MCP owns it here
            r = agent.run(argv)
    except (agent.Refused, ValueError) as e:
        return {"error": str(e)}, True
    except SystemExit as e:  # argparse: a bad value
        return {"error": f"bad arguments ({e})"}, True
    except Exception as e:
        traceback.print_exc(file=sys.stderr)
        return {"error": f"{type(e).__name__}: {e}"}, True
    return r, bool(isinstance(r, dict) and r.get("error") and not r.get("status"))


def handle(msg: dict) -> dict | None:
    method, mid, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
    if mid is None:  # a notification: nothing to answer
        return None
    if method == "initialize":
        v = params.get("protocolVersion")
        res = {"protocolVersion": v if v in KNOWN else PROTOCOL, "capabilities": {"tools": {"listChanged": False}},
               "serverInfo": {"name": "nowdus", "version": "0.1.0"},
               "instructions": "Trade coins for TAO, alpha or Gamma on Bittensor subnets, and back, with this "
                               "server's key. Call whoami first, estimate before a trade, then buy or sell. A trade "
                               "that stops can be finished with resume."}
    elif method == "ping":
        res = {}
    elif method == "tools/list":
        res = {"tools": [{"name": n, "description": d, "inputSchema": s} for n, (d, s, _, _) in TOOLS.items()]}
    elif method == "tools/call":
        out, err = call(params.get("name"), params.get("arguments") or {})
        text = json.dumps(out, default=lambda b: "0x" + b.hex() if isinstance(b, bytes) else str(b))
        res = {"content": [{"type": "text", "text": text}], "isError": err}
        if isinstance(out, dict):
            res["structuredContent"] = json.loads(text)
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"no method {method}"}}
    return {"jsonrpc": "2.0", "id": mid, "result": res}


def main() -> int:
    # stdout carries the protocol only: anything else written to file descriptor 1 (logs, child
    # processes) goes to stderr.
    proto = os.fdopen(os.dup(1), "w", buffering=1)
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    if not __package__:  # run as a script from the repository; installed, it is a package module
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            proto.write(json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}) + "\n")
            continue
        try:
            out = handle(msg)
        except Exception as e:
            out = {"jsonrpc": "2.0", "id": msg.get("id"), "error": {"code": -32603, "message": f"{type(e).__name__}: {e}"}}
        if out is not None:
            proto.write(json.dumps(out) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
