"""Shared pieces of the nowdus prototype services (gateway, validator, fillers)."""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "lib"))

from eth_abi import encode  # noqa: E402
from eth_utils import keccak  # noqa: E402

CONFIG_FILE = Path(os.environ.get("NOWDUS_CONFIG") or ROOT / "config" / "nowdus.json")
CONFIG = json.loads(CONFIG_FILE.read_text())
DEPLOY_FILE = ROOT / "runs" / "step3-deploy.json"
USDC = 10**6  # mock USDC base units per dollar
RAO = 10**9

FEE_POLICIES = ("hold", "buy_alpha", "buy_and_burn")  # what to do with the USDC fees; hold is the default
CONFIG.setdefault("fee_policy", "hold")
if CONFIG["fee_policy"] not in FEE_POLICIES:
    raise SystemExit(f"fee_policy must be one of {FEE_POLICIES}, not {CONFIG['fee_policy']!r}")


def deployment() -> dict:
    return json.loads(DEPLOY_FILE.read_text())


def log(name: str, msg: str) -> None:
    print(f"{time.strftime('%H:%M:%S')} [{name}] {msg}", flush=True)


# ---------- delivery terms ----------
# What a lock pays for, hashed into Escrow.locks[id].terms. Kinds:
#   gamma       a = coldkey, b = hotkey of the Gamma deposit, c = the EVM address that must deliver
#               (left-padded), amount = minimum Gamma (gamma units)
#   gamma_burn  same, and the Gamma must come from burned alpha (a matched trade: no pool trade)
#   alpha       a = coldkey that receives the stake, b = stake hotkey, c = the coldkey that must
#               send it, amount = minimum alpha (rao)
# after: the delivery must be in a Bittensor block after this one (the block at award time),
# so a delivery made for something else earlier cannot be claimed again.

KINDS = ("gamma", "gamma_burn", "alpha")


def terms_hash(t: dict) -> bytes:
    assert t["kind"] in KINDS
    return keccak(encode(["string", "uint16", "bytes32", "bytes32", "bytes32", "uint64", "uint64"],
                         [t["kind"], t["netuid"], b32(t["a"]), b32(t["b"]), b32(t["c"]), int(t["amount"]),
                          int(t["after"])]))


def addr32(addr: str) -> str:
    """An EVM address as a left-padded bytes32 hex string (for terms.c)."""
    return "0x" + "00" * 12 + addr.lower().removeprefix("0x")


def b32(x: str | bytes) -> bytes:
    if isinstance(x, bytes):
        return x
    return bytes.fromhex(x.removeprefix("0x"))


def hx(b: bytes) -> str:
    return "0x" + b.hex()


# ---------- tiny JSON HTTP ----------

class JsonServer:
    """Routes: {("GET"|"POST", regex): handler(match, body) -> (status, json)}."""

    def __init__(self, name: str, host: str, port: int, routes: dict):
        self.name = name
        routes_c = [(m, re.compile(f"^{p}$"), h) for (m, p), h in routes.items()]
        svc = self

        class Handler(BaseHTTPRequestHandler):
            def _do(self, method: str) -> None:
                path = self.path.split("?")[0]
                body = {}
                if method == "POST":
                    n = int(self.headers.get("Content-Length") or 0)
                    body = json.loads(self.rfile.read(n) or b"{}")
                for m, rx, h in routes_c:
                    mt = rx.match(path)
                    if m == method and mt:
                        try:
                            status, out = h(mt, body)
                        except Exception as e:  # report, don't crash the service
                            log(svc.name, f"error on {method} {path}: {e}\n{traceback.format_exc()}")
                            status, out = 500, {"error": str(e)}
                        break
                else:
                    status, out = 404, {"error": "not found"}
                data = json.dumps(out).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):  # noqa: N802
                self._do("GET")

            def do_POST(self):  # noqa: N802
                self._do("POST")

            def log_message(self, *a):  # quiet
                pass

        self.httpd = ThreadingHTTPServer((host, port), Handler)

    def serve(self) -> None:
        log(self.name, f"listening on {self.httpd.server_address}")
        self.httpd.serve_forever()

    def serve_in_thread(self) -> threading.Thread:
        t = threading.Thread(target=self.serve, daemon=True)
        t.start()
        return t


def http(method: str, url: str, body: dict | None = None, timeout: float = 60) -> tuple[int, dict]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data, {"Content-Type": "application/json"}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def gateway_url(path: str) -> str:
    g = CONFIG["gateway"]
    return f"http://{g['host']}:{g['port']}{path}"


def validator_url(path: str) -> str:
    v = CONFIG["validator"]
    return f"http://{v['host']}:{v['port']}{path}"
