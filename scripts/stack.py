"""A local stack to try the website and the agent tools by hand, beside the test runs: anvils for
the outside chains (state kept in runs/stack/), the contracts, a gateway, a keeper, two fillers
(miners of our subnet) and the web page, all on config/stack.json's ports, on the same local
Subtensor chain as the tests.

Usage: stack.py           start (Ctrl-C stops it; the next start reuses the anvils' state, and
                          redeploys what a fresh Subtensor chain lost)
Then open http://127.0.0.1:28100 and give a wallet coins with scripts/fund.py ADDRESS.
Run after step0.sh.
"""

from __future__ import annotations

import json
import os
import secrets
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.environ["NOWDUS_CONFIG"] = str(ROOT / "config" / "stack.json")
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "scripts" / "lib"))
sys.path.insert(0, str(ROOT / "services"))

import hashlock as H  # noqa: E402
import identity  # noqa: E402
import prices  # noqa: E402
from common import CONFIG, STATE_DIR, gateway_url, http, hx  # noqa: E402

from bittensor.evm.addresses import h160_to_ss58  # noqa: E402
from nowdus import (ALPHA, BT, CHAIN_CONFIG, OUTSIDE, RAO, btcli, ensure_hotkey, ensure_stake_evm,  # noqa: E402
                    ensure_wallet, eth_call, evm_key, feed_price, pub, say, section)

PY = str(ROOT / ".venv" / "bin" / "python")
ANVIL = str(ROOT / ".tools" / "foundry" / "anvil")
WEB = f"http://{CONFIG['web']['host']}:{CONFIG['web']['port']}"
FALLBACK_DELAY_S = 600
NO_BOOL = {"USDT"}
FILLERS = {"stack-filler-a": 100, "stack-filler-b": 300}  # name -> spread in bps
KEYS = ("stack-deployer", "stack-treasury", "stack-keeper", "stack-buyer", "stack-seller", *FILLERS)
FILLER_COINS = 50_000  # of each coin, per filler and chain
FILLER_TAO = 300
procs: dict[str, subprocess.Popen] = {}


def start(name: str, *args: str) -> None:
    log = (STATE_DIR / f"{name}.log").open("a")
    procs[name] = subprocess.Popen(list(args), stdout=log, stderr=subprocess.STDOUT, cwd=ROOT,
                                   env={**os.environ, "PYTHONUNBUFFERED": "1"})


def stop_all() -> None:
    for p in procs.values():
        if p.poll() is None:
            p.terminate()
    for p in procs.values():
        try:
            p.wait(10)
        except subprocess.TimeoutExpired:
            p.kill()


def wait_for(what: str, fn, timeout: float = 60):
    end = time.time() + timeout
    while time.time() < end:
        try:
            if fn():
                return
        except Exception:
            pass
        time.sleep(0.3)
    raise SystemExit(f"timed out waiting for {what}")


def has_code(ev, addr: str | None) -> bool:
    return bool(addr) and ev.rpc_result("eth_getCode", [addr, "latest"]) not in ("0x", "0x0")


def current(ev, addr: str | None) -> bool:
    """Whether a contract is there and of today's protocol (locks under two secrets)."""
    return has_code(ev, addr) and ev.call(addr, "hashOf(bytes32,bytes32)", (bytes(32), bytes(32)), ("bytes32",)) is not None


def tao_of(addr: str) -> int:
    return int(BT.rpc_result("eth_getBalance", [addr, "latest"]), 16) // 10**9


def anvils() -> None:
    section("anvils for the outside chains (state in runs/stack/)")
    for name, c in CHAIN_CONFIG.items():
        try:
            OUTSIDE[name].rpc("eth_chainId", [])
            raise SystemExit(f"something already listens on {c['rpc']}; is the stack running?")
        except SystemExit:
            raise
        except Exception:
            pass
        start(f"anvil-{name}", ANVIL, "--port", c["rpc"].rsplit(":", 1)[1], "--chain-id", str(c["chain_id"]),
              "--block-time", "2", "--state", str(STATE_DIR / f"anvil-{name}.json"), "--state-interval", "10")
    for name, c in CHAIN_CONFIG.items():
        wait_for(f"anvil-{name}", lambda ev=OUTSIDE[name], c=c: int(ev.rpc_result("eth_chainId", []), 16) == c["chain_id"])


def deploy(k: dict, trade: tuple[int, bytes]) -> dict:
    section("contracts")
    f = H.DEPLOY_FILE
    dep = json.loads(f.read_text()) if f.exists() else {"chains": {}}
    for name, c in CHAIN_CONFIG.items():
        ev = OUTSIDE[name]
        for acct in k.values():
            ev.rpc_result("anvil_setBalance", [acct.address, hex(100 * 10**18)])
        have = dep["chains"].get(name)
        if have and current(ev, have["escrow"]):
            say(f"  {name}: HashEscrow {have['escrow']} (kept)")
            continue
        tokens = {c["native"]: H.NATIVE}
        for sym, decimals in c["tokens"].items():
            rc = ev.deploy(k["stack-deployer"], "MockToken", ["string", "uint8", "bool", "uint16"],
                           [sym, decimals, sym not in NO_BOOL, 0])
            tokens[sym] = rc["contractAddress"]
        rc = ev.deploy(k["stack-deployer"], "MockPriceFeed", ["uint8", "int256"],
                       [8, round(H.PRICES[c["native"]] * 10**8)])
        feeds = {c["native"]: rc["contractAddress"]}
        rc = ev.deploy(k["stack-deployer"], "HashEscrow", ["address", "uint16"],
                       [k["stack-treasury"].address, CONFIG["escrow"]["fee_bps"]])
        dep["chains"][name] = {"chain_id": c["chain_id"], "escrow": rc["contractAddress"], "tokens": tokens,
                               "from_block": rc["block"], "feeds": feeds}
        say(f"  {name}: deployed coins {sorted(tokens)} and HashEscrow {rc['contractAddress']}")
    for name, c in CHAIN_CONFIG.items():
        for fname in FILLERS:
            for sym, decimals in c["tokens"].items():
                tok = dep["chains"][name]["tokens"][sym]
                held = OUTSIDE[name].call(tok, "balanceOf(address)", (k[fname].address,), ("uint256",))
                if held < FILLER_COINS * 10**decimals // 2:
                    OUTSIDE[name].tx(k["stack-deployer"], tok, "mint(address,uint256)",
                                     (k[fname].address, FILLER_COINS * 10**decimals))
    if not current(BT, dep.get("hashpayin")):
        feed_price()
        rc = BT.deploy(k["stack-deployer"], "HashPayIn", ["bytes32", "uint64"],
                       [secrets.token_bytes(32), FALLBACK_DELAY_S])
        if not rc["status_ok"]:
            raise SystemExit("HashPayIn deploy failed")
        dep.update(hashpayin=rc["contractAddress"], from_block=rc["block"])
        say(f"  bittensor: deployed HashPayIn {rc['contractAddress']} (fallback after {FALLBACK_DELAY_S} s)")
    else:
        say(f"  bittensor: HashPayIn {dep['hashpayin']} (kept)")
    base = dep["chains"]["base"]
    dep.update(usdc=base["tokens"]["USDC"], tokens=base["tokens"], escrow=base["escrow"],
               treasury=k["stack-treasury"].address, netuid=trade[0], seller_hotkey=hx(trade[1]), fee_bps=CONFIG["escrow"]["fee_bps"],
               fallback_delay_s=FALLBACK_DELAY_S)
    dep["pool_hotkey"] = hx(H.pool_hotkey(dep))
    f.write_text(json.dumps(dep, indent=1, default=hx))
    return dep


def trade_subnet() -> tuple[int, bytes]:
    """The subnet the page trades on by default: the first with Gamma on (step 0's service subnet;
    our own subnet has Gamma off), and its owner's hotkey."""
    import bittensor as bt
    from nowdus import WS, subnet_gamma_on
    n = next(n for n in range(1, 64) if subnet_gamma_on(n))
    return n, pub(str(bt.Subtensor(WS).query(("SubtensorModule", "SubnetOwnerHotkey"), [n])))


def fund_bt(k: dict, trade: tuple[int, bytes]) -> None:
    section("TAO for the fillers, the keeper and the demo keys")
    for name, tao in ((n, FILLER_TAO) for n in FILLERS):
        if tao_of(k[name].address) < tao * RAO // 2:
            btcli("tx", "transfer", "--dest", h160_to_ss58(k[name].address), "--amount-tao", str(tao), "-w", "alice", "-y")
    for name, tao in (("stack-deployer", 20), ("stack-keeper", 20), ("stack-buyer", 20), ("stack-seller", 100)):
        if tao_of(k[name].address) < tao * RAO // 2:
            btcli("tx", "transfer", "--dest", h160_to_ss58(k[name].address), "--amount-tao", str(tao), "-w", "alice", "-y")
    # stack-seller holds alpha on the trade subnet's owner hotkey, to hand to wallets (scripts/fund.py).
    netuid, hk = trade
    held = ensure_stake_evm(k["stack-seller"], hk, netuid, RAO // 10, 50 * RAO)
    say(f"  stack-seller holds {held / RAO:.6f} alpha on subnet {netuid}")


def feeder(k: dict, dep: dict, stop: threading.Event) -> None:
    """TAO/USD on Bittensor when no one else fed it lately, and the outside chains' feeds."""
    last_out = 0.0
    while not stop.wait(10):
        try:
            try:
                prices.tao_usd()
                fresh = True
            except prices.StalePrice:
                fresh = False
            raw = BT.rpc_result("state_getStorage", [prices.TAO_USD_KEY])
            fed_at = int.from_bytes(bytes.fromhex(raw[2:])[16:24], "little") if raw else 0
            if not fresh or BT.block_number() - fed_at > 120:
                feed_price()
            if time.time() - last_out > 600:
                for name, c in CHAIN_CONFIG.items():
                    feed = dep["chains"][name]["feeds"][c["native"]]
                    OUTSIDE[name].tx(k["stack-deployer"], feed, "setAnswer(int256)", (round(H.PRICES[c["native"]] * 10**8),))
                last_out = time.time()
        except Exception as e:
            say(f"  (price feed failed: {e})")


def services() -> None:
    section("services")
    start("hl-gateway", PY, "services/hl_gateway.py")
    start("keeper", PY, "services/keeper.py", "--name", "stack-keeper")
    wait_for("the gateway", lambda: http("GET", gateway_url("/orders"))[0] == 200)
    for name, spread in FILLERS.items():
        ensure_hotkey("miners", name)
        start(name, PY, "services/hl_filler.py", "--name", name, "--spread-bps", str(spread), "--register",
              "--hotkey", f"miners/{name}")
    start("web", PY, "services/web.py")
    wait_for("the web page", lambda: http("GET", WEB + "/api/config")[0] == 200)
    wait_for("the fillers' miner UIDs", lambda: all(identity.uid_of(evm_key(n).address) is not None for n in FILLERS), 120)
    for n in FILLERS:
        say(f"  {n}: miner UID {identity.uid_of(evm_key(n).address)} on subnet {identity.NETUID}")


def demo(k: dict, trade: tuple[int, bytes]) -> None:
    """One buy and one sell from the demo keys on a first start, so the tables are not empty."""
    marker = STATE_DIR / "demo-done"
    if marker.exists():
        return
    ensure_wallet("stack")
    hk = ensure_hotkey("stack", "buyer")
    cold = h160_to_ss58(k["stack-buyer"].address)
    agent = [PY, "services/agent.py", "--state", str(STATE_DIR / "demo-trades")]
    buyer = agent[:2] + ["--key-file", str(ROOT / ".wallets" / "evm" / "stack-buyer.key")] + agent[2:]
    seller = agent[:2] + ["--key-file", str(ROOT / ".wallets" / "evm" / "stack-seller.key")] + agent[2:]
    for n in ("USDC",):
        tok = H.deployment()["chains"]["base"]["tokens"][n]
        OUTSIDE["base"].tx(k["stack-deployer"], tok, "mint(address,uint256)", (k["stack-buyer"].address, 1_000 * 10**6))
    tao = 30 * 10**6 * RAO * RAO // (10**6 * prices.tao_usd())  # about 30 USD of TAO, in rao
    netuid = trade[0]
    alpha = tao * RAO // (eth_call(ALPHA, "getAlphaPrice(uint16)", (netuid,), ("uint256",)) // RAO)
    log = (STATE_DIR / "demo.log").open("a")
    for what, cmd in (
        ("buy", buyer + ["buy", "--netuid", str(netuid), "--amount", "25", "--coldkey", cold,
                         "--hotkey", hk, "--want", "gamma", "--token", "USDC", "--chain", "base"]),
        ("sell", seller + ["sell", "--netuid", str(netuid), "--alpha", f"{alpha / RAO:.9f}",
                           "--stake-hotkey", hx(trade[1]), "--chain", "base", "--token", "USDC"])):
        say(f"  demo {what}…")
        r = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=600,
                           env={**os.environ, "PYTHONUNBUFFERED": "1"})
        log.write(r.stdout + r.stderr)
        try:
            status = json.loads(r.stdout).get("status")
        except ValueError:
            status = None
        say(f"  demo {what}: {status or 'failed'} (runs/stack/demo.log)")
    marker.write_text(time.strftime("%Y-%m-%d %H:%M:%S"))


def faucet_server() -> None:
    """Local test coins for a wallet (scripts/fund.py), for the page's "Get test coins" button
    (POST {"address"}); once a minute per address."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import fund as F
    last: dict[str, float] = {}
    busy = threading.Lock()

    class Faucet(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            try:
                addr = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 4096)))["address"]
                if time.time() - last.get(addr.lower(), 0) < 60:
                    st, out = 429, {"error": "once a minute per address"}
                else:
                    last[addr.lower()] = time.time()
                    with busy:
                        st, out = 200, {"gave": F.fund(addr)}
            except Exception as e:
                st, out = 400, {"error": f"{type(e).__name__}: {e}"}
            data = json.dumps(out).encode()
            self.send_response(st)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a):
            pass

    url = CONFIG["web"]["faucet"]
    port = int(url.split(":")[2].split("/")[0])
    srv = ThreadingHTTPServer(("127.0.0.1", port), Faucet)
    threading.Thread(target=srv.serve_forever, daemon=True).start()


def main() -> int:
    k = {n: evm_key(n) for n in KEYS}
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    try:
        anvils()
        trade = trade_subnet()
        fund_bt(k, trade)
        dep = deploy(k, trade)
        threading.Thread(target=feeder, args=(k, dep, stop), daemon=True).start()
        faucet_server()
        services()
        threading.Thread(target=demo, args=(k, trade), daemon=True).start()
        chains = {"bittensor": {"rpc": CONFIG["bittensor_rpc"], "chain_id": int(BT.rpc_result("eth_chainId", []), 16)},
                  **{n: {"rpc": c["rpc"], "chain_id": c["chain_id"]} for n, c in CHAIN_CONFIG.items()}}
        (STATE_DIR / "stack.json").write_text(json.dumps({"web": WEB, "gateway": gateway_url(""), "chains": chains,
                                                           "pid": os.getpid()}, indent=1))
        section(f"STACK UP: {WEB}")
        for n, c in chains.items():
            say(f"  {n:9} chain id {c['chain_id']:6}  RPC {c['rpc']}")
        say("  coins for a wallet: scripts/fund.py ADDRESS")
        while not stop.wait(5):
            dead = [n for n, p in procs.items() if p.poll() is not None]
            for n in dead:
                say(f"  {n} exited ({procs[n].returncode}); see runs/stack/{n}.log")
                procs.pop(n)
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        stop_all()
    return 0


if __name__ == "__main__":
    sys.exit(main())
