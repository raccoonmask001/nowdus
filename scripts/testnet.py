"""Our test deployment on public testnets (config/testnet.json): Bittensor testnet, Ethereum Sepolia,
Base Sepolia, Arbitrum Sepolia and BSC Testnet. Test money only; state in the config's state_dir.

  testnet.py keys      make the keys, once, and show where to send test money (the funder)
  testnet.py status    each key's money on each chain, and what is deployed
  testnet.py fund      hand out the funder's test money, and mint test coins, to the other keys
  testnet.py deploy    TestTokens and HashEscrow on each outside chain, HashPayIn on Bittensor
  testnet.py subnet    register our subnet, start it, turn Gamma on, register and stake a validator
  testnet.py up        run the gateway, a keeper, the fillers, a validator and the website (Ctrl-C)

Every step is safe to run again: it skips what is done. `deploy` replaces an escrow whose fee or
treasury is not the config's (both are fixed in the contract), keeping the test coins. One funded key (the funder) pays for
everything; the others get what `funding` in the config says.

--config FILE runs it against another config. config/rehearsal.json rehearses it all on the local
chains first; there `fund` tops up the funder itself, and `up` keeps the local TAO price fresh.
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
_args = sys.argv[1:]
if "--config" in _args:
    i = _args.index("--config")
    os.environ["NOWDUS_CONFIG"] = str(Path(_args[i + 1]).resolve())
    del _args[i:i + 2]
os.environ.setdefault("NOWDUS_CONFIG", str(ROOT / "config" / "testnet.json"))
sys.path.insert(0, str(ROOT / "scripts" / "lib"))
sys.path.insert(0, str(ROOT / "services"))

import rpc_pacer  # noqa: E402
from eth_utils import keccak  # noqa: E402

rpc_pacer.ensure_running()  # a public node: every call goes through the pacer
import hashlock as H  # noqa: E402
import prices  # noqa: E402
from common import CONFIG, STATE_DIR, gateway_url, http, hx  # noqa: E402
from nowdus import (BT, CHAIN_CONFIG, NEURON, OUTSIDE, RAO, SUBNET, WEI_PER_RAO, btcli, btcli_try,  # noqa: E402
                    ensure_hotkey, ensure_stake_evm, ensure_wallet, evm_key, feed_price, h160_to_ss58, pub, say,
                    section, ss58_of, storage)

P = CONFIG.get("keys_prefix", "tn")
REHEARSAL = bool(CONFIG.get("rehearsal"))
FUND = CONFIG["funding"]
SUB = CONFIG.get("subnet", {})
# filler-x and walker: the filler and the buyer of scripts/scenarios.py that fail on purpose (S9, S8)
EVM_NAMES = ("funder", "treasury", "keeper", "filler-a", "filler-b", "filler-x", "validator", "agent-1", "agent-2",
             "agent-3", "walker")
FILLERS = {f["name"]: (f["spread_bps"], f.get("liquid_spread_bps", f["spread_bps"])) for f in CONFIG["fillers"]}
SUBNET_FILE = ROOT / CONFIG["identity"]["subnet_file"]
PY = str(ROOT / ".venv" / "bin" / "python")
TRANSFER = "0x0000000000000000000000000000000000000800"  # TAO from an EVM key to any Bittensor account
FALLBACK_DELAY_S = 600


def key(name: str):
    return evm_key(f"{P}-{name}")


def owner() -> str:
    """Our subnet's owner: a native wallet, since starting a subnet takes a native signature."""
    ensure_wallet(f"{P}-owner")
    ensure_hotkey(f"{P}-owner", "default")
    return ss58_of(f"{P}-owner")


def tao(addr: str) -> float:
    return BT.balance_wei(addr) / 10**18


def native_tao(ss58: str) -> float:
    raw = storage("System", "Account", _blake2_128concat(pub(ss58)))
    return int.from_bytes(raw[16:24], "little") / RAO if raw else 0.0


def _blake2_128concat(b: bytes) -> bytes:
    import hashlib
    return hashlib.blake2b(b, digest_size=16).digest() + b


# ---------- keys ----------

def keys() -> int:
    section(f"keys ({P}-*, in .wallets/; never printed)")
    for n in EVM_NAMES:
        say(f"  {P}-{n:10} {key(n).address}")
    say(f"  {P}-owner     {owner()} (native wallet: our subnet's owner)")
    ensure_wallet(f"{P}-validator")
    say(f"  {P}-validator hotkey {ensure_hotkey(f'{P}-validator', 'default')}")
    for f in [*FILLERS, f"{P}-filler-x"]:
        say(f"  {f} hotkey {ensure_hotkey(f'{P}-miners', f.removeprefix(P + '-'))}")
    f = key("funder")
    section("send test money to the funder")
    say(f"  EVM chains ({', '.join(CHAIN_CONFIG)}): {f.address}")
    say(f"  Bittensor (TAO): {h160_to_ss58(f.address)}")
    need = needs()
    for chain, amount in need.items():
        say(f"  about {amount:g} {'TAO' if chain == 'bittensor' else CHAIN_CONFIG[chain]['native']} on {chain}")
    return 0


def needs() -> dict:
    """What the funder hands out, plus room for its own gas and deployments."""
    out = {"bittensor": round(sum(FUND["tao"].values()) + 3, 2)}
    for chain in CHAIN_CONFIG:
        out[chain] = round(sum(native_plan(chain).values()) + FUND.get("native_reserve", {}).get(chain, 0.02), 4)
    return out


def native_plan(chain: str) -> dict:
    """What each key gets of `chain`'s own coin. `native` in the config is one table for every chain,
    or one table per chain; `native_factor` scales a chain's share."""
    n = FUND["native"]
    table = n.get(chain, {}) if all(isinstance(v, dict) for v in n.values()) else n
    factor = FUND.get("native_factor", {}).get(chain, 1)
    return {name: amount * factor for name, amount in table.items()}


# ---------- status ----------

def status() -> int:
    dep = H.deployment() if H.DEPLOY_FILE.exists() else {"chains": {}}
    section("money (TAO on Bittensor; the native coin on each chain; test coins once deployed)")
    for n in EVM_NAMES:
        a = key(n).address
        row = [f"TAO {tao(a):.4f}"]
        for chain, c in CHAIN_CONFIG.items():
            ev = OUTSIDE[chain]
            row.append(f"{chain} {ev.balance_wei(a) / 1e18:.4f} {c['native']}")
            toks = dep["chains"].get(chain, {}).get("tokens", {})
            for sym, dec in c["tokens"].items():
                if sym in toks:
                    held = ev.call(toks[sym], "balanceOf(address)", (a,), ("uint256",)) or 0
                    if held:
                        row.append(f"{held / 10**dec:,.0f} {sym}")
        say(f"  {P}-{n:10} " + ", ".join(row))
    say(f"  {P}-owner     TAO {native_tao(owner()):.4f} (native)")
    section("deployment")
    for chain in CHAIN_CONFIG:
        c = dep["chains"].get(chain)
        say(f"  {chain}: " + (f"HashEscrow {c['escrow']}, coins {sorted(c['tokens'])}" if c else "not deployed"))
    say("  bittensor: " + (f"HashPayIn {dep['hashpayin']}" if dep.get("hashpayin") else "not deployed"))
    say("  our subnet: " + (f"{json.loads(SUBNET_FILE.read_text())}" if SUBNET_FILE.exists() else "not registered"))
    return 0


# ---------- fund ----------

def fund() -> int:
    f = key("funder")
    if REHEARSAL:
        section("rehearsal: the funder gets local test money")
        if tao(f.address) < needs()["bittensor"]:
            btcli("tx", "transfer", "--dest", h160_to_ss58(f.address), "--amount-tao", str(needs()["bittensor"] + 5),
                  "-w", "alice", "-y")
        for chain in CHAIN_CONFIG:
            OUTSIDE[chain].rpc_result("anvil_setBalance", [f.address, hex(10 * 10**18)])
    section("TAO from the funder")
    for name, amount in FUND["tao"].items():
        if name == f"{P}-owner":
            ck = owner()
            if native_tao(ck) < amount / 4:  # what is left after the lock is enough
                rc = BT.tx(f, TRANSFER, "transfer(bytes32)", (pub(ck),), value_wei=int(amount * RAO) * WEI_PER_RAO)
                say(f"  {name} (native {ck}): {amount} TAO {'sent' if rc['status_ok'] else 'FAILED'}")
            continue
        a = evm_key(name).address
        if tao(a) < amount / 4:  # a validator stakes most of its TAO: no top-up for that
            rc = BT.send(f, a, value_wei=int(amount * RAO) * WEI_PER_RAO)
            say(f"  {name}: {amount} TAO {'sent' if rc['status_ok'] else 'FAILED'}")
    for chain, c in CHAIN_CONFIG.items():
        section(f"{c['native']} on {chain} from the funder")
        ev = OUTSIDE[chain]
        for name, amount in native_plan(chain).items():
            a, want = evm_key(name).address, int(amount * 10**18)
            if ev.balance_wei(a) < want // 2:
                if ev.balance_wei(f.address) < want * 11 // 10:  # and its gas: the rest of the chains still get theirs
                    say(f"  {name}: needs {amount:g} {c['native']}, but the funder is short of it on {chain}: skipped")
                    continue
                rc = ev.send(f, a, value_wei=want)
                say(f"  {name}: {amount:g} {c['native']} {'sent' if rc['status_ok'] else 'FAILED'}")
    if H.DEPLOY_FILE.exists():
        coins(H.deployment())
    return 0


def coins(dep: dict) -> None:
    """Test coins for the fillers and agents: TestToken lets anyone mint."""
    f = key("funder")
    for chain, c in CHAIN_CONFIG.items():
        if chain not in dep["chains"]:
            say(f"  {chain}: not deployed yet, so no test coins there (run deploy)")
            continue
        ev, toks = OUTSIDE[chain], dep["chains"][chain]["tokens"]
        for name, amount in FUND["coins"].items():
            a = evm_key(name).address
            for sym, dec in c["tokens"].items():
                if (ev.call(toks[sym], "balanceOf(address)", (a,), ("uint256",)) or 0) < amount * 10**dec // 2:
                    ev.tx(f, toks[sym], "mint(address,uint256)", (a, amount * 10**dec))
        say(f"  {chain}: test coins for {', '.join(FUND['coins'])}")


# ---------- deploy ----------

def has_code(ev, addr: str | None) -> bool:
    return bool(addr) and ev.rpc_result("eth_getCode", [addr, "latest"]) not in ("0x", "0x0")


def current(ev, addr: str | None, payin: bool = False) -> bool:
    """Whether a contract is there and of today's code: locks under two secrets, and an escrow
    that owes what a claim could not pay (owed), or a HashPayIn whose locks keep their subnet's
    registration (14 fields)."""
    if not has_code(ev, addr) or ev.call(addr, "hashOf(bytes32,bytes32)", (bytes(32), bytes(32)), ("bytes32",)) is None:
        return False
    if payin:
        raw = ev.rpc_result("eth_call", [{"to": addr, "data": "0x" + keccak(text="locks(bytes32)")[:4].hex() + "00" * 32},
                                         "latest"])
        return len(raw) - 2 == 14 * 64
    return ev.call(addr, "owed(bytes32)", (bytes(32),), ("uint256",)) is not None


def deploy() -> int:
    f, treasury = key("funder"), key("treasury").address
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    dep = json.loads(H.DEPLOY_FILE.read_text()) if H.DEPLOY_FILE.exists() else {"chains": {}}
    section("contracts on the outside chains")
    for name, c in CHAIN_CONFIG.items():
        ev, have = OUTSIDE[name], dep["chains"].get(name)
        if have and all(a == H.NATIVE or has_code(ev, a) for a in have["tokens"].values()):
            if current(ev, have["escrow"]):
                fee = ev.call(have["escrow"], "feeBps()", (), ("uint16",))
                paid_to = ev.call(have["escrow"], "treasury()", (), ("address",))
                if fee == CONFIG["escrow"]["fee_bps"] and paid_to.lower() == treasury.lower():
                    say(f"  {name}: HashEscrow {have['escrow']} (kept)")
                    continue
            # older code, or another fee or treasury (both fixed in it): a new escrow, same test coins
            rc = ev.deploy(f, "HashEscrow", ["address", "uint16"], [treasury, CONFIG["escrow"]["fee_bps"]])
            old = have["escrow"]
            have.update(escrow=rc["contractAddress"], from_block=rc["block"])
            H.DEPLOY_FILE.write_text(json.dumps(dep, indent=1, default=hx))
            say(f"  {name}: HashEscrow {old} replaced by {rc['contractAddress']} "
                f"({CONFIG['escrow']['fee_bps']} bps); test coins kept")
            continue
        tokens = {c["native"]: H.NATIVE}
        for sym, decimals in c["tokens"].items():
            rc = ev.deploy(f, "TestToken", ["string", "uint8"], [sym, decimals])
            tokens[sym] = rc["contractAddress"]
        feeds = dict(c.get("feeds", {}))
        if c["native"] not in feeds:  # a rehearsal on anvil: no Chainlink there
            rc = ev.deploy(f, "MockPriceFeed", ["uint8", "int256"], [8, round(H.PRICES[c["native"]] * 10**8)])
            feeds[c["native"]] = rc["contractAddress"]
        rc = ev.deploy(f, "HashEscrow", ["address", "uint16"], [treasury, CONFIG["escrow"]["fee_bps"]])
        dep["chains"][name] = {"chain_id": c["chain_id"], "escrow": rc["contractAddress"], "tokens": tokens,
                               "from_block": rc["block"], "feeds": feeds}
        H.DEPLOY_FILE.write_text(json.dumps(dep, indent=1, default=hx))
        say(f"  {name}: deployed test coins {sorted(t for t in tokens if t != c['native'])} and HashEscrow {rc['contractAddress']}")
    section("HashPayIn on Bittensor")
    if current(BT, dep.get("hashpayin"), payin=True):
        say(f"  HashPayIn {dep['hashpayin']} (kept)")
    else:
        rc = BT.deploy(f, "HashPayIn", ["bytes32", "uint64"], [secrets.token_bytes(32), FALLBACK_DELAY_S])
        if not rc["status_ok"]:
            raise SystemExit("HashPayIn deploy failed")
        dep.update(hashpayin=rc["contractAddress"], from_block=rc["block"])
        say(f"  deployed HashPayIn {rc['contractAddress']} (fallback after {FALLBACK_DELAY_S} s)")
    base = dep["chains"]["base"]
    dep.update(usdc=base["tokens"]["USDC"], tokens=base["tokens"], escrow=base["escrow"], treasury=treasury,
               fee_bps=CONFIG["escrow"]["fee_bps"], fallback_delay_s=FALLBACK_DELAY_S)
    dep["pool_hotkey"] = hx(H.pool_hotkey(dep))
    if SUBNET_FILE.exists():
        s = json.loads(SUBNET_FILE.read_text())
        dep.update(netuid=s["netuid"], seller_hotkey=s["owner_hotkey_hex"])
    H.DEPLOY_FILE.write_text(json.dumps(dep, indent=1, default=hx))
    say(f"  wrote {H.DEPLOY_FILE.relative_to(ROOT)}")
    section("test coins")
    coins(dep)
    return 0


# ---------- our subnet ----------

def _owned_netuid(hotkey: bytes) -> int | None:
    """The subnet whose owner hotkey is ours, read from SubnetOwnerHotkey (an Identity-hashed map)."""
    total = int.from_bytes(storage("SubtensorModule", "TotalNetworks") or b"\0\0", "little")
    for n in range(1, max(total, 1) + 64):
        raw = storage("SubtensorModule", "SubnetOwnerHotkey", n.to_bytes(2, "little"))
        if raw == hotkey:
            return n
    return None


def subnet() -> int:
    ck = owner()
    hk = pub(ss58_of(f"{P}-owner", "default"))
    section("our subnet")
    netuid = _owned_netuid(hk)
    if netuid is None:
        lock = int.from_bytes(storage('SubtensorModule', 'NetworkLastLockCost') or bytes(8), 'little') / RAO
        if not REHEARSAL and lock > SUB.get("max_lock_tao", 10):  # a test chain's lock is about 1 TAO
            raise SystemExit(f"a subnet costs {lock:g} TAO here: is {CONFIG['bittensor_rpc']} a test chain?")
        say(f"  registering, owner {ck} (the lock costs about {lock:g} TAO or more)")
        ok, out = btcli_try("tx", "register-subnet", "-w", f"{P}-owner", "-H", "default", "-y")
        netuid = _owned_netuid(hk)
        if netuid is None:
            raise SystemExit(f"registration failed:\n{out[-1500:]}")
    say(f"  subnet {netuid}, owner {ck}")
    if not storage("SubtensorModule", "SubtokenEnabled", netuid.to_bytes(2, "little")) == b"\x01":
        for _ in range(40):
            ok, out = btcli_try("tx", "start-call", "--netuid", str(netuid), "-w", f"{P}-owner", "-y")
            if storage("SubtensorModule", "SubtokenEnabled", netuid.to_bytes(2, "little")) == b"\x01":
                break
            time.sleep(15)
    say(f"  started: {storage('SubtensorModule', 'SubtokenEnabled', netuid.to_bytes(2, 'little')) == b'\x01'}")

    def gamma_on() -> bool:
        return bool(BT.call(SUBNET, "getSubnetGammaEnabled(uint16)", (netuid,), ("bool",)))
    for _ in range(40):  # an owner waits out the subnet's admin freeze window
        if gamma_on():
            break
        btcli_try("sudo", "set", "--netuid", str(netuid), "--name", "gamma_enabled", "--value", "true",
                  "-w", f"{P}-owner", "-y")
        if not gamma_on():
            time.sleep(15)
    say(f"  Gamma on: {gamma_on()}")
    def tempo() -> int:
        return int.from_bytes(storage("SubtensorModule", "Tempo", netuid.to_bytes(2, "little")) or b"\0\0", "little")
    want = SUB.get("tempo")  # an owner may set 360 to 50,400 blocks
    for _ in range(40):
        if not want or tempo() == want:
            break
        btcli_try("sudo", "set", "--netuid", str(netuid), "--name", "tempo", "--value", str(want), "-w", f"{P}-owner", "-y")
        if tempo() != want:
            time.sleep(15)
    say(f"  tempo {tempo()}: an epoch every {tempo() + 1} blocks")

    section("a validator")
    vhk = pub(ensure_hotkey(f"{P}-validator", "default"))
    acct = key("validator")
    if not BT.call(NEURON, "isNetworkMember(bytes32,uint16)", (vhk, netuid), ("bool",)):
        rc = BT.tx(acct, NEURON, "burnedRegister(uint16,bytes32)", (netuid, vhk))
        say(f"  validator hotkey registered: {rc['status_ok']}")
    uid = BT.call(NEURON, "getUid(uint16,bytes32)", (netuid, vhk), ("uint16",))
    stake_tao = SUB.get("validator_stake_tao", 2)
    held = ensure_stake_evm(acct, vhk, netuid, RAO // 100, int(stake_tao * RAO))
    say(f"  validator stake {held / RAO:.4f} alpha (UID {uid})")
    SUBNET_FILE.parent.mkdir(parents=True, exist_ok=True)
    SUBNET_FILE.write_text(json.dumps({"netuid": netuid, "owner": ck, "owner_hotkey": ss58_of(f"{P}-owner", "default"),
                                       "owner_hotkey_hex": hx(hk), "validator_hotkey": hx(vhk)}, indent=1))
    if H.DEPLOY_FILE.exists():
        dep = json.loads(H.DEPLOY_FILE.read_text())
        dep.update(netuid=netuid, seller_hotkey=hx(hk))
        H.DEPLOY_FILE.write_text(json.dumps(dep, indent=1, default=hx))
    say(f"  wrote {SUBNET_FILE.relative_to(ROOT)}")
    return 0


# ---------- run it ----------

procs: list[subprocess.Popen] = []


def start(name: str, *args: str) -> None:
    log = (STATE_DIR / f"{name}.log").open("a")
    procs.append(subprocess.Popen([PY, *args], cwd=ROOT, stdout=log, stderr=subprocess.STDOUT,
                                  env={**os.environ, "PYTHONUNBUFFERED": "1"}))
    say(f"  {name} (log: {STATE_DIR.relative_to(ROOT)}/{name}.log)")


def wait_for(what: str, fn, timeout: float = 120) -> None:
    end = time.time() + timeout
    while time.time() < end:
        try:
            if fn():
                return
        except Exception:
            pass
        time.sleep(2)
    raise SystemExit(f"timed out waiting for {what}")


def up() -> int:
    if not (H.DEPLOY_FILE.exists() and SUBNET_FILE.exists()):
        raise SystemExit("deploy and subnet first")
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    section(f"services ({os.environ['NOWDUS_CONFIG']})")
    try:
        start("gateway", "services/hl_gateway.py")
        wait_for("the gateway", lambda: http("GET", gateway_url("/orders"))[0] == 200)
        start("keeper", "services/keeper.py", "--name", f"{P}-keeper")
        for name, (spread, liquid) in FILLERS.items():
            start(name, "services/hl_filler.py", "--name", name, "--spread-bps", str(spread),
                  "--liquid-spread-bps", str(liquid), "--register",
                  "--hotkey", f"{P}-miners/{name.removeprefix(P + '-')}")
        start("validator", "services/validator.py", "--name", f"{P}-validator")
        start("web", "services/web.py")
        web = f"http://{CONFIG['web']['host']}:{CONFIG['web']['port']}"
        wait_for("the website", lambda: http("GET", web + "/api/config")[0] == 200)
        say(f"  website: {web}")
        if REHEARSAL:
            threading.Thread(target=_feed, args=(stop,), daemon=True).start()
        say("UP")
        while not stop.wait(5):
            for p in procs:
                if p.poll() is not None:
                    say(f"  a service exited ({p.args[1]}, code {p.returncode}); see its log")
                    stop.set()
    except KeyboardInterrupt:
        pass
    finally:
        for p in procs:
            p.terminate()
        for p in procs:
            try:
                p.wait(10)
            except subprocess.TimeoutExpired:
                p.kill()
    return 0


def _feed(stop: threading.Event) -> None:
    """A rehearsal only: the local chain's TAO price goes stale unless someone feeds it."""
    while not stop.wait(15):
        try:
            prices.tao_usd()
        except prices.StalePrice:
            feed_price()
        except Exception as e:
            say(f"  (price feed: {e})")


COMMANDS = {"keys": keys, "status": status, "fund": fund, "deploy": deploy, "subnet": subnet, "up": up}

if __name__ == "__main__":
    if not _args or _args[0] not in COMMANDS:
        print(__doc__)
        sys.exit(2)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    sys.exit(COMMANDS[_args[0]]())
