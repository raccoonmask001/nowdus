"""Shared pieces of the nowdus prototype services (gateway, filler bots, customer client)."""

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

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
# Installed from PyPI, the client ships with the network it trades on (network.json beside this
# file: the client's part of the config and the deployment's addresses) and keeps its state in
# ~/.nowdus. In the repository, the config is in config/ and the state in runs/.
NETWORK_FILE = HERE / "network.json"
PACKAGED = NETWORK_FILE.is_file()
if not PACKAGED:
    sys.path.insert(0, str(ROOT / "scripts" / "lib"))

CONFIG_FILE = Path(os.environ.get("NOWDUS_CONFIG") or (NETWORK_FILE if PACKAGED else ROOT / "config" / "nowdus.json"))
CONFIG = json.loads(CONFIG_FILE.read_text())
# deployment, gateway, keeper and validator state
STATE_DIR = (Path(os.environ.get("NOWDUS_HOME") or "~/.nowdus").expanduser() if PACKAGED
             else ROOT / CONFIG.get("state_dir", "runs"))
STATE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
USDC = 10**6  # mock USDC base units per dollar
RAO = 10**9

FEE_POLICIES = ("hold", "buy_alpha", "buy_and_burn")  # what the treasury does with the fees (treasury.py)
CONFIG.setdefault("fee_policy", "hold")
CONFIG.setdefault("max_spread_bps", 200)  # no quote more than this under the pool after the fee
if CONFIG["fee_policy"] not in FEE_POLICIES:
    raise SystemExit(f"fee_policy must be one of {FEE_POLICIES}, not {CONFIG['fee_policy']!r}")


def log(name: str, msg: str) -> None:
    print(f"{time.strftime('%H:%M:%S')} [{name}] {msg}", flush=True)


def b32(x: str | bytes) -> bytes:
    if isinstance(x, bytes):
        return x
    return bytes.fromhex(x.removeprefix("0x"))


def hx(b: bytes) -> str:
    return "0x" + b.hex()


# ---------- tiny JSON HTTP ----------

MAX_BODY = 64 * 1024


class JsonServer:
    """Routes: {("GET"|"POST", regex): handler(match, body) -> (status, json)}. A body must be a JSON
    object of at most MAX_BODY bytes. A handler's KeyError, ValueError or TypeError is the caller's
    fault (400); anything else is logged and answered 500 without details."""

    def __init__(self, name: str, host: str, port: int, routes: dict):
        self.name = name
        routes_c = [(m, re.compile(f"^{p}$"), h) for (m, p), h in routes.items()]
        svc = self

        class Handler(BaseHTTPRequestHandler):
            def _do(self, method: str) -> None:
                path = self.path.split("?")[0]
                status, out, body = 0, {}, {}
                if method == "POST":
                    try:
                        n = int(self.headers.get("Content-Length") or 0)
                    except ValueError:
                        n = -1
                    if not 0 <= n <= MAX_BODY:
                        status, out = 413, {"error": f"the body must be at most {MAX_BODY} bytes"}
                    else:
                        try:
                            body = json.loads(self.rfile.read(n) or b"{}")
                        except ValueError:
                            body = None
                        if not isinstance(body, dict):
                            status, out = 400, {"error": "the body must be a JSON object"}
                for m, rx, h in ([] if status else routes_c):
                    mt = rx.match(path)
                    if m == method and mt:
                        try:
                            status, out = h(mt, body)
                        except (KeyError, ValueError, TypeError) as e:
                            status, out = 400, {"error": f"bad request: {type(e).__name__}: {e}"}
                        except Exception as e:  # report, don't crash the service
                            log(svc.name, f"error on {method} {path}: {e}\n{traceback.format_exc()}")
                            status, out = 500, {"error": "internal error"}
                        break
                else:
                    if not status:
                        status, out = 404, {"error": "not found"}
                data = json.dumps(out).encode()
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    pass  # the client left before the answer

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


# Public RPCs and CDNs refuse Python's default User-Agent (Base and Arbitrum Sepolia answer 403).
HEADERS = {"Content-Type": "application/json", "User-Agent": "nowdus"}


def http(method: str, url: str, body: dict | None = None, timeout: float = 60) -> tuple[int, dict]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data, HEADERS, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def gateway_url(path: str) -> str:
    g = CONFIG["gateway"]
    return (g.get("url") or f"http://{g['host']}:{g['port']}").rstrip("/") + path


# ---------- signed requests ----------
# Every request that changes something at the gateway is signed by the EVM key it speaks for (EIP-191),
# over the request's path and its body, so a signature is good for that one request only.

def _signed_text(path: str, body: dict) -> str:
    return path + "\n" + json.dumps(body, sort_keys=True, separators=(",", ":"))


def signed(acct, path: str, body: dict) -> dict:
    """The body with "sig": `acct`'s signature of the path and the body."""
    from eth_account.messages import encode_defunct
    return {**body, "sig": acct.sign_message(encode_defunct(text=_signed_text(path, body))).signature.hex()}


def signer(path: str, body: dict) -> str | None:
    """The address that signed a request body for `path` (lowercase), or None."""
    from eth_account import Account
    from eth_account.messages import encode_defunct
    if not isinstance(body.get("sig"), str):
        return None
    rest = {k: v for k, v in body.items() if k != "sig"}
    try:
        return Account.recover_message(encode_defunct(text=_signed_text(path, rest)), signature=body["sig"]).lower()
    except Exception:
        return None


def post_signed(acct, path: str, body: dict) -> tuple[int, dict]:
    return http("POST", gateway_url(path), signed(acct, path, body))

