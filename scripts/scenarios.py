"""Customers' trades on a deployed network, through every way in, and what happens when a party
fails: config/testnet.json on the public testnets, or config/rehearsal.json on the local chains.
Run `testnet.py up` first; this script only trades, as agents would, with the agent-N keys.

  S1  each agent: whoami; estimates for our subnet
  S2  three buys at once: Gamma for USDC on Base, alpha for USDT on Arbitrum, TAO for USDT on BSC
  S3  Gamma for the chain's own coin: ETH on Base
  S4  two sales at once: the alpha from S2 for USDC on Base; TAO for USDT on Arbitrum
  S5  crash and resume: a buy and a sale stop once the filler has locked; `resume` finishes them
  S6  the MCP server: its tools, whoami, an estimate and a Gamma buy
  S7  the website: its pages and llms.txt; a buy (one signature) and a TAO sale in the page's own code
  S8  a buyer (the walker) walks away once the filler has locked, keeping its secret: every lock
      comes back, and the walker gets a strike
  S9  a filler that never locks (filler-x): a signed buy's coin never moves; a buy locked by
      transaction comes back after its deadline; filler-x gets strikes
  S10 the validator: its rules count every trade the scenarios settled, and the weights it set on
      chain for the last epoch are the ones those rules give (miners by score, or the owner's burn)
  S11 a filler that takes the buyer's coin and never completes its own lock (filler-x): the keeper
      completes it with the published secrets, and the buyer gets what it bought

S8 to S10 wait out real deadlines and an epoch (on the testnets about half an hour, and up to an
epoch of 361 blocks): they run together at the end. Each scenario passes or fails on its own; the
results go to the config's state_dir, in scenarios-STAMP/. A walk-away is a strike, and the gateway
shuts out a key with three in an hour: S8, S9 and S11 are skipped while their key is shut out.

Customers never post a bond or need a coin besides the one they pay with: a USDC buy is one
signature (the filler sends it), and a buyer of TAO, alpha or Gamma needs no TAO.

Usage: scenarios.py [--config FILE] [--only S1,S2] [--skip S9,S10]
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_args = sys.argv[1:]
if "--config" in _args:
    i = _args.index("--config")
    os.environ["NOWDUS_CONFIG"] = str(Path(_args[i + 1]).resolve())
    del _args[i:i + 2]
os.environ.setdefault("NOWDUS_CONFIG", str(ROOT / "config" / "testnet.json"))
sys.path.insert(0, str(ROOT / "scripts" / "lib"))
sys.path.insert(0, str(ROOT / "services"))

import rpc_pacer  # noqa: E402

rpc_pacer.ensure_running()  # a public node: every call goes through the pacer
import hashlock as H  # noqa: E402
import identity  # noqa: E402
from common import CONFIG, STATE_DIR, gateway_url, http, hx  # noqa: E402
from eth_account import Account  # noqa: E402
from eth_account.messages import encode_defunct, encode_typed_data  # noqa: E402
from chain import _compact  # noqa: E402
from nowdus import (BT, EVM_KEYS, NEURON, OUTSIDE, RAO, ensure_hotkey, evm_key, gamma_deposit, mapped_account,  # noqa: E402
                    pub, say, section, stake_of, storage)

P = CONFIG.get("keys_prefix", "tn")
NETUID = identity.NETUID
SUBNET = json.loads((ROOT / CONFIG["identity"]["subnet_file"]).read_text())
PY = str(ROOT / ".venv" / "bin" / "python")
WEB = f"http://{CONFIG['web']['host']}:{CONFIG['web']['port']}"
STAMP = time.strftime("%Y%m%d-%H%M%S")
RUN = STATE_DIR / f"scenarios-{STAMP}"
DONE = {"settled", "refunded", "no_counter_lock", "bad_counter_lock", "bad_lock", "expired", "unfilled", "cancelled"}
SLOW = not CONFIG.get("rehearsal")  # public chains: finality takes minutes
SETTLE_S = 1800 if SLOW else 300
DEP = H.deployment()
LOCK = threading.Lock()
START = {"block": 0}  # the Bittensor block the run began at
SEEN: list[tuple[int, dict]] = []  # every set of weights our validator showed on chain during the run


class Failed(Exception):
    pass


class Skipped(Exception):
    pass


class Scenario:
    def __init__(self, sid: str, title: str):
        self.sid, self.title, self.checks, self.status, self.error = sid, title, [], "running", None
        self.t0 = time.time()

    def chk(self, ok: bool, what: str) -> None:
        self.checks.append({"ok": bool(ok), "what": what})
        out(f"  [{self.sid}] {'ok  ' if ok else 'FAIL'} {what}")
        if not ok:
            raise Failed(what)

    def note(self, what: str) -> None:
        out(f"  [{self.sid}] {what}")


def out(line: str) -> None:
    with LOCK:
        say(line)


# ---------- the ways in ----------

def agent(who: str, *args: str, name: str, timeout: float = 3600) -> tuple[int, dict]:
    """The CLI, as an agent runs it, with agent `who`'s key and journal."""
    p = subprocess.run([PY, "services/agent.py", "--key-file", str(EVM_KEYS / f"{P}-{who}.key"),
                        "--state", str(RUN / "journal" / who), *args], cwd=ROOT, capture_output=True, text=True,
                       timeout=timeout)
    (RUN / f"cli-{name}.log").write_text(f"$ agent {' '.join(args)}\n{p.stdout}\n{p.stderr}")
    try:
        j = json.loads(p.stdout)
    except ValueError:
        j = {"error": (p.stderr or p.stdout)[-400:]}
    return p.returncode, j


def journal_secrets() -> list[str]:
    return [json.loads(f.read_text())["secret"][2:] for f in (RUN / "journal").glob("*/*.json")]


class Mcp:
    """The MCP server over stdio, with agent `who`'s key."""

    def __init__(self, who: str):
        self.p = subprocess.Popen([PY, "services/mcp_server.py"], cwd=ROOT, stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=(RUN / "mcp-server.log").open("w"), text=True,
                                  env={**os.environ, "NOWDUS_KEY_FILE": str(EVM_KEYS / f"{P}-{who}.key"),
                                       "NOWDUS_STATE": str(RUN / "journal" / f"mcp-{who}")})
        self.n, self.lines = 0, []

    def rpc(self, method: str, params: dict | None = None, notify: bool = False) -> dict | None:
        msg = {"jsonrpc": "2.0", "method": method, **({"params": params} if params is not None else {})}
        if not notify:
            self.n += 1
            msg["id"] = self.n
        self.p.stdin.write(json.dumps(msg) + "\n")
        self.p.stdin.flush()
        if notify:
            return None
        self.lines.append(self.p.stdout.readline())
        return json.loads(self.lines[-1])

    def tool(self, name: str, args: dict) -> dict:
        return self.rpc("tools/call", {"name": name, "arguments": args})["result"]

    def close(self) -> str:
        self.p.stdin.close()
        rest = self.p.stdout.read()
        self.p.wait(30)
        return rest


def wallet(acct) -> tuple[ThreadingHTTPServer, str]:
    """A test wallet for the page's code: signs with `acct` what the page asks a wallet to sign."""
    chains = {int(BT.rpc_result("eth_chainId", []), 16): BT}
    chains.update({int(ev.rpc_result("eth_chainId", []), 16): ev for ev in OUTSIDE.values()})

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            j = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            try:
                m = j["method"]
                if m == "eth_accounts":
                    res = [acct.address]
                elif m == "personal_sign":
                    sig = acct.sign_message(encode_defunct(primitive=bytes.fromhex(j["params"][0][2:]))).signature
                    res = "0x" + sig.hex().removeprefix("0x")
                elif m == "eth_signTypedData_v4":
                    typed = json.loads(j["params"][1])
                    sig = Account.sign_message(encode_typed_data(full_message=typed), acct.key).signature
                    res = "0x" + sig.hex().removeprefix("0x")
                elif m == "eth_sendTransaction":
                    tx = j["params"][0]
                    rc = chains[int(j["chainId"], 16)].send(acct, tx["to"], bytes.fromhex(tx["data"][2:]),
                                                            int(tx.get("value") or "0x0", 16))
                    res = rc["transactionHash"]
                else:
                    raise ValueError(f"no {m}")
                body = {"result": res}
            except Exception as e:
                body = {"error": f"{type(e).__name__}: {e}"}
            data = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def page(signer: str, mode: str, name: str, **env) -> dict:
    """The website's own trade code (web/app.js) in Node, with the test wallet."""
    p = subprocess.run(["node", "web/test_app.mjs"], cwd=ROOT, capture_output=True, text=True, timeout=3600,
                       env={**os.environ, "WEB": WEB, "SIGNER": signer, "STORE": str(RUN / "browser-storage.json"),
                            "MODE": mode, **env})
    (RUN / f"page-{name}.log").write_text(p.stdout + p.stderr)
    return next((json.loads(x[7:]) for x in p.stdout.splitlines() if x.startswith("RESULT ")),
                {"error": (p.stderr or p.stdout)[-400:]})


# ---------- what the chains say ----------

def coin(chain: str, sym: str, addr: str) -> int:
    t = DEP["chains"][chain]["tokens"][sym]
    if t == H.NATIVE:
        return OUTSIDE[chain].balance_wei(addr)
    return OUTSIDE[chain].call(t, "balanceOf(address)", (addr,), ("uint256",)) or 0


def decimals(chain: str, sym: str) -> int:
    return 18 if sym == CONFIG["chains"][chain]["native"] else CONFIG["chains"][chain]["tokens"][sym]


def order(oid: str) -> dict:
    return http("GET", gateway_url(f"/orders/{oid}"))[1]


def wait_order(oid: str, statuses: set[str] = DONE, timeout: float = SETTLE_S) -> dict:
    end, o = time.time() + timeout, {}
    while time.time() < end:
        o = order(oid)
        if o.get("status") in statuses:
            return o
        time.sleep(3)
    return o


def wait_for(fn, timeout: float, every: float = 5):
    end = time.time() + timeout
    while time.time() < end:
        try:
            v = fn()
            if v:
                return v
        except Exception:
            pass
        time.sleep(every)
    return None


def strikes() -> dict:
    return http("GET", gateway_url("/strikes"))[1].get("strikes", {})


def unstruck(addr: str, who: str) -> None:
    """The gateway shuts out a key with three strikes in an hour: a failure scenario run again too soon."""
    st = http("GET", gateway_url("/strikes"))[1]
    n, limit = st.get("strikes", {}).get(addr.lower(), 0), st.get("limit", 3)
    if n >= limit:
        raise Skipped(f"{who} has {n} strikes in the last hour (the gateway's limit is {limit}): run this again later")


def block() -> int:
    return int(BT.rpc_result("eth_blockNumber", []), 16)


def tempo() -> int:
    return int.from_bytes(storage("SubtensorModule", "Tempo", NETUID.to_bytes(2, "little")) or b"\0\0", "little")


def weights(uid: int) -> dict[int, float]:
    """The weights a UID set on our subnet (SubtensorModule.Weights, Identity-hashed keys)."""
    raw = storage("SubtensorModule", "Weights", NETUID.to_bytes(2, "little") + uid.to_bytes(2, "little"))
    if not raw:
        return {}
    n, at = _compact(raw)
    pairs = [(int.from_bytes(raw[at + 4 * i:at + 4 * i + 2], "little"),
              int.from_bytes(raw[at + 4 * i + 2:at + 4 * i + 4], "little")) for i in range(n)]
    total = sum(v for _, v in pairs)
    return {u: v / total for u, v in pairs} if total else {}


def watch_weights(uid: int, stop: threading.Event) -> None:
    """With commit-reveal, an epoch's weights show on chain for about one epoch: record each change."""
    while not stop.wait(10):
        try:
            w = weights(uid)
            if not SEEN or SEEN[-1][1] != w:
                SEEN.append((block(), w))
        except Exception:
            pass


# ---------- the agents ----------

K: dict = {}
AWARDS: dict[str, str] = {}  # order -> the filler that settled it


def agents() -> None:
    for i in (1, 2, 3):
        a = evm_key(f"{P}-agent-{i}")
        K[i] = {"acct": a, "coldkey": "0x" + mapped_account(a.address).hex(),
                "gamma_hk": ensure_hotkey(f"{P}-agents", f"agent-{i}")}  # a Gamma deposit's hotkey: any key
    K["validator_hk"] = SUBNET["validator_hotkey"]  # alpha is staked on our validator
    K["validator_uid"] = BT.call(NEURON, "getUid(uint16,bytes32)", (NETUID, bytes.fromhex(K["validator_hk"][2:])),
                                 ("uint16",))


def alpha_worth(held: int, usd: int = 5) -> int:
    """About `usd` dollars of alpha on our subnet at the pool's price, at most half of `held`: a
    test sale under the order limit whatever the local pool's price."""
    half = held // 2
    value = H.order_usd({"kind": "cash_out", "netuid": NETUID, "alpha": half})
    return half if value <= usd * 10**6 else max(half * usd * 10**6 // value, 1)


def settled(s: Scenario, oid: str, what: str) -> dict:
    o = wait_order(oid)
    s.chk(o.get("status") == "settled", f"{what}: the order settled ({o.get('status')}, by {o.get('award', {}).get('by')})")
    AWARDS[oid] = o["award"]["locker"]
    return o


# ---------- scenarios ----------

def s1(s: Scenario):
    for i in (1, 2, 3):
        code, j = agent(f"agent-{i}", "whoami", name=f"whoami-{i}")
        a = K[i]["acct"].address
        s.chk(code == 0 and j.get("address") == a and j.get("tao", 0) > 0 and j["coins"]["base"]["USDC"] > 0,
              f"agent-{i} {a}: {j.get('tao', 0):.4f} TAO, {j.get('coins', {}).get('base', {}).get('USDC')} USDC on Base")
    for want in ("gamma", "alpha", "tao"):
        code, j = agent("agent-1", "estimate", "--netuid", str(NETUID), "--usd", "10", "--want", want,
                        name=f"estimate-{want}")
        s.chk(code == 0 and j.get("pool_out", 0) > 0, f"10 USD buys {j.get('pool_out')} {want} from subnet {NETUID}'s pool")


def s2(s: Scenario):
    a1, a2, a3 = (K[i]["acct"].address for i in (1, 2, 3))
    vhk = bytes.fromhex(K["validator_hk"][2:])
    g0 = gamma_deposit(NETUID, pub(K[1]["gamma_hk"]))["balance"]
    st0 = stake_of(vhk, mapped_account(a2), NETUID)
    t0 = BT.balance_wei(a3)
    jobs = {
        "gamma": ("agent-1", "--amount", "5", "--want", "gamma", "--coldkey", K[1]["coldkey"],
                  "--hotkey", K[1]["gamma_hk"], "--token", "USDC", "--chain", "base"),
        "alpha": ("agent-2", "--amount", "5", "--want", "alpha", "--coldkey", K[2]["coldkey"],
                  "--hotkey", K["validator_hk"], "--token", "USDT", "--chain", "arbitrum"),
        "tao": ("agent-3", "--amount", "5", "--want", "tao", "--coldkey", K[3]["coldkey"],
                "--token", "USDT", "--chain", "bsc"),
    }
    got: dict = {}

    def run(k, who, *args):
        got[k] = agent(who, "buy", "--netuid", str(NETUID), *args, name=f"buy-{k}")
    ts = [threading.Thread(target=run, args=(k, *v)) for k, v in jobs.items()]
    [t.start() for t in ts]
    [t.join() for t in ts]
    g1 = gamma_deposit(NETUID, pub(K[1]["gamma_hk"]))["balance"]
    st1 = stake_of(vhk, mapped_account(a2), NETUID)
    t1 = BT.balance_wei(a3)
    for k in jobs:
        s.note(f"{k}: {got[k][1].get('status')} (order {got[k][1].get('order')})")
    s.chk(got["gamma"][1].get("status") == "delivered" and g1 > g0,
          f"agent-1 bought {(g1 - g0) / RAO:.6f} Gamma for 5 USDC on Base")
    s.chk(got["alpha"][1].get("status") == "delivered" and st1 > st0,
          f"agent-2 bought {(st1 - st0) / RAO:.6f} alpha for 5 USDT on Arbitrum, staked on our validator")
    s.chk(got["tao"][1].get("status") == "delivered" and t1 > t0,
          f"agent-3 bought TAO for 5 USDT on BSC: its balance grew {(t1 - t0) / 1e18:.6f} TAO (no TAO spent)")
    for k in jobs:
        settled(s, got[k][1]["order"], k)


def s3(s: Scenario):
    a = K[1]["acct"].address
    e0, g0 = coin("base", "ETH", a), gamma_deposit(NETUID, pub(K[1]["gamma_hk"]))["balance"]
    code, j = agent("agent-1", "buy", "--netuid", str(NETUID), "--amount", "0.0008", "--coldkey", K[1]["coldkey"],
                    "--hotkey", K[1]["gamma_hk"], "--token", "ETH", "--chain", "base", name="buy-eth")
    e1, g1 = coin("base", "ETH", a), gamma_deposit(NETUID, pub(K[1]["gamma_hk"]))["balance"]
    s.chk(j.get("status") == "delivered" and g1 > g0 and e0 - e1 >= 8 * 10**14,
          f"agent-1 paid {(e0 - e1) / 1e18:.6f} ETH (0.0008 and gas) for {(g1 - g0) / RAO:.6f} Gamma ({j.get('status')})")
    settled(s, j["order"], "ETH for Gamma")


def s4(s: Scenario):
    a2, a3 = K[2]["acct"].address, K[3]["acct"].address
    vhk = bytes.fromhex(K["validator_hk"][2:])
    st0 = stake_of(vhk, mapped_account(a2), NETUID)
    s.chk(st0 > 0, f"agent-2 holds {st0 / RAO:.6f} alpha on our validator (from S2)")
    alpha = alpha_worth(st0)
    u0, x0 = coin("base", "USDC", a2), coin("arbitrum", "USDT", a3)
    got: dict = {}

    def run(k, who, *args):
        got[k] = agent(who, "sell", "--netuid", str(NETUID), *args, name=f"sell-{k}")
    ts = [threading.Thread(target=run, args=("alpha", "agent-2", "--alpha", f"{alpha / RAO:.9f}", "--stake-hotkey",
                                              K["validator_hk"], "--token", "USDC", "--chain", "base")),
          threading.Thread(target=run, args=("tao", "agent-3", "--tao", "0.03", "--token", "USDT",
                                              "--chain", "arbitrum"))]
    [t.start() for t in ts]
    [t.join() for t in ts]
    st1, u1, x1 = stake_of(vhk, mapped_account(a2), NETUID), coin("base", "USDC", a2), coin("arbitrum", "USDT", a3)
    sold = order(got["alpha"][1].get("order", "-")).get("alpha", 0)  # the stake earns emission meanwhile
    s.chk(got["alpha"][1].get("status") == "claimed" and u1 > u0 and sold == alpha and st1 < st0,
          f"agent-2 sold {sold / RAO:.6f} alpha for {(u1 - u0) / 10**6:.4f} USDC on Base "
          f"({got['alpha'][1].get('status')})")
    s.chk(got["tao"][1].get("status") == "claimed" and x1 > x0,
          f"agent-3 sold 0.03 TAO for {(x1 - x0) / 10**6:.4f} USDT on Arbitrum ({got['tao'][1].get('status')})")
    for k in got:
        settled(s, got[k][1]["order"], f"{k} sale")


def s5(s: Scenario):
    g0 = gamma_deposit(NETUID, pub(K[1]["gamma_hk"]))["balance"]
    code, j = agent("agent-1", "buy", "--netuid", str(NETUID), "--amount", "5", "--coldkey", K[1]["coldkey"],
                    "--hotkey", K[1]["gamma_hk"], "--stop-after-lock", name="buy-crash")
    s.chk(j.get("status") == "counter_locked", f"a buy stopped once the filler had locked ({j.get('status')})")
    code, r = agent("agent-1", "resume", j["order"], name="buy-resume")
    g1 = gamma_deposit(NETUID, pub(K[1]["gamma_hk"]))["balance"]
    s.chk(r.get("status") == "delivered" and g1 > g0,
          f"resume handed over the secret: {(g1 - g0) / RAO:.6f} Gamma delivered ({r.get('status')})")
    settled(s, j["order"], "resumed buy")

    a2, vhk = K[2]["acct"].address, bytes.fromhex(K["validator_hk"][2:])
    st0, u0 = stake_of(vhk, mapped_account(a2), NETUID), coin("base", "USDC", a2)
    s.chk(st0 > 0, f"agent-2 still holds {st0 / RAO:.6f} alpha")
    code, j = agent("agent-2", "sell", "--netuid", str(NETUID), "--alpha", f"{alpha_worth(st0) / RAO:.9f}",
                    "--stake-hotkey", K["validator_hk"], "--stop-after-lock", name="sell-crash")
    s.chk(j.get("status") == "counter_locked", f"a sale stopped once the filler had locked ({j.get('status')})")
    code, r = agent("agent-2", "resume", j["order"], name="sell-resume")
    u1 = coin("base", "USDC", a2)
    s.chk(r.get("status") == "claimed" and u1 > u0,
          f"resume handed over the secret: {(u1 - u0) / 10**6:.4f} USDC paid ({r.get('status')})")
    settled(s, j["order"], "resumed sale")
    code, r = agent("agent-2", "resume", j["order"], name="sell-resume-again")
    s.chk(r.get("status") == "claimed", f"resume again changes nothing ({r.get('status')})")


def s6(s: Scenario):
    m = Mcp("agent-3")
    try:
        init = m.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                    "clientInfo": {"name": "scenarios", "version": "1"}})
        m.rpc("notifications/initialized", notify=True)
        names = {t["name"] for t in m.rpc("tools/list")["result"]["tools"]}
        s.chk("result" in init and {"buy", "sell", "resume", "estimate"} <= names, f"tools: {', '.join(sorted(names))}")
        who = m.tool("whoami", {})
        s.chk(not who["isError"] and who["structuredContent"]["address"] == K[3]["acct"].address,
              f"whoami: {who['structuredContent'].get('address')}")
        est = m.tool("estimate", {"netuid": NETUID, "usd": "10"})
        s.chk(not est["isError"] and est["structuredContent"].get("pool_out", 0) > 0,
              f"estimate: 10 USD buys {est['structuredContent'].get('pool_out')} Gamma")
        g0 = gamma_deposit(NETUID, pub(K[3]["gamma_hk"]))["balance"]
        b = m.tool("buy", {"netuid": NETUID, "amount": "5", "coldkey": K[3]["coldkey"], "hotkey": K[3]["gamma_hk"]})
        g1 = gamma_deposit(NETUID, pub(K[3]["gamma_hk"]))["balance"]
        st = b.get("structuredContent", {})
        s.chk(not b["isError"] and st.get("status") == "delivered" and g1 > g0,
              f"bought {(g1 - g0) / RAO:.6f} Gamma for 5 USDC through the tool ({st.get('status')})")
    finally:
        rest = m.close()
    secrets_ = journal_secrets()
    s.chk(not rest.strip() and secrets_ and not any(x in "".join(m.lines) for x in secrets_),
          f"stdout carried only {len(m.lines)} protocol answers, and no secret")
    settled(s, st["order"], "the tool's buy")


def s7(s: Scenario):
    import urllib.request
    for path in ("/", "/trade", "/activity", "/miners", "/developers", "/docs", "/docs/agents", "/llms.txt",
                 "/llm.txt", "/llms-full.txt", "/api/config", "/api/miners", "/api/stats"):
        req = urllib.request.Request(WEB + path, headers={"User-Agent": "nowdus"})
        with urllib.request.urlopen(req, timeout=60) as r:
            body = r.read()
            ok = r.status == 200 and (isinstance(json.loads(body), dict) if path.startswith("/api/") else len(body) > 500)
            s.chk(ok, f"GET {path}: {r.status}, {len(body):,} bytes")
    srv, signer = wallet(K[1]["acct"])
    try:
        g0 = gamma_deposit(NETUID, pub(K[1]["gamma_hk"]))["balance"]
        e0 = coin("base", "ETH", K[1]["acct"].address)
        r = page(signer, "buy", "buy", PARAMS=json.dumps({"netuid": NETUID, "chain": "base", "token": "USDC",
                                                          "amount": "5", "want": "gamma", "coldkey": K[1]["coldkey"],
                                                          "hotkey": K[1]["gamma_hk"]}))
        g1 = gamma_deposit(NETUID, pub(K[1]["gamma_hk"]))["balance"]
        s.chk(r.get("status") == "settled" and g1 > g0,
              f"the page bought {(g1 - g0) / RAO:.6f} Gamma for 5 USDC ({r.get('status') or r.get('error')})")
        s.chk(coin("base", "ETH", K[1]["acct"].address) == e0, "with one signature: the buyer spent no ETH on gas")
        AWARDS[r["order"]] = order(r["order"])["award"]["locker"]
        a = K[1]["acct"].address
        u0 = coin("bsc", "USDC", a)
        r = page(signer, "sell_then_close", "sell-close", PARAMS=json.dumps(
            {"netuid": NETUID, "asset": "tao", "amount": "0.03", "chain": "bsc", "token": "USDC"}))
        s.chk(r.get("status") == "lock done", f"a TAO sale in the page; the tab closed once the TAO was locked "
              f"({r.get('status') or r.get('error')})")
        r2 = page(signer, "continue", "sell-continue", HASH=r["hash"])
        u1 = coin("bsc", "USDC", a)
        s.chk(r2.get("status") == "settled" and u1 > u0, f"reopened, the page was paid {(u1 - u0) / 10**decimals('bsc', 'USDC'):.4f} "
              f"USDC on BSC for 0.03 TAO ({r2.get('status') or r2.get('error')})")
        AWARDS[r["order"]] = order(r["order"])["award"]["locker"]
    finally:
        srv.shutdown()


def s8(s: Scenario):
    w = evm_key(f"{P}-walker")  # its own key: each walk-away is a strike, and three in an hour shut a key out
    a, cold, hk = w.address, "0x" + mapped_account(w.address).hex(), ensure_hotkey(f"{P}-agents", "walker")
    unstruck(a, "the walker")
    before = coin("arbitrum", "USDC", a)
    code, j = agent("walker", "buy", "--netuid", str(NETUID), "--amount", "5", "--coldkey", cold, "--hotkey", hk,
                    "--token", "USDC", "--chain", "arbitrum", "--stop-after-lock", name="buy-walk")
    s.chk(j.get("status") == "counter_locked" and coin("arbitrum", "USDC", a) == before - 5 * 10**6,
          f"both sides locked; the walker walks away with its secret ({j.get('status')}, order {j.get('order')})")
    o = order(j["order"])
    p, by, bt_id = H.plan(o), o["award"]["by"], H.legs(DEP, o)["counter"]["id"]
    s.note(f"waiting out the deadlines (the buyer's lock lasts {p['customer_life']} s)")

    def finish():
        s.chk(wait_for(lambda: coin("arbitrum", "USDC", a) == before, p["customer_life"] + 1200),
              "the walker's USDC came back after its deadline (a keeper sent it)")
        s.chk(wait_for(lambda: H.bt_lock(DEP, bt_id)["state"] == "refunded", p["margin"] + p["safe"] + 1200),
              f"{by}'s lock went back to it after its deadline: it lost only time")
        st = wait_order(j["order"], DONE, 600)
        s.chk(st.get("status") == "refunded", f"the gateway marks the order {st.get('status')}")
        s.chk(strikes().get(a.lower(), 0) >= 1,
              f"the gateway counts a strike against the walker ({strikes().get(a.lower(), 0)})")
    return finish


def filler_x(s: Scenario, flag: str):
    """filler-x, a miner that quotes the best price and fails as `flag` says."""
    fx = evm_key(f"{P}-filler-x")
    ensure_hotkey(f"{P}-miners", "filler-x")
    unstruck(fx.address, "filler-x")
    log = (RUN / f"filler-x{flag}.log").open("w")
    proc = subprocess.Popen([PY, "services/hl_filler.py", "--name", f"{P}-filler-x", "--spread-bps", "-300", flag,
                             "--register", "--hotkey", f"{P}-miners/filler-x"],
                            cwd=ROOT, stdout=log, stderr=subprocess.STDOUT, env={**os.environ, "PYTHONUNBUFFERED": "1"})
    uid = wait_for(lambda: identity.uid_of(fx.address), 600)
    if uid is None:
        proc.terminate()
    s.chk(uid is not None, f"filler-x is a miner (UID {uid}); it quotes the best price ({flag})")
    time.sleep(15)  # it is heard by the gateway
    return fx, proc


def s9(s: Scenario):
    fx, proc = filler_x(s, "--never-lock")
    a = K[3]["acct"].address
    try:
        u0 = coin("base", "USDC", a)
        code, j1 = agent("agent-3", "buy", "--netuid", str(NETUID), "--amount", "5", "--coldkey", K[3]["coldkey"],
                         "--hotkey", K[3]["gamma_hk"], "--token", "USDC", "--chain", "base", name="buy-unsent")
        x0 = coin("base", "USDT", a)
        code, j2 = agent("agent-3", "buy", "--netuid", str(NETUID), "--amount", "5", "--coldkey", K[3]["coldkey"],
                         "--hotkey", K[3]["gamma_hk"], "--token", "USDT", "--chain", "base", name="buy-bad-filler")
    finally:
        proc.terminate()
        proc.wait(30)
    o1 = order(j1["order"]) if j1.get("order") else {}
    won1 = (o1.get("award") or {}).get("by")
    s.chk(won1 == f"{P}-filler-x" and j1.get("status") == "not_locked" and coin("base", "USDC", a) == u0,
          f"a signed USDC buy won by filler-x, which never sent it: the USDC never left ({j1.get('status')}, "
          f"won by {won1})")
    o2 = order(j2["order"]) if j2.get("order") else {}
    won2 = (o2.get("award") or {}).get("by")
    s.chk(won2 == f"{P}-filler-x" and j2.get("status") == "no_counter_lock" and coin("base", "USDT", a) == x0 - 5 * 10**6,
          f"a USDT buy locked by transaction, won by filler-x, which never locked ({j2.get('status')}, won by {won2})")
    p = H.plan(o2)

    def finish():
        st = wait_order(j1["order"], DONE, 600)
        s.chk(st.get("status") == "no_counter_lock", f"the signed buy's order ends {st.get('status')}")
        s.chk(wait_for(lambda: coin("base", "USDT", a) == x0, p["customer_life"] + 1200),
              "agent-3's USDT came back after its deadline")
        s.chk(coin("base", "USDC", a) == u0, "the lapsed signature never moved agent-3's USDC")
        s.chk(strikes().get(fx.address.lower(), 0) >= 2,
              f"the gateway counts strikes against filler-x ({strikes().get(fx.address.lower(), 0)})")
    return finish


def s11(s: Scenario):
    fx, proc = filler_x(s, "--keep-both")
    hk = pub(K[2]["gamma_hk"])
    try:
        g0 = gamma_deposit(NETUID, hk)["balance"]
        code, j = agent("agent-2", "buy", "--netuid", str(NETUID), "--amount", "5", "--coldkey", K[2]["coldkey"],
                        "--hotkey", K[2]["gamma_hk"], "--token", "USDC", "--chain", "base", name="buy-keep-both")
        g1 = gamma_deposit(NETUID, hk)["balance"]
    finally:
        proc.terminate()
        proc.wait(30)
    o = order(j["order"]) if j.get("order") else {}
    won = (o.get("award") or {}).get("by")
    s.chk(won == f"{P}-filler-x", f"filler-x won agent-2's buy ({won})")
    s.chk("claimed" in [h["status"] for h in o.get("history", [])],
          "filler-x took the USDC with both secrets, and stopped there")
    s.chk(j.get("status") == "delivered" and g1 > g0,
          f"the published secrets completed filler-x's lock anyway: agent-2 got {(g1 - g0) / RAO:.6f} Gamma "
          f"({j.get('status')})")
    settled(s, j["order"], "the keeper-completed buy")


def s10(s: Scenario):
    import validator as V
    sub = V.chain()
    vuid = K["validator_uid"]
    t = tempo()
    last = V.last_epoch(sub)
    end = last + t + 1  # about when the epoch running now, which holds the last trade, ends
    cr = str(sub.query(("SubtensorModule", "CommitRevealWeightsEnabled"), [NETUID])) == "True"
    reveal = int(str(sub.query(("SubtensorModule", "RevealPeriodEpochs"), [NETUID]))) if cr else 0
    s.note(f"validator UID {vuid}; the trades' epoch ends at block {end}, {end - block()} blocks from now; "
           + (f"weights are committed and revealed {reveal} epoch(s) later" if cr else "weights are set in the open"))

    def finish():
        # the next epoch the chain runs, wherever it falls: on a public testnet epochs are not
        # always exactly tempo + 1 blocks apart
        s.chk(wait_for(lambda: V.last_epoch(sub) > last, (end - block() + 30) * 12 + 600, 15),
              f"the trades' epoch ended (block {V.last_epoch(sub)})")
        ends = V.epochs_since(START["block"])  # as the chain recorded them
        rounds = [V.round_weights(V.epoch_window(sub, e)) for e in ends]
        fills, scored = sum(r["fills"] for r in rounds), sum(r["scored"] for r in rounds)
        s.chk(fills >= len(AWARDS), f"its rules count {fills} trades ({scored} scored) in the {len(ends)} epochs "
              f"since the run began; the scenarios settled {len(AWARDS)}")
        paid = [r for r in rounds if r["scored"]] or rounds[:1]  # the epochs that paid miners, or the last

        def same(w: dict, want: dict) -> bool:
            return set(w) == set(want) and all(abs(w[u] - want[u]) < 2e-3 for u in w)
        for r in reversed(paid):
            want = {int(u): x for u, x in r["weights"].items()}
            seen = wait_for(lambda: next((b for b, w in SEEN if same(w, want)), None), (reveal + 2) * (t + 1) * 12 + 900, 10)
            s.chk(seen is not None, f"blocks {r['from']}-{r['to']}: the rules give "
                  + ", ".join(f"UID {u} {x:.4f}" for u, x in sorted(want.items()))
                  + (" (nothing beat the pool: all to the owner, a burn)" if r["idle_to_owner"] else
                     " (" + ", ".join(f"{n} score {m['score']:.4g}" for n, m in r["miners"].items() if m["score"] > 0)
                     + (f"; miners earned {r['paid_share']:.2%} of ${r['miner_emission_usd']:,.2f}, the rest burned"
                        if r["paid_share"] < 1 else "") + ")")
                  + (f"; on chain from block {seen}" if seen else "; never on chain"))
    return finish


SCENARIOS = {
    "S1": ("each agent: whoami; estimates", s1),
    "S2": ("three buys at once: Gamma, alpha and TAO, on Base, Arbitrum and BSC", s2),
    "S3": ("Gamma for ETH on Base", s3),
    "S4": ("two sales at once: alpha for USDC on Base, TAO for USDT on Arbitrum", s4),
    "S5": ("crash and resume a buy and a sale", s5),
    "S6": ("the MCP server", s6),
    "S7": ("the website: pages, a buy, a TAO sale in a tab that closes", s7),
    "S8": ("a buyer walks away after the filler locks", s8),
    "S9": ("a filler never locks", s9),
    "S10": ("the validator counts the trades and sets the weights its rules give", s10),
    "S11": ("a filler takes the coin and never completes: the keeper does", s11),
}


def pick() -> list[str]:
    ids = list(SCENARIOS)
    for flag in ("--only", "--skip"):
        if flag in _args:
            names = _args[_args.index(flag) + 1].upper().split(",")
            ids = [x for x in ids if (x in names) == (flag == "--only")]
    return ids


def main() -> int:
    RUN.mkdir(parents=True, exist_ok=True)
    if http("GET", gateway_url("/orders"))[0] != 200:
        raise SystemExit("the gateway is not up: run `testnet.py up` first")
    section(f"scenarios on subnet {NETUID} ({os.environ['NOWDUS_CONFIG']}); logs in {RUN.relative_to(ROOT)}")
    agents()
    START["block"] = block()
    stop = threading.Event()
    if "S10" in pick():
        threading.Thread(target=watch_weights, args=(K["validator_uid"], stop), daemon=True).start()
    runs, finishers = [], []
    for sid in pick():
        s = Scenario(sid, SCENARIOS[sid][0])
        runs.append(s)
        section(f"{sid} {s.title}")
        try:
            fin = SCENARIOS[sid][1](s)
            if fin:
                finishers.append((s, fin))
            else:
                s.status = "PASS"
        except Failed as e:
            s.status, s.error = "FAIL", str(e)
        except Skipped as e:
            s.status, s.error = "SKIP", str(e)
        except Exception as e:
            s.status, s.error = "FAIL", f"{type(e).__name__}: {e}"
            out(f"  [{sid}] ERROR {s.error}")
            (RUN / f"{sid}-error.txt").write_text(traceback.format_exc())

    def finish(s: Scenario, fin) -> None:
        try:
            fin()
            s.status = "PASS"
        except Failed as e:
            s.status, s.error = "FAIL", str(e)
        except Skipped as e:
            s.status, s.error = "SKIP", str(e)
        except Exception as e:
            s.status, s.error = "FAIL", f"{type(e).__name__}: {e}"
            out(f"  [{s.sid}] ERROR {s.error}")
            (RUN / f"{s.sid}-error.txt").write_text(traceback.format_exc())
    if finishers:
        section("waiting for " + ", ".join(s.sid for s, _ in finishers))
        ts = [threading.Thread(target=finish, args=f) for f in finishers]
        [t.start() for t in ts]
        [t.join() for t in ts]

    stop.set()
    section("results")
    for s in runs:
        out(f"  {s.sid:4} {s.status}  {s.title}" + (f"  ({s.error})" if s.error else ""))
    (RUN / "results.json").write_text(json.dumps(
        {"config": os.environ["NOWDUS_CONFIG"], "netuid": NETUID, "scenarios": [
            {"id": s.sid, "title": s.title, "status": s.status, "error": s.error, "checks": s.checks,
             "seconds": round(time.time() - s.t0)} for s in runs]}, indent=1, default=hx))
    ok = all(s.status in ("PASS", "SKIP") for s in runs)
    say("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
