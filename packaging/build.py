"""Build the nowdus client for PyPI: a wheel and an sdist in dist/, checked, and not uploaded.

  .venv/bin/python packaging/build.py --network FILE

FILE is a network file from scripts/network.py. The script stages build/pypi/:

- src/nowdus/: the client's modules from services/, with their imports of each other made relative
  (`import hashlock as H` becomes `from . import hashlock as H`), and FILE as network.json;
- pyproject.toml and README.md from this folder.

It refuses a module that imports anything the package doesn't ship or depend on, except on a line
marked `# repository only`. Then it builds
with `uv build` (or `python -m build`) and checks with `twine check`. Upload: packaging/RELEASING.md.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HERE = ROOT / "packaging"
STAGE = ROOT / "build" / "pypi"
DIST = ROOT / "dist"

# The client: the CLI, the MCP server, and what they import.
MODULES = ("agent", "mcp_server", "hl_client", "hashlock", "common", "chain", "prices", "subnets", "estimates",
           "keeper")
DEPENDS = {"eth_abi", "eth_account", "eth_utils"}  # pyproject.toml's dependencies, as imported
IMPORT = re.compile(r"^(\s*)import (\w+)( as \w+)?(\s*#.*)?$")
FROM = re.compile(r"^(\s*)from (\w+) import ")

INIT = '''"""nowdus: swap coins on Ethereum, Base, Arbitrum and BNB Chain for TAO, alpha or Gamma on Bittensor, and back.

`nowdus --help` lists the commands; `nowdus-mcp` serves them to agents over MCP. The network this
package trades on is in network.json beside this file.
"""

from importlib.metadata import version

__version__ = version("nowdus")
'''
MAIN = '''import sys

from .agent import main

sys.exit(main())
'''


def relative(text: str, name: str) -> str:
    """The module with its imports of the client's other modules made relative; refuses one that
    imports anything else from the repository, or a third-party module that isn't a dependency."""
    out = []
    for line in text.splitlines(keepends=True):
        body = line.rstrip("\n")
        m = IMPORT.match(body)
        if m and m.group(2) in MODULES:
            line = f"{m.group(1)}from . import {m.group(2)}{m.group(3) or ''}{m.group(4) or ''}\n"
        elif (m := FROM.match(body)) and m.group(2) in MODULES:
            line = f"{m.group(1)}from .{m.group(2)} import {line[m.end():]}"
        out.append(line)
    text = "".join(out)
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.Import):
            tops = [a.name.split(".")[0] for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            tops = [node.module.split(".")[0]]
        else:
            continue
        if "# repository only" in text.splitlines()[node.lineno - 1]:
            continue  # a script entry the package never calls (keeper.main)
        bad = [t for t in tops if t not in sys.stdlib_module_names and t not in DEPENDS and t != "__future__"]
        if bad:
            raise SystemExit(f"{name}.py line {node.lineno} imports {', '.join(bad)}: not shipped and not a dependency")
    return text


def stage(network: Path) -> str:
    net = json.loads(network.read_text())
    for k in ("chains", "bittensor_rpc", "gateway", "deployment"):
        if k not in net:
            raise SystemExit(f"{network} has no {k!r}: make it with scripts/network.py")
    if "url" not in net["gateway"]:
        raise SystemExit(f"{network}: the gateway has no url")
    shutil.rmtree(STAGE, ignore_errors=True)
    pkg = STAGE / "src" / "nowdus"
    pkg.mkdir(parents=True)
    for name in MODULES:
        (pkg / f"{name}.py").write_text(relative((ROOT / "services" / f"{name}.py").read_text(), name))
    (pkg / "__init__.py").write_text(INIT)
    (pkg / "__main__.py").write_text(MAIN)
    (pkg / "network.json").write_text(json.dumps(net, indent=2) + "\n")
    for f in ("pyproject.toml", "README.md"):
        shutil.copy(HERE / f, STAGE / f)
    return tomllib.loads((HERE / "pyproject.toml").read_text())["project"]["version"]


def run(cmd: list[str]) -> None:
    print("$", " ".join(cmd), flush=True)
    subprocess.run(cmd, check=True)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--network", required=True, help="a network file from scripts/network.py")
    a = ap.parse_args()
    version = stage(Path(a.network))
    DIST.mkdir(exist_ok=True)
    for old in DIST.glob(f"nowdus-{version}*"):
        old.unlink()
    uv = shutil.which("uv")
    if uv:
        run([uv, "build", "--quiet", "--sdist", "--wheel", "--out-dir", str(DIST), str(STAGE)])
        run([shutil.which("uvx") or "uvx", "--quiet", "twine", "check", "--strict", *map(str, DIST.glob(f"nowdus-{version}*"))])
    else:
        run([sys.executable, "-m", "build", "--sdist", "--wheel", "--outdir", str(DIST), str(STAGE)])
        run([sys.executable, "-m", "twine", "check", "--strict", *map(str, DIST.glob(f"nowdus-{version}*"))])
    print(json.dumps({"version": version, "network": json.loads(Path(a.network).read_text()).get("name"),
                      "files": sorted(p.name for p in DIST.glob(f"nowdus-{version}*"))}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
