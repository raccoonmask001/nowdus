"""A local JSON-RPC pacer in front of a rate-limited public node.

The Bittensor testnet's public node lets one address make about 100 HTTP requests a minute, and
counts a JSON-RPC batch as one request. Every service of a deployment points its `bittensor_rpc`
here; the pacer gathers the calls that arrive while it waits for its next slot and sends them
upstream as one batch, never more than `per_minute` batches a minute. It also answers repeated
reads of things that cannot change (a mined receipt, logs of settled blocks, state at a given
block) from memory, and the head and gas price for a second.

  rpc_pacer.py [--listen HOST:PORT] [--upstream URL] [--per-minute N]

The defaults come from the config's `rpc_pacer`. GET /stats answers its counters.
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from common import CONFIG, HEADERS, ROOT, STATE_DIR, log

NAME = "rpc-pacer"
FOREVER = 3600
HEAD_S = 6  # the head and gas price: a block takes 12 s, and every service asks for the head
NEVER = {"eth_sendRawTransaction", "eth_estimateGas", "eth_getTransactionCount", "author_submitExtrinsic"}


def _is_num(tag) -> bool:
    return isinstance(tag, int) or (isinstance(tag, str) and tag.startswith("0x") and len(tag) < 66)


def _is_hash(tag) -> bool:
    return isinstance(tag, str) and tag.startswith("0x") and len(tag) == 66


class Pacer:
    def __init__(self, upstream: str, per_minute: float, burst: int = 10, max_batch: int = 50):
        self.upstream, self.rate, self.burst, self.max_batch = upstream, per_minute / 60, burst, max_batch
        self.tokens, self.stamp = float(burst), time.monotonic()
        self.cv = threading.Condition()
        self.queue: list[dict] = []
        self.cache: dict[str, tuple[float, dict]] = {}
        self.head = 0
        self.stats = collections.Counter()
        self.methods = collections.Counter()  # calls received, by method
        threading.Thread(target=self._run, daemon=True).start()

    # ---- what may be answered from memory, and for how long ----
    def _ttl(self, method: str, params: list, resp: dict) -> float:
        if "result" not in resp or resp["result"] is None:
            return 0
        if method in ("eth_chainId", "net_version", "chain_getBlockHash") and (method != "chain_getBlockHash" or params):
            return FOREVER
        if method in ("eth_getTransactionReceipt", "eth_getTransactionByHash"):
            return FOREVER
        if method in ("eth_blockNumber", "eth_gasPrice", "chain_getFinalizedHead", "eth_maxPriorityFeePerGas") \
                or (method == "chain_getHeader" and not params):
            return HEAD_S
        if method == "eth_getBlockByNumber" and params and _is_num(params[0]):
            return FOREVER
        if method == "eth_getLogs" and params and _is_num(params[0].get("toBlock")) \
                and int(str(params[0]["toBlock"]), 0) <= self.head - 3:
            return FOREVER  # settled blocks: their logs do not change
        if method in ("eth_call", "eth_getBalance", "eth_getCode", "eth_getStorageAt") and len(params) > 1 \
                and (_is_num(params[-1]) or _is_hash(params[-1])):
            return FOREVER
        if (method in ("state_getStorage", "state_call", "state_queryStorageAt") and len(params) == 2
                and _is_hash(params[1])) or (method == "state_getKeysPaged" and len(params) == 4 and _is_hash(params[3])):
            return FOREVER  # state at a given block
        return 0

    # ---- the callers' side ----
    def call(self, calls: list[dict]) -> list[dict]:
        """Answers ({result} or {error}) for calls ({method, params}), in order."""
        out: list[dict | None] = [None] * len(calls)
        waiting = []
        now = time.time()
        for i, c in enumerate(calls):
            key = json.dumps([c.get("method"), c.get("params", [])], sort_keys=True)
            hit = self.cache.get(key)
            if hit and hit[0] > now and c.get("method") not in NEVER:
                out[i] = hit[1]
                self.stats["from memory"] += 1
                continue
            slot = {"method": c.get("method"), "params": c.get("params", []), "key": key,
                    "done": threading.Event(), "resp": None}
            waiting.append((i, slot))
        if waiting:
            with self.cv:
                self.queue += [s for _, s in waiting]
                self.cv.notify()
            for i, s in waiting:
                s["done"].wait(180)
                out[i] = s["resp"] or {"error": {"code": -32000, "message": "rpc pacer: no answer from the node"}}
        self.stats["calls"] += len(calls)
        for c in calls:
            self.methods[str(c.get("method"))] += 1
        return out  # type: ignore[return-value]

    # ---- the node's side ----
    def _slot(self) -> None:
        while True:
            now = time.monotonic()
            self.tokens = min(self.burst, self.tokens + (now - self.stamp) * self.rate)
            self.stamp = now
            if self.tokens >= 1:
                self.tokens -= 1
                return
            time.sleep((1 - self.tokens) / self.rate)

    def _post(self, body: list) -> list | dict:
        data = json.dumps(body).encode()
        for i in range(8):
            try:
                req = urllib.request.Request(self.upstream, data, HEADERS)
                with urllib.request.urlopen(req, timeout=60) as r:
                    got = json.load(r)
                if isinstance(got, dict):  # one answer for the whole batch: the node refused it
                    self.stats["batch refused"] += 1
                    log(NAME, f"the node refused a batch of {len(body)}: {json.dumps(got)[:300]}")
                    if any(w in json.dumps(got).lower() for w in ("rate", "too many", "limit")) and i < 7:
                        self.tokens = 0
                        time.sleep(min(5 * 2 ** i, 60))
                        continue
                return got
            except urllib.error.HTTPError as e:
                if e.code not in (429, 502, 503, 504):
                    raise
                self.stats[f"node said {e.code}"] += 1
                self.tokens = 0  # the node's count and ours disagree: slow down
                wait = e.headers.get("Retry-After", "")
                time.sleep(min(float(wait), 30) if wait.replace(".", "", 1).isdigit() else min(5 * 2 ** i, 60))
            except (urllib.error.URLError, TimeoutError, ConnectionError):
                self.stats["network errors"] += 1
                time.sleep(min(2 ** i, 30))
        raise RuntimeError("the node did not answer")

    def _run(self) -> None:
        while True:
            with self.cv:
                while not self.queue:
                    self.cv.wait()
            self._slot()
            with self.cv:
                batch, self.queue = self.queue[:self.max_batch], self.queue[self.max_batch:]
            same: dict[str, list[dict]] = {}
            for s in batch:
                same.setdefault(s["key"], []).append(s)  # the same call twice: asked once
            groups = list(same.values())
            body = [{"jsonrpc": "2.0", "id": n, "method": g[0]["method"], "params": g[0]["params"]}
                    for n, g in enumerate(groups)]
            try:
                got = self._post(body)
                by_id = {a.get("id"): a for a in got} if isinstance(got, list) else {}
            except Exception as e:  # noqa: BLE001 - every caller gets the error
                by_id, err = {}, str(e)
            else:
                err = (f"rpc pacer: the node refused the batch: {json.dumps(got.get('error', got))[:200]}"
                       if isinstance(got, dict) else "rpc pacer: the node's answer had no entry for this call")
            self.stats["batches sent"] += 1
            self.stats["calls sent"] += len(body)
            for n, g in enumerate(groups):
                a = by_id.get(n)
                resp = {k: a[k] for k in ("result", "error") if k in a} if a else {"error": {"code": -32000, "message": err}}
                m = g[0]["method"]
                if m == "eth_blockNumber" and "result" in resp:
                    self.head = max(self.head, int(resp["result"], 16))
                ttl = self._ttl(m, g[0]["params"], resp)
                if ttl:
                    self.cache[g[0]["key"]] = (time.time() + ttl, resp)
                for s in g:
                    s["resp"] = resp
                    s["done"].set()
            if len(self.cache) > 50_000:
                now = time.time()
                self.cache = {k: v for k, v in self.cache.items() if v[0] > now}


def serve(listen: str, pacer: Pacer) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def _send(self, code: int, obj) -> None:
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_GET(self):
            self._send(200, {**pacer.stats, "queued": len(pacer.queue), "cached": len(pacer.cache),
                             "per_minute": pacer.rate * 60, "upstream": pacer.upstream,
                             "methods": dict(pacer.methods.most_common())})

        def do_POST(self):
            try:
                req = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
            except ValueError:
                return self._send(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
            calls = req if isinstance(req, list) else [req]
            answers = pacer.call(calls)
            out = [{"jsonrpc": "2.0", "id": c.get("id"), **a} for c, a in zip(calls, answers)]
            self._send(200, out if isinstance(req, list) else out[0])

    host, port = listen.rsplit(":", 1)
    srv = ThreadingHTTPServer((host, int(port)), Handler)
    srv.daemon_threads = True
    return srv


def ensure_running() -> None:
    """Start the config's pacer in the background, unless it is listening already (it outlives the
    command that starts it, for the next ones: its pid is in the state dir)."""
    cfg = CONFIG.get("rpc_pacer")
    if not cfg:
        return
    host, port = cfg.get("listen", "127.0.0.1:38945").rsplit(":", 1)

    def listening() -> bool:
        with socket.socket() as sk:
            sk.settimeout(1)
            return sk.connect_ex((host, int(port))) == 0
    if listening():
        return
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    p = subprocess.Popen([sys.executable, __file__], cwd=ROOT, stdout=(STATE_DIR / "rpc-pacer.log").open("a"),
                         stderr=subprocess.STDOUT, start_new_session=True, env={**os.environ, "PYTHONUNBUFFERED": "1"})
    (STATE_DIR / "rpc-pacer.pid").write_text(str(p.pid))
    for _ in range(50):
        if listening():
            return
        time.sleep(0.2)
    raise SystemExit(f"the rpc pacer did not start: see {STATE_DIR / 'rpc-pacer.log'}")


def main() -> None:
    cfg = CONFIG.get("rpc_pacer", {})
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--listen", default=cfg.get("listen", "127.0.0.1:38945"))
    ap.add_argument("--upstream", default=cfg.get("upstream"))
    ap.add_argument("--per-minute", type=float, default=cfg.get("per_minute", 85))
    a = ap.parse_args()
    if not a.upstream:
        raise SystemExit("no upstream: set rpc_pacer.upstream in the config or pass --upstream")
    pacer = Pacer(a.upstream, a.per_minute, max_batch=cfg.get("max_batch", 50))  # the testnet node takes 50
    srv = serve(a.listen, pacer)
    log(NAME, f"listening on {a.listen}, {a.per_minute:g} batches a minute to {a.upstream}")

    def report():
        last = collections.Counter()
        while True:
            time.sleep(60)
            d = {k: v - last.get(k, 0) for k, v in pacer.stats.items() if v - last.get(k, 0)}
            last = collections.Counter(pacer.stats)
            if d:
                log(NAME, "last minute: " + ", ".join(f"{k} {v}" for k, v in sorted(d.items())))
    threading.Thread(target=report, daemon=True).start()
    srv.serve_forever()


if __name__ == "__main__":
    main()
