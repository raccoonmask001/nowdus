"""Install the built wheel in a new virtualenv, away from the repository, and use it.

  .venv/bin/python packaging/smoke.py [--wheel FILE] [--python 3.10] [--key-file FILE] [--trade]

It checks that the commands install, that `nowdus --help` runs, and that nothing is imported from
the repository. It also runs `nowdus estimate` and `nowdus orders` against the network the wheel
ships with, and the MCP server's initialize and tools/list. With a key, it runs `nowdus whoami`.
With --trade and a funded key, it buys TAO for 2 USDC end to end.

State goes to a temporary folder, never to ~/.nowdus.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FAILS: list[str] = []


def check(ok: bool, what: str) -> None:
    print(f"  [{'ok' if ok else 'FAIL'}] {what}", flush=True)
    if not ok:
        FAILS.append(what)


def run(cmd: list[str], env: dict, cwd: Path, stdin: str | None = None, timeout: float = 300) -> tuple[int, str, str]:
    p = subprocess.run(cmd, env=env, cwd=cwd, input=stdin, capture_output=True, text=True, timeout=timeout)
    return p.returncode, p.stdout, p.stderr


def last_json(out: str) -> dict:
    """The last JSON object printed: the CLI prints one, indented, after any log lines."""
    lines = out.splitlines()
    for i in range(len(lines) - 1, -1, -1):
        if lines[i].startswith("{"):
            try:
                return json.loads("\n".join(lines[i:]))
            except ValueError:
                continue
    return {}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--wheel", help="default: the newest nowdus wheel in dist/")
    ap.add_argument("--python", default="3.10", help="the Python to install it for (the oldest supported)")
    ap.add_argument("--key-file", help="an EVM key file, for whoami and --trade")
    ap.add_argument("--trade", action="store_true", help="buy TAO for 2 USDC with the key")
    a = ap.parse_args()
    wheel = Path(a.wheel) if a.wheel else max((ROOT / "dist").glob("nowdus-*.whl"), key=lambda p: p.stat().st_mtime)
    with zipfile.ZipFile(wheel) as z:
        net = json.loads(z.read("nowdus/network.json"))
    netuid = net["deployment"]["netuid"]
    tmp = Path(tempfile.mkdtemp(prefix="nowdus-smoke-"))
    print(f"== {wheel.name} on Python {a.python}, network {net.get('name')}, in {tmp}")
    try:
        uv = shutil.which("uv")
        if not uv:
            raise SystemExit("smoke.py needs uv, to make the virtualenv")
        subprocess.run([uv, "venv", "--quiet", "--python", a.python, str(tmp / "venv")], check=True)
        subprocess.run([uv, "pip", "install", "--quiet", "--python", str(tmp / "venv" / "bin" / "python"), str(wheel)],
                       check=True)
        bin_ = tmp / "venv" / "bin"
        env = {k: v for k, v in os.environ.items() if not k.startswith(("NOWDUS_", "PYTHON", "VIRTUAL_ENV"))}
        env |= {"NOWDUS_HOME": str(tmp / "home"), "NOWDUS_STATE": str(tmp / "home" / "trades"), "HOME": str(tmp / "home")}
        if a.key_file:
            env["NOWDUS_KEY_FILE"] = str(Path(a.key_file).resolve())

        check((bin_ / "nowdus").is_file() and (bin_ / "nowdus-mcp").is_file(), "nowdus and nowdus-mcp are installed")
        rc, out, _ = run([str(bin_ / "nowdus"), "--help"], env, tmp)
        check(rc == 0 and "buy" in out and "resume" in out, "nowdus --help lists the commands")
        probe = ("import json, sys, nowdus, nowdus.common as c, nowdus.agent, nowdus.mcp_server\n"
                 "repo = [m.__file__ for m in list(sys.modules.values()) if sys.argv[1] in str(getattr(m, '__file__', ''))]\n"
                 "print(json.dumps({'file': c.__file__, 'packaged': c.PACKAGED, 'version': nowdus.__version__, 'repo': repo}))")
        rc, out, err = run([str(bin_ / "python"), "-c", probe, str(ROOT)], env, tmp)
        info = last_json(out)
        check(rc == 0 and info.get("packaged") and str(tmp) in info.get("file", "") and not info.get("repo"),
              f"imports from the virtualenv only (version {info.get('version')}){'' if rc == 0 else ': ' + err[-300:]}")

        rc, out, err = run([str(bin_ / "nowdus"), "estimate", "--netuid", str(netuid), "--usd", "25"], env, tmp)
        est = last_json(out)
        check(rc == 0 and est.get("pool_out", 0) > 0,
              f"estimate: 25 USD buys {est.get('pool_out')} Gamma on subnet {netuid}{'' if rc == 0 else ': ' + (out + err)[-300:]}")
        rc, out, err = run([str(bin_ / "nowdus"), "orders"], env, tmp)
        check(rc == 0 and isinstance(last_json(out), dict) and "error" not in last_json(out),
              f"orders: the gateway at {net['gateway']['url']} answers{'' if rc == 0 else ': ' + (out + err)[-300:]}")

        msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize",
                 "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "smoke", "version": "1"}}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}]
        rc, out, err = run([str(bin_ / "nowdus-mcp")], env, tmp, stdin="".join(json.dumps(m) + "\n" for m in msgs), timeout=60)
        replies = [json.loads(x) for x in out.splitlines() if x.strip()]
        tools = [t["name"] for r in replies if r.get("id") == 2 for t in r.get("result", {}).get("tools", [])]
        check(rc == 0 and len(replies) == 2 and {"buy", "sell", "resume", "whoami"} <= set(tools),
              f"nowdus-mcp answers initialize and tools/list ({len(tools)} tools)")

        if a.key_file:
            rc, out, err = run([str(bin_ / "nowdus"), "whoami"], env, tmp)
            me = last_json(out)
            check(rc == 0 and me.get("address", "").startswith("0x") and me.get("coldkey"),
                  f"whoami: {me.get('address')}, coldkey {me.get('coldkey')}, "
                  f"{me.get('coins', {}).get('base', {}).get('USDC')} USDC on Base{'' if rc == 0 else ': ' + (out + err)[-300:]}")
            if a.trade:
                rc, out, err = run([str(bin_ / "nowdus"), "buy", "--netuid", str(netuid), "--amount", "2", "--want", "tao",
                                    "--coldkey", me.get("coldkey_hex", "")], env, tmp, timeout=600)
                t = last_json(out)
                check(rc == 0 and t.get("status") in ("delivered", "settled"),
                      f"buy: 2 USDC for TAO ended {t.get('status')!r}{'' if rc == 0 else ': ' + (out + err)[-400:]}")
                rc, out, _ = run([str(bin_ / "nowdus"), "trades"], env, tmp)
                check(rc == 0 and str(tmp) in last_json(out).get("state", ""), "trades: journaled in the temporary folder")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"== SMOKE {'FAIL: ' + '; '.join(FAILS) if FAILS else 'PASS'}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
