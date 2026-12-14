"""Website for people and agents: the live order book, recent trades, the miners' scores, and
buying and selling with a browser wallet (any EIP-1193 wallet, such as MetaMask) or any program
that can sign with an EVM key.

The page makes the customer's secret in the browser and keeps it there (and in the browser's
storage, to continue after a reload) until the filler's lock is right and final; then it hands it
to the gateway, for the filler to complete the trade with. The wallet signs the lock (one
signature, where the coin takes signed locks) or sends it; this service has no key. It builds what
the page asks the wallet to sign or send, and checks the filler's lock for the page before the
page hands over the secret. The page trusts the host that serves it, as any web page does; agents
can use services/agent.py (or its MCP server), which checks everything itself.

  GET  /, /trade, /activity, /miners, /developers, /docs[/NAME]   the website's pages
                               (web/layout.html around web/pages/*.html; docs/*.md as pages)
  GET  /assets/FILE, /app.js   the pages' styles and scripts
  GET  /api/config             chains, chain ids, contracts and coins
  GET  /api/orders[/ID]        from the gateway
  POST /api/orders             an order, passed on to the gateway as it is
  POST /api/orders/ID/authorize   a buyer's signed lock {v, r, s, deadline, valid_before}, to the gateway
  POST /api/orders/ID/release     the customer's secret {secret}, to the gateway (taken only once the
                               filler's lock is right and final)
  GET  /api/ss58/ADDRESS       an ss58 address as a 0x public key (checksum checked)
  GET  /api/miners             the miners' scores and weights in this epoch so far (validators set
                               them when it ends) and in the last epoch, and recent trades (cached)
  GET  /api/subnet/N           a subnet: Gamma on or off, its owner's hotkey
  GET  /api/subnet/N/validators  its validators by what their stakers earn, best first (where alpha goes by default)
  GET  /api/subnets            every subnet: its symbol, Gamma on or off, ours or not (kept fresh in the background)
  GET  /api/catalog, /api/catalog/N   the services directory: subnets that sell a service for Gamma, from
                               the chain and each service's manifest (web.catalog.rpc may name another chain)
  GET  /api/catalog/N/details  what the subnet's service publishes: its manifest whole, its price
                               files, its OpenAPI operations, its MCP address and its llms.txt
  GET  /api/stats              recent volume, trades, miners, price improvement, settle time,
                               the epoch, and live orders
  GET  /api/estimate?...       what the pool gives now: kind=buy&netuid&chain&token&amount&want, or
                               kind=sell&netuid&asset&amount&chain&token (amounts in whole units)
  GET  /api/holdings/ADDRESS   an address's coins, TAO, and alpha by subnet and hotkey
  POST /api/buy/ID/STEP        {"buyer": address}; STEP: lock, release, receive
  POST /api/sell/ID/STEP       {"seller": address}; STEP: lock, release, receive
                               Each answers {"ready": false, "why", "retry_s"} to ask again,
                               {"stop": true, "why"} to give up, or {"ready": true, "txs": [...]}
                               for the wallet to send in order; "next" names the step after it.
                               A buy's lock may answer "sign" instead: EIP-712 typed data for
                               eth_signTypedData_v4, posted with its deadline and valid_before to
                               the "post" path. release answers "release": post {"secret"} to
                               its "post" path. receive is done once the trade has paid out.
  POST /api/faucet             {"address"}: local test coins, where the stack runs a faucet
  GET  /api                    every route, as JSON
  GET  /robots.txt, /sitemap.xml, /manifest.webmanifest   for search engines and for adding the site
                               to a phone's home screen
  GET  /llms.txt, /llms-full.txt   a map of the site for language models, and the same with every
                               guide after it; links are absolute, on web.public_url or the Host
  GET  /agents.md, /docs/NAME.md   the guides as Markdown
  GET  /services.md, /services/N.md   the services directory as Markdown, for language models: every
                               subnet taking Gamma, and one subnet whole (products, prices, API, llms.txt)

Usage: web.py [--port 18100]
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import html
import json
import re
from concurrent.futures import ThreadPoolExecutor
import statistics
import threading
import time
import traceback
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl

import catalog
import catalog_md
import estimates
import hashlock as H
import identity
import markdown
import subnets
import validators
from common import CONFIG, MAX_BODY, ROOT, STATE_DIR, b32, gateway_url, http, hx, log

from bittensor.evm.addresses import ss58_to_pubkey
from chain import BT, GAMMA, Evm, STAKING, SUBNET, WEI_PER_RAO, _compact, calldata, netuids, ss58_encode, \
    storage, storage_many, subnet_gamma_on

NAME = "web"
WEB = ROOT / "web"
STATIC = {"/app.js": (WEB / "app.js", "text/javascript; charset=utf-8"),
          "/agents.md": (ROOT / "docs" / "agents.md", "text/markdown; charset=utf-8")}
HOST_RX = re.compile(r"[A-Za-z0-9.-]+(:\d{1,5})?|\[[0-9A-Fa-f:.]+\](:\d{1,5})?")
ASSET_TYPES = {"css": "text/css; charset=utf-8", "js": "text/javascript; charset=utf-8", "svg": "image/svg+xml",
               "json": "application/json", "woff2": "font/woff2", "txt": "text/plain; charset=utf-8", "png": "image/png"}
# Which network this site runs on, for the banner, the header and the footer. An empty banner shows none.
NETWORK = {"name": "Local network", "where": "a local network",
           "banner": "Local test network: test coins only, nothing here has real value.",
           **CONFIG.get("web", {}).get("network", {})}
NETWORK.setdefault("banner_short", f"{NETWORK['name']}: test coins only, nothing here has real value.")
# path: (page file, title, description, script)
PAGES = {
    "/": ("home", "Swap into Bittensor without giving up custody",
          ("Buy TAO, alpha or Gamma with USDC, USDT, DAI, ETH or BNB on Ethereum, Base, Arbitrum or BNB Chain, or sell them back. "
           "Miners compete to fill each order; hash locks settle both sides."), "home"),
    "/trade": ("trade", "Trade · nowdus", ("Swap a coin on Ethereum, Base, Arbitrum or BNB Chain for TAO, alpha or Gamma, or back, "
                                          "from your own wallet."), "trade"),
    "/services": ("services", "Services · nowdus", ("Inference, GPUs, confidential compute, video and more, sold by "
                                                   "Bittensor subnets for Gamma. Buy Gamma here with the coins you have."), "services"),
    "/activity": ("activity", "Activity · nowdus", "Live orders and recent trades.", "activity"),
    "/miners": ("miners", "Miners · nowdus", "The miners filling orders, their scores and weights this epoch.", "miners"),
    "/developers": ("developers", "Developers · nowdus", ("Trade from any program: the step API, an MCP server and a "
                                                         "command-line tool."), "developers"),
    "/docs": ("docs", "Docs · nowdus", "Guides for traders, agents, miners and validators.", None),
    "/privacy": ("privacy", "Privacy · nowdus", "What this site keeps, where, and why: no accounts, no cookies, no trackers.", None),
}
DOCS = {"agents": ("Trading as an agent", "Orders, signatures, the step API, the CLI and the MCP server.", "bot"),
        "miners": ("Running a miner", "Fill orders with your own money and earn weight.", "server"),
        "validators": ("Running a validator", "Score each epoch's trades from the chains and set weights.", "scale"),
        "owners": ("For subnet owners", "8% of the fee when people buy your subnet's Gamma or alpha here.", "grid")}
ICONS = json.loads((WEB / "assets" / "icons.json").read_text())
BUY_STEPS = ("lock", "release", "receive")
SELL_STEPS = ("lock", "release", "receive")
MINERS_EVERY_S = 30  # the miners' table of this epoch and the last
DAY_EVERY_S = CONFIG.get("web", {}).get("stats_every_s", 8640)  # the day's figures: 10 times a day
_miners: dict = {"t": 0, "miners": [], "error": "not scored yet"}
MINERS_FILE = STATE_DIR / "web-miners.json"  # the last scoring pass, kept for a restart
_chain_ids: dict[str, int] = {}


def chain_id(chain: str) -> int:
    if chain not in _chain_ids:
        _chain_ids[chain] = int(H.evm(chain).rpc_result("eth_chainId", []), 16)
    return _chain_ids[chain]


def tx(chain: str, to: str, sig: str, args: tuple, value: int = 0) -> dict:
    return {"chain": chain, "chainId": hex(chain_id(chain)), "to": to, "data": "0x" + calldata(sig, args).hex(),
            "value": hex(value), "what": sig.split("(")[0]}


# ---------- reads ----------

def config(_m, _b):
    dep = H.deployment()
    chains = {"bittensor": {"chain_id": chain_id("bittensor"), "rpc": CONFIG["bittensor_rpc"], "native": "TAO",
                            "decimals": 18}}
    for name, c in dep["chains"].items():
        cc = H._chain_config(name)
        chains[name] = {"chain_id": chain_id(name), "rpc": cc["rpc"], "native": cc["native"],
                        "tokens": {sym: {"address": addr, "decimals": H.decimals(name, sym),
                                         "signed": H.signs_for(name, sym)}
                                   for sym, addr in c["tokens"].items()}}
    return 200, {"chains": chains, "hashpayin": dep["hashpayin"], "escrows": {n: H.escrow(dep, n) for n in dep["chains"]},
                 "service_netuid": dep.get("netuid"), "our_netuid": identity.NETUID,
                 "max_usd": CONFIG["limits"]["max_usd"], "fee_bps": CONFIG["escrow"]["fee_bps"],
                 "quote_window_s": CONFIG.get("gateway", {}).get("quote_window_s", 3),
                 "faucet": bool(CONFIG.get("web", {}).get("faucet")), "network": NETWORK["name"],
                 "explorers": CONFIG.get("web", {}).get("explorers", {})}


def orders(_m, _b):
    return http("GET", gateway_url("/orders"))


def order(m, _b):
    return http("GET", gateway_url(f"/orders/{m.group(1)}"))


def post_order(_m, b: dict):
    return http("POST", gateway_url("/orders"), b)


def authorize(m, b: dict):
    return http("POST", gateway_url(f"/orders/{m.group(1)}/authorize"), b)


def release(m, b: dict):
    return http("POST", gateway_url(f"/orders/{m.group(1)}/release"), {"secret": b.get("secret")})


def ss58(m, _b):
    try:
        return 200, {"hex": "0x" + ss58_to_pubkey(m.group(1))[2:]}
    except Exception:
        return 400, {"error": "not a valid ss58 address"}


def miners(_m, _b):
    return 200, _miners


SUBNET_FRESH_S, SUBNET_STALE_S = 60, 600
_subnet_info: dict[int, tuple[float, tuple[int, dict]]] = {}
_subnet_busy: set[int] = set()


def read_subnet(n: int) -> tuple[int, dict]:
    if not storage("SubtensorModule", "NetworksAdded", n.to_bytes(2, "little")):
        out = 404, {"error": f"no subnet {n}"}
    else:
        hk = storage("SubtensorModule", "SubnetOwnerHotkey", n.to_bytes(2, "little")) or bytes(32)
        out = 200, {"netuid": n, "gamma": subnet_gamma_on(n), "owner_hotkey": ss58_encode(hk),
                    "owner_hotkey_hex": "0x" + hk.hex(), "ours": n == identity.NETUID,
                    "risk": subnets.alpha_risk(n)}
    _subnet_info[n] = (time.time(), out)
    return out


def _refresh_subnet(n: int) -> None:
    try:
        read_subnet(n)
    except Exception as e:  # the chain may be busy: keep the last answer
        log(NAME, f"subnet {n} refresh failed: {e}")
    finally:
        _subnet_busy.discard(n)


def subnet(m, _b):
    """A subnet's answer is read from the chain at most once a minute; up to ten minutes old, it is
    answered at once and read again in the background. Orders check the subnet again themselves."""
    n = int(m.group(1))
    t, out = _subnet_info.get(n, (0.0, None))
    age = time.time() - t
    if out is None or age > SUBNET_STALE_S:
        return read_subnet(n)
    if age > SUBNET_FRESH_S and n not in _subnet_busy:
        _subnet_busy.add(n)
        threading.Thread(target=_refresh_subnet, args=(n,), daemon=True).start()
    return out


def subnet_validators(m, _b):
    """The subnet's validators by what their stakers earn, best first: where a buyer's alpha goes."""
    n = int(m.group(1))
    try:
        return 200, {"netuid": n, "validators": validators.validators(n)}
    except Exception as e:
        log(NAME, f"validators of subnet {n}: {e!r}")
        return 503, {"error": "could not read the subnet's validators now", "validators": []}


def _units(text: str, decimals: int) -> int:
    d = Decimal(str(text))
    if d < 0 or d != d.quantize(Decimal(1).scaleb(-decimals)):
        raise ValueError(f"not an amount with at most {decimals} decimals: {text}")
    return int(d.scaleb(decimals))


def estimate(_m, q: dict):
    netuid = int(q["netuid"])
    chain, token = q.get("chain", "base"), q.get("token", "USDC")
    if q.get("kind", "buy") == "buy":
        return 200, estimates.buy(netuid, chain, token, _units(q["amount"], H.decimals(chain, token)), q.get("want", "gamma"))
    return 200, estimates.sell(netuid, q.get("asset", "alpha"), _units(q["amount"], 9), chain, token)


def holdings(m, _b):
    return 200, estimates.holdings(_checksum(m.group(1)))


def _checksum(a: str) -> str:
    from eth_utils import to_checksum_address
    return to_checksum_address(a)


def faucet(_m, b: dict):
    url = CONFIG.get("web", {}).get("faucet")
    if not url:
        return 404, {"error": "no faucet here: this is not a local test stack"}
    return http("POST", url, {"address": _checksum(b["address"])})


def api_index(_m, _b):
    routes = [line.rstrip() for line in __doc__.split("\n") if line.startswith("  ")]
    return 200, {"about": " ".join(__doc__.split("\n\n")[0].split()), "routes": routes, "guide": "/agents.md",
                 "buy_steps": BUY_STEPS, "sell_steps": SELL_STEPS}


# ---------- pages ----------

def icon(name: str) -> str:
    return ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" '
            f'stroke-linejoin="round" aria-hidden="true">{ICONS[name]}</svg>')


def layout(page: str, title: str, description: str, content: str, script: str | None = None, *, origin: str = "",
           path: str = "/", index: bool = True) -> bytes:
    t = (WEB / "layout.html").read_text()
    t = t.replace("{{content}}", content).replace("{{scripts}}", f'<script type="module" src="/assets/{script}.js"></script>'
                                                   if script else "")
    t = re.sub(r"\{\{on:(\w+)\}\}", lambda m: ' class="on" aria-current="page"' if m.group(1) == page else "", t)
    t = re.sub(r"\{\{icon:([\w-]+)\}\}", lambda m: icon(m.group(1)), t)
    logo = (WEB / "assets" / "logo.svg").read_text().strip()
    banner = NETWORK["banner"]
    meta = ('<meta name="robots" content="noindex">' if not index else
            f'<link rel="canonical" href="{html.escape(origin + path)}">' if origin else "")
    return (t.replace("{{logo}}", logo).replace("{{title}}", html.escape(title))
            .replace("{{description}}", html.escape(description)).replace("{{page}}", page)
            .replace("{{banner}}", f'<div class="banner-test" role="note"><span class="b-long">{html.escape(banner)}</span>'
                     f'<span class="b-short">{html.escape(NETWORK["banner_short"])}</span></div>' if banner else "")
            .replace("{{network}}", html.escape(NETWORK["name"])).replace("{{network_where}}", html.escape(NETWORK["where"]))
            .replace("{{origin}}", html.escape(origin)).replace("{{url}}", html.escape(origin + path))
            .replace("{{meta}}", meta).encode())


def page(path: str, origin: str = "") -> bytes:
    name, title, description, script = PAGES[path]
    content = (WEB / "pages" / f"{name}.html").read_text()
    if name == "docs":
        cards = "".join(f'<a class="card feature doc-card" href="/docs/{k}"><div class="ico">{{{{icon:{i}}}}}</div>'
                        f'<h3>{html.escape(t)}</h3><p>{html.escape(d)}</p><span class="link">Read the guide {{{{icon:right}}}}</span></a>'
                        for k, (t, d, i) in DOCS.items())
        content = content.replace("{{doc_cards}}", cards)
    return layout(name, title, description, content, script, origin=origin, path=path)


def service_page(n: int, origin: str = "") -> bytes:
    """One subnet's page in the services directory; services.js fills it from /api/catalog/N."""
    row = next((r for r in _catalog["subnets"] if r["netuid"] == n), None)
    name = row["name"] if row else f"Subnet {n}"
    description = (row or {}).get("description") or f"What subnet {n} sells for Gamma, and how to pay it."
    tagline = (row or {}).get("tagline") or ""
    if tagline:
        description = f"{tagline}. {description}"
    name_html = html.escape(name).replace("{{", "&#123;&#123;")
    description = description.replace("{{", "{ {")
    content = ((WEB / "pages" / "service.html").read_text().replace("{{netuid}}", str(n)).replace("{{name}}", name_html)
               .replace('id="svd-tagline"></p>', f'id="svd-tagline">{html.escape(tagline).replace("{{", "&#123;&#123;")}</p>'))
    return layout("services", f"{name} · Services · nowdus", description, content, "services", origin=origin,
                  path=f"/services/{n}", index=row is not None)


def doc_page(name: str, origin: str = "") -> bytes:
    title, description, _ = DOCS[name]
    body, toc = markdown.render((ROOT / "docs" / f"{name}.md").read_text())
    body = body.replace("{{", "&#123;&#123;")
    nav = "".join(f'<a href="/docs/{k}"{" class=on" if k == name else ""}>{html.escape(t)}</a>' for k, (t, _, _) in DOCS.items())
    links = "".join(f'<a href="#{hid}"{" class=sub" if n == 3 else ""}>{html.escape(t)}</a>' for n, hid, t in toc)
    keys = list(DOCS)
    at = keys.index(name)
    turn = "".join(f'<a class="doc-turn {side}" href="/docs/{k}"><span>{label}</span><b>{html.escape(DOCS[k][0])}</b></a>'
                   for side, label, k in (("prev", "Previous", keys[at - 1] if at else None),
                                          ("next", "Next", keys[at + 1] if at + 1 < len(keys) else None)) if k)
    content = (f'<div class="wrap"><div class="docs"><aside class="docs-nav" aria-label="Guides"><h2 class="side-h">Guides</h2><a href="/docs">Overview</a>{nav}'
               '<h2 class="side-h">Reference</h2><a href="/developers">Developers</a><a href="/api">API index (JSON)</a>'
               f'<a href="/llms.txt">llms.txt</a></aside><div class="docs-main"><div class="doc-tools">'
               f'<nav class="crumbs" aria-label="Breadcrumb"><a href="/docs">Docs</a><span>/</span><span>{html.escape(title)}</span></nav>'
               f'<a class="btn btn-ghost btn-sm" href="/docs/{name}.md">{{{{icon:book}}}}Markdown</a></div>'
               f'<article class="prose">{body}</article><nav class="doc-turns" aria-label="More guides">{turn}</nav></div>'
               f'<aside class="docs-toc" aria-label="On this page"><h2 class="side-h">On this page</h2>{links}</aside></div></div>')
    return layout("docs", f"{title} · nowdus docs", description, content, "docs", origin=origin, path=f"/docs/{name}")


def llms(origin: str, full: bool = False) -> bytes:
    """/llms.txt (llmstxt.org) with absolute links; with full, every guide follows it."""
    text = (WEB / "llms.txt").read_text().replace("{{origin}}", origin)
    text = text.replace("{{netuid}}", str(H.deployment().get("netuid", 2)))
    text = text.replace("{{network_note}}", f"{NETWORK['banner']} " if NETWORK["banner"] else "")
    serving = [r for r in _catalog["subnets"] if r["status"] == "serving"]
    text = text.replace("{{services}}", "".join(
        f"- [{catalog_md.md(r['name'], 60)}, subnet {r['netuid']}]({origin}/services/{r['netuid']}.md): "
        f"{catalog_md.md(r.get('tagline') or r.get('description'), 160)}\n" for r in serving))
    if full:
        text += "".join(f"\n\n---\n\n{(ROOT / 'docs' / f'{n}.md').read_text().strip()}\n" for n in DOCS)
        if _catalog_ready.is_set():
            text += "\n\n---\n\n" + services_md(origin).decode()
    return text.encode()


def not_found(origin: str = "") -> bytes:
    links = (("/trade", "Trade", "Buy Gamma, alpha or TAO, or sell back"), ("/activity", "Activity", "Live orders and recent trades"),
             ("/miners", "Miners", "The leaderboard and how fills earn weight"), ("/docs", "Docs", "Guides for agents, miners and validators"))
    content = ('<section class="page-head" style="padding:88px 0 120px"><div class="wrap"><div>'
               '<span class="pill plain">Error 404</span><h1 style="margin-top:16px">This page is not here</h1>'
               '<p>The link may be old, or the address may have a typo. One of these may be what you were after:</p>'
               '<div class="lost">' + "".join(f'<a class="card" href="{u}"><b>{t}</b><span>{d}</span>{{{{icon:right}}}}</a>'
                                              for u, t, d in links) + '</div>'
               '</div></div></section>')
    return layout("", "Not found · nowdus", "Page not found", content, origin=origin, index=False)


def sitemap(origin: str) -> bytes:
    urls = [*PAGES, *(f"/docs/{n}" for n in DOCS), *(f"/services/{r['netuid']}" for r in _catalog["subnets"])]
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
            + "".join(f"  <url><loc>{html.escape(origin + u)}</loc></url>\n" for u in urls) + "</urlset>\n").encode()


def robots(origin: str) -> bytes:
    return f"User-agent: *\nAllow: /\nDisallow: /api/\nSitemap: {origin}/sitemap.xml\n".encode()


def manifest() -> bytes:
    return json.dumps({
        "name": "nowdus", "short_name": "nowdus", "description": PAGES["/"][2], "start_url": "/trade", "scope": "/",
        "display": "standalone", "background_color": "#ffffff", "theme_color": "#ffffff",
        "icons": [{"src": "/assets/icon-192.png", "sizes": "192x192", "type": "image/png"},
                  {"src": "/assets/icon-512.png", "sizes": "512x512", "type": "image/png"},
                  {"src": "/assets/icon-maskable.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"}],
        "shortcuts": [{"name": "Buy Gamma", "url": "/trade?want=gamma"}, {"name": "Activity", "url": "/activity"}],
    }, indent=1).encode()


SUBNETS_EVERY_S = CONFIG.get("web", {}).get("subnets_every_s", 600)
SUBNETS_FILE = STATE_DIR / "web-subnets.json"
_subnets: dict = {"t": 0.0, "subnets": []}
_subnets_ready = threading.Event()


def read_subnets() -> list[dict]:
    """Every subnet but the root, with its symbol, whether Gamma is on, and whether its alpha is
    safe to lock. Read in a few batched requests: a test chain has hundreds of subnets, and a
    public node rate-limits a client that asks for each one."""
    ids = [n for n in netuids() if n]
    syms = storage_many("SubtensorModule", "TokenSymbol", [n.to_bytes(2, "little") for n in ids])
    gamma = bool(BT.call(GAMMA, "getGammaEnabled()", (), ("bool",)))
    on = BT.call_many([(SUBNET, "getSubnetGammaEnabled(uint16)", (n,), ("bool",)) for n in ids]) if gamma else []
    risks = subnets.alpha_risks(ids)
    rows = []
    for i, n in enumerate(ids):
        raw = syms[i] or b"\0"
        size, at = _compact(raw)
        rows.append({"netuid": n, "symbol": raw[at:at + size].decode("utf-8", "replace"),
                     "gamma": gamma and bool(on[i]), "ours": n == identity.NETUID, "risk": risks[n]})
    return rows


def subnets_loop() -> None:
    """Keeps the subnet list fresh in the background, so no visitor waits for the chain. It starts
    from the list saved on disk and reads the chain again at once, then every SUBNETS_EVERY_S.
    The list only guides the page: the gateway checks each order's subnet when the order is made."""
    try:
        saved = json.loads(SUBNETS_FILE.read_text())
        _subnets["subnets"] = saved["subnets"]
        _subnets_ready.set()
    except (OSError, ValueError, KeyError):
        pass
    while True:
        try:
            rows = read_subnets()
            _subnets.update(t=time.time(), subnets=rows)
            _subnets_ready.set()
            tmp = SUBNETS_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps({"t": _subnets["t"], "subnets": rows}))
            tmp.replace(SUBNETS_FILE)
            time.sleep(SUBNETS_EVERY_S)
        except Exception as e:  # keep the list we have and try again soon
            log(NAME, f"subnet list failed: {e!r}")
            time.sleep(30)


def subnet_list(_m, _b):
    """The list subnets_loop keeps. Only a first start, with no list saved yet, waits for the chain."""
    if not _subnets_ready.wait(timeout=60):
        return 503, {"error": "the subnet list is still loading from the chain: try again in a minute"}
    return 200, {"subnets": _subnets["subnets"], "service_netuid": H.deployment().get("netuid"), "our_netuid": identity.NETUID}


CATALOG = {"name": "Bittensor", "rpc": CONFIG["bittensor_rpc"], "every_s": 900, **CONFIG.get("web", {}).get("catalog", {})}
CATALOG_FILE = STATE_DIR / "web-catalog.json"
LOGOS = STATE_DIR / "logos"  # checked copies of the subnets' logos (catalog.logo)
_catalog: dict = {"t": 0.0, "subnets": []}
_catalog_ready = threading.Event()


def catalog_loop() -> None:
    """Keeps the services directory fresh: from the copy on disk at once, then from the chain and
    the manifests every CATALOG["every_s"]. It may read another chain than the one this site
    trades on (web.catalog.rpc): a testnet site can list the mainnet services."""
    try:
        saved = json.loads(CATALOG_FILE.read_text())
        _catalog.update(t=saved["t"], subnets=[catalog.retag(r) for r in saved["subnets"]])
        _catalog_ready.set()
    except (OSError, ValueError, KeyError):
        pass
    evm = BT if CATALOG["rpc"] == CONFIG["bittensor_rpc"] else Evm(CATALOG["rpc"], base_fee_only=True)
    while True:
        try:
            rows = catalog.read(evm, LOGOS)
            _catalog.update(t=time.time(), subnets=rows)
            _catalog_ready.set()
            tmp = CATALOG_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps({"t": _catalog["t"], "subnets": rows}))
            tmp.replace(CATALOG_FILE)
            time.sleep(CATALOG["every_s"])
        except Exception as e:  # keep the directory we have and try again soon
            log(NAME, f"services directory failed: {e!r}")
            time.sleep(60)


DETAILS_FILE = STATE_DIR / "web-catalog-details.json"
_details: dict[int, dict] = {}  # netuid: catalog.details, for the subnets taking Gamma
COINS = "USDC, USDT, DAI, ETH or BNB on Ethereum, Base, Arbitrum or BNB Chain"


def _read_details(row: dict) -> dict:
    try:
        return catalog.details(row)
    except Exception as e:
        return {"t": time.time(), "error": f"{type(e).__name__}"}


def details_loop() -> None:
    """Keeps what each subnet taking Gamma publishes (catalog.details): from the copy on disk at
    once, then read again when older than catalog.DETAILS_EVERY_S or when its manifest moved."""
    try:
        _details.update({int(k): v for k, v in json.loads(DETAILS_FILE.read_text()).items()})
    except (OSError, ValueError, AttributeError):
        pass
    _catalog_ready.wait()
    while True:
        try:
            now, rows = time.time(), _catalog["subnets"]
            due = [r for r in rows if r["status"] == "serving" and (
                now - _details.get(r["netuid"], {}).get("t", 0) > catalog.DETAILS_EVERY_S
                or _details[r["netuid"]].get("manifest_url") not in [s["manifest"] for s in r["services"]])]
            if due:
                with ThreadPoolExecutor(4) as ex:
                    for r, d in zip(due, ex.map(_read_details, due)):
                        _details[r["netuid"]] = d
                for n in set(_details) - {r["netuid"] for r in rows if r["status"] == "serving"}:
                    _details.pop(n, None)
                tmp = DETAILS_FILE.with_suffix(".tmp")
                tmp.write_text(json.dumps({str(k): v for k, v in _details.items()}))
                tmp.replace(DETAILS_FILE)
        except Exception as e:  # keep what we have and try again at the next pass
            log(NAME, f"services details failed: {e!r}")
        time.sleep(600)


def _md_args() -> tuple:
    return (CATALOG["name"], _catalog["t"], NETWORK["banner"],
            {c["id"]: c["label"] for c in catalog.TAGS["categories"]}, COINS)


def services_md(origin: str) -> bytes | None:
    """/services.md: every subnet in the directory, those taking Gamma first, for language models."""
    if not _catalog_ready.is_set():
        return None
    return catalog_md.index(_catalog["subnets"], _details, origin, *_md_args()).encode()


def service_md(n: int, origin: str) -> bytes | None:
    """/services/N.md: one subnet whole."""
    row = next((r for r in _catalog["subnets"] if r["netuid"] == n), None)
    return row and catalog_md.subnet(row, _details.get(n), origin, *_md_args()).encode()


def catalog_details(m, _b):
    if not _catalog_ready.is_set():
        return 503, {"error": "the services directory is still loading from the chain: try again in a minute"}
    n = int(m.group(1))
    row = next((r for r in _catalog["subnets"] if r["netuid"] == n), None)
    if not row:
        return 404, {"error": f"subnet {n} has no Gamma services listed"}
    return 200, {"source": CATALOG["name"], "t": _catalog["t"], "subnet": row, "details": _details.get(n)}


def catalog_list(_m, _b):
    """The services directory. `tradable` says whether this site trades on the chain it lists."""
    if not _catalog_ready.is_set():
        return 503, {"error": "the services directory is still loading from the chain: try again in a minute"}
    return 200, {"source": CATALOG["name"], "tradable": CATALOG["rpc"] == CONFIG["bittensor_rpc"], "t": _catalog["t"],
                 "categories": catalog.TAGS["categories"], "subnets": _catalog["subnets"]}


def catalog_one(m, _b):
    if not _catalog_ready.is_set():
        return 503, {"error": "the services directory is still loading from the chain: try again in a minute"}
    n = int(m.group(1))
    row = next((r for r in _catalog["subnets"] if r["netuid"] == n), None)
    if not row:
        return 404, {"error": f"subnet {n} has no Gamma services listed"}
    return 200, {"source": CATALOG["name"], "tradable": CATALOG["rpc"] == CONFIG["bittensor_rpc"], "t": _catalog["t"],
                 "categories": catalog.TAGS["categories"], "subnet": row}


_head: dict = {"n": None}


def head_loop() -> None:
    """Bittensor's latest block, read once a block for the header; scoring reads it far less often."""
    while True:
        try:
            _head["n"] = BT.block_number()
        except Exception:  # the node may be busy: keep the last one
            pass
        time.sleep(12)


def stats(_m, _b):
    st, j = http("GET", gateway_url("/orders"))
    live = None
    if st == 200:
        live = sum(1 for o in j.get("orders", []) if o["status"] not in END_STATUSES)
    out = {**_miners.get("stats", {}), "live_orders": live, "t": _miners.get("t")}
    if out.get("epoch") and _head["n"]:
        out["epoch"] = {**out["epoch"], "head": max(_head["n"], out["epoch"]["head"])}
    return 200, out


END_STATUSES = ("settled", "unfilled", "expired", "no_counter_lock", "bad_lock", "bad_counter_lock", "refunded",
                "cancelled", "filled")
_heads: list[tuple[float, int]] = []


def score_loop() -> None:
    """The miners' table: their scores and weights in this epoch so far, which validators set once
    it ends, and in the last epoch, which they set now; and the trades of the last
    `web.trades_blocks` blocks, read again every `web.stats_every_s` (10 times a day)."""
    import scoring
    import validator
    trades_blocks = CONFIG.get("web", {}).get("trades_blocks", 7200)
    try:  # a pass reads a day of four chains and takes minutes: show the last one meanwhile
        _miners.clear()
        _miners.update(json.loads(MINERS_FILE.read_text()))
    except (OSError, ValueError):
        _miners.update(t=0, miners=[], error="not scored yet")

    def rows(lo: int, hi: int) -> dict:
        """The miners' rows for blocks lo-hi, with the weights validators set: each miner's share
        of the scores, times the share of the miners' emission the scores earned (the rest burns)."""
        r = scoring.score(None, bt_from=lo, bt_to=hi)
        total, paid = sum(e["score"] for e in r["weights"].values()), 1.0
        if total > 0:
            emission = validator.miner_emission_usd(hi)
            paid = min(1.0, validator.EMISSION_PER_USD * total / emission) if emission > 0 else 1.0
        return {"window": [lo, hi], "paid_share": paid, "emission_per_scored_usd": validator.EMISSION_PER_USD,
                "miners": sorted(({"name": e["name"], "uid": e.get("uid"), "fills": e["fills"],
                                   "usd": round(e["usd"], 2), "score": e["score"], "weight": e["weight"] * paid}
                                  for e in r["weights"].values()), key=lambda x: -x["weight"])}
    # the day's figures (volume, trades, fill time, the trades list) read a day of four chains: they
    # are read every DAY_EVERY_S, and a restart takes them from the last pass on disk
    day: dict = {}
    if _miners.get("t"):
        day = {"t": _miners.get("day_t", _miners["t"]), "trades": _miners.get("trades", []),
               "stat": {k: v for k, v in _miners.get("stats", {}).items() if k not in ("block_s", "epoch")}}
    while True:
        try:
            head = BT.block_number()
            if time.time() - day.get("t", 0) >= DAY_EVERY_S:
                fills = scoring.score(None, bt_from=max(0, head - trades_blocks), bt_to=head)["fills"]
                imps = [f["improvement_pct"] for f in fills if f.get("improvement_pct") is not None]
                secs = [f["seconds"] for f in fills if f.get("seconds") is not None]
                day = {"t": time.time(),
                       "trades": [{k: f.get(k) for k in ("kind", "lock_kind", "netuid", "chain", "token", "usd", "filler_name",
                                                         "improvement_pct", "seconds", "score", "delivery_block")}
                                  for f in fills[-50:]][::-1],
                       "stat": {"blocks": trades_blocks, "volume_usd": round(sum(f["usd"] for f in fills), 2),
                                "trades": len(fills), "miners": len({f["filler"] for f in fills if f.get("filler_name")}),
                                "improvement_pct": round(statistics.mean(imps), 3) if imps else None,
                                "median_s": statistics.median(secs) if secs else None}}
            last = validator.epoch_window()
            now = (last[1] + 1, head)
            tempo = validator.tempo()
            _heads.append((time.time(), head))
            del _heads[1:-1]
            (t0, h0), (t1, h1) = _heads[0], _heads[-1]
            stat = {**day["stat"], "block_s": round((t1 - t0) / (h1 - h0), 3) if h1 - h0 >= 10 else None,
                    "epoch": {"netuid": identity.NETUID, "start": now[0], "next": now[0] + tempo, "tempo": tempo,
                              "head": head}}
            fresh = dict(t=time.time(), day_t=day["t"], netuid=identity.NETUID, **rows(*now), last=rows(*last),
                         trades=day["trades"], stats=stat)
            _miners.clear()
            _miners.update(fresh)
            tmp = MINERS_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(_miners, default=hx))
            tmp.replace(MINERS_FILE)
        except Exception as e:
            _miners.update(error=f"{type(e).__name__}: {e}")
            log(NAME, f"scoring failed: {e}")
        time.sleep(MINERS_EVERY_S)


# ---------- the buy steps ----------

def _awarded(oid: str, who: str, kind: str = "pay_in") -> dict:
    st, o = http("GET", gateway_url(f"/orders/{oid}"))
    if st != 200:
        raise LookupError("no such order")
    party = "buyer" if kind == "pay_in" else "seller"
    if o["kind"] != kind or o[party].lower() != who.lower():
        raise PermissionError(f"not this {party}'s {'pay-in' if kind == 'pay_in' else 'sale'}")
    if not o.get("award"):
        if o["status"] in ("open", "resting"):
            raise LookupError(f"not awarded yet ({o['status']})")
        raise ValueError(o["status"])
    return o


def _hinted(steps: tuple):
    """Adds "step", and "next" (the step to ask for next; None when done or stopped) to a step's
    answer, and "retry_s" when it is not ready yet."""
    def wrap(fn):
        def run(m, b):
            st, j = fn(m, b)
            if st == 200:
                s = m.group(2)
                j["step"] = s
                if j.get("stop"):
                    j["next"] = None
                elif j.get("ready"):
                    i = steps.index(s)
                    j["next"] = steps[i + 1] if i + 1 < len(steps) else None
                else:
                    j.update(next=s, retry_s=1)
            return st, j
        return run
    return wrap


def _ended(o: dict) -> str | None:
    """Why the order ended, if it has."""
    if o["status"] in END_STATUSES:
        why = next((h.get("reason") for h in reversed(o["history"]) if h.get("reason")), None)
        return f"the order is {o['status']}" + (f": {why}" if why else "")
    return None


def _release_ready(o: dict) -> dict:
    """The release step once the page itself checked the filler's lock: the gateway takes the
    secret only when it too has seen that lock right and final."""
    if o.get("customer_secret"):
        return {"ready": True, "done": True, "why": "already handed over"}
    if o["status"] in ("awarded", "locked"):
        return {"ready": False, "why": "waiting for the gateway to see the filler's lock final"}
    if o["status"] != "counter_locked":
        return {"stop": True, "why": _ended(o) or f"the order is {o['status']}"}
    return {"ready": True, "release": {"post": f"/api/orders/{o['id']}/release"}}


@_hinted(BUY_STEPS)
def buy_step(m, b: dict):
    oid, step = m.group(1), m.group(2)
    buyer = b["buyer"]
    try:
        o = _awarded(oid, buyer)
    except LookupError as e:
        return 200, {"ready": False, "why": str(e)}
    except PermissionError as e:
        return 403, {"error": str(e)}
    except ValueError as e:
        return 200, {"stop": True, "why": f"the order is {e}"}
    dep, a, chain = H.deployment(), o["award"], o["chain"]
    p, legs = H.plan(o), H.legs(dep, o)
    h = b32(o["hashlock"])
    base_id, bt_id = legs["customer"]["id"], legs["counter"]["id"]
    if step == "lock":
        if H.base_lock(dep, base_id, chain)["exists"]:
            return 200, {"ready": True, "txs": [], "why": "already locked"}
        if o["status"] != "awarded":
            return 200, {"stop": True, "why": _ended(o) or f"the order is {o['status']}"}
        risk = subnets.order_risk(o)
        if risk:
            return 200, {"stop": True, "why": risk}
        auth = o.get("authorization")
        if auth:
            if time.time() < auth["valid_before"] + 2 * p["step"]:
                return 200, {"ready": False, "why": "waiting for the filler to send your signed lock"}
            return 200, {"stop": True, "why": "the filler did not send your signed lock; it has lapsed, nothing was taken"}
        deadline = H.base_now(chain) + p["customer_life"]
        if H.signs_for(chain, o["token"]):
            valid_before = H.base_now(chain) + p["sign_s"]
            typed = H.authorization(dep, chain, o["token"], buyer, h, a["payee"], o["amount"], deadline, valid_before)
            m_ = typed["message"]  # big numbers as text: a page's JSON would round them
            typed["message"] = {**m_, **{k: str(m_[k]) for k in ("value", "validAfter", "validBefore")}}
            return 200, {"ready": True, "sign": {"chain": chain, "chainId": hex(chain_id(chain)), "typed": typed,
                                                 "deadline": deadline, "valid_before": valid_before,
                                                 "post": f"/api/orders/{oid}/authorize", "what": "sign the lock"}}
        calls = H.base_lock_calls(dep, o["token"], h, a["payee"], o["amount"], deadline, chain)
        return 200, {"ready": True, "txs": [tx(chain, to, sig, args, value) for to, sig, args, value in calls]}
    if step == "release":
        if o.get("customer_secret"):
            return 200, {"ready": True, "done": True, "why": "already handed over"}
        base = H.base_lock(dep, base_id, chain)
        if not base["exists"]:
            if o.get("authorization") and not _ended(o):
                return 200, {"ready": False, "why": "waiting for the filler to send your signed lock"}
            return 200, {"stop": True, "why": _ended(o) or "your coin is not locked"}
        if H.bt_lock(dep, bt_id)["state"] == "none":
            return 200, ({"stop": True, "why": _ended(o)} if _ended(o) else
                         {"ready": False, "why": "waiting for the filler's lock on Bittensor"})
        err = H.check_bt_lock(dep, bt_id, H.want_bt(o), p["safe"], base["deadline"] + p["margin"])
        if err:
            return 200, {"stop": True, "why": f"the filler's lock is wrong, so your secret stays with you: {err}"}
        if not H.wait_final(dep, "bittensor", bt_id, 0.5):
            return 200, {"ready": False, "why": "waiting for the filler's lock to be final"}
        return 200, _release_ready(o)
    if step == "receive":
        d = H.delivery(dep, bt_id)
        if d:
            return 200, {"ready": True, "done": True, "delivered": d["out"]}
        base = H.base_lock(dep, base_id, chain)
        if base["settled"] and not base["claimed_at"]:
            return 200, {"stop": True, "why": "the filler did not take your coin; it went back to you"}
        if not base["claimed_at"] and H.base_now(chain) > base["deadline"]:
            return 200, {"stop": True, "why": "the filler did not take your coin; it goes back to you (anyone may "
                                              "send the refund)"}
        return 200, {"ready": False, "why": "the filler is completing its lock for you"}
    return 404, {"error": "no such step"}


# ---------- the sell steps: the same checks as hl_client.sell, for a wallet that is also the payout ----------

@_hinted(SELL_STEPS)
def sell_step(m, b: dict):
    oid, step = m.group(1), m.group(2)
    seller = b["seller"]
    try:
        o = _awarded(oid, seller, "cash_out")
    except LookupError as e:
        return 200, {"ready": False, "why": str(e)}
    except PermissionError as e:
        return 403, {"error": str(e)}
    except ValueError as e:
        return 200, {"stop": True, "why": f"the order is {e}"}
    if o["payout"].lower() != seller.lower():
        return 200, {"stop": True, "why": "these steps are for a seller paid at its own address"}
    dep, a, chain = H.deployment(), o["award"], o["chain"]
    p, legs = H.plan(o), H.legs(dep, o)
    h = b32(o["hashlock"])
    bt_id, coin_id = legs["customer"]["id"], legs["counter"]["id"]
    if step == "lock":
        if H.bt_lock(dep, bt_id)["state"] != "none":
            return 200, {"ready": True, "txs": [], "why": "already locked"}
        if o["status"] != "awarded":
            return 200, {"stop": True, "why": _ended(o) or f"the order is {o['status']}"}
        err = subnets.order_risk(o) or H.token_blocked(dep, chain, o["token"], [seller])
        if err:
            return 200, {"stop": True, "why": err}
        hp, to, deadline = dep["hashpayin"], b32(a["deliver_to"]), H.bt_now() + p["customer_life"]
        if o["asset"] == "tao":
            txs = [tx("bittensor", hp, H.LOCK_TAO, (h, 0, to, H.ZERO32, 0, deadline), o["tao"] * WEI_PER_RAO)]
        else:
            txs = [tx("bittensor", STAKING, "approve(address,uint256,uint256)", (hp, o["netuid"], o["alpha"])),
                   tx("bittensor", hp, H.LOCK_ALPHA,
                      (h, o["netuid"], to, H.ZERO32, b32(o["stake_hotkey"]), o["alpha"], 0, deadline))]
        return 200, {"ready": True, "txs": txs}
    if step == "release":
        if o.get("customer_secret"):
            return 200, {"ready": True, "done": True, "why": "already handed over"}
        mine = H.bt_lock(dep, bt_id)
        if mine["state"] == "none":
            return 200, {"stop": True, "why": _ended(o) or "nothing of yours is locked"}
        if not H.base_lock(dep, coin_id, chain)["exists"]:
            return 200, ({"stop": True, "why": _ended(o)} if _ended(o) else
                         {"ready": False, "why": f"waiting for the filler's lock on {chain}"})
        err = H.check_base_lock(dep, coin_id, seller, o["token"], a["amount"], h, p["safe"], chain=chain,
                                min_deadline=mine["deadline"] + p["margin"])
        if err:
            return 200, {"stop": True, "why": f"the filler's lock is wrong, so your secret stays with you: {err}"}
        if not H.wait_final(dep, chain, coin_id, 0.5):
            return 200, {"ready": False, "why": "waiting for the filler's lock to be final"}
        return 200, _release_ready(o)
    if step == "receive":
        lk = H.base_lock(dep, coin_id, chain)
        if lk["claimed_at"]:
            return 200, {"ready": True, "done": True, "amount": a["amount"]}
        mine = H.bt_lock(dep, bt_id)
        if mine["state"] == "refunded" or (mine["state"] == "locked" and H.bt_now() > mine["deadline"]):
            return 200, {"stop": True, "why": "the filler did not take yours; it goes back to you"}
        return 200, {"ready": False, "why": "the filler is paying you"}
    return 404, {"error": "no such step"}


ROUTES = [
    ("GET", r"/api/config", config),
    ("GET", r"/api/orders", orders),
    ("GET", r"/api/orders/(\w+)", order),
    ("POST", r"/api/orders", post_order),
    ("POST", r"/api/orders/(\w+)/authorize", authorize),
    ("POST", r"/api/orders/(\w+)/release", release),
    ("GET", r"/api/ss58/(\w+)", ss58),
    ("GET", r"/api/miners", miners),
    ("GET", r"/api/subnet/(\d+)", subnet),
    ("GET", r"/api/subnet/(\d+)/validators", subnet_validators),
    ("GET", r"/api/subnets", subnet_list),
    ("GET", r"/api/catalog", catalog_list),
    ("GET", r"/api/catalog/(\d+)", catalog_one),
    ("GET", r"/api/catalog/(\d+)/details", catalog_details),
    ("GET", r"/api/stats", stats),
    ("GET", r"/api/estimate", estimate),
    ("GET", r"/api/holdings/(0x[0-9a-fA-F]{40})", holdings),
    ("POST", r"/api/faucet", faucet),
    ("GET", r"/api", api_index),
    ("POST", r"/api/buy/(\w+)/(lock|release|receive)", buy_step),
    ("POST", r"/api/sell/(\w+)/(lock|release|receive)", sell_step),
]


_gz: dict[str, bytes] = {}  # compressed bodies by tag: pages and files repeat


def gzipped(tag: str, data: bytes) -> bytes:
    if tag not in _gz:
        if len(_gz) > 256:
            _gz.clear()
        _gz[tag] = gzip.compress(data, 6, mtime=0)
    return _gz[tag]


class Handler(BaseHTTPRequestHandler):
    def _send(self, status: int, data: bytes, ctype: str, cache: str = "no-cache", csp: str | None = None) -> None:
        # Every answer is checked again before use (no-cache); an unchanged page or file answers 304,
        # with no body, so a page that loads again downloads nothing it already has.
        tag = hashlib.blake2b(data, digest_size=12).hexdigest()
        if (len(data) > 1024 and "gzip" in (self.headers.get("Accept-Encoding") or "")
                and ctype.split(";")[0] in ("text/html", "text/css", "text/javascript", "application/json", "image/svg+xml",
                                            "text/plain", "text/markdown", "application/xml", "application/manifest+json")):
            data, enc, tag = gzipped(tag, data), "gzip", tag + "-gz"
        else:
            enc = None
        tag = f'"{tag}"'
        get = self.command in ("GET", "HEAD")
        if status == 200 and get and tag in (self.headers.get("If-None-Match") or ""):
            self.send_response(304)
            self.send_header("ETag", tag)
            self.send_header("Cache-Control", cache)
            self.end_headers()
            return
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", cache)
        self.send_header("Vary", "Accept-Encoding")
        if enc:
            self.send_header("Content-Encoding", enc)
        if status == 200 and get:
            self.send_header("ETag", tag)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        # A page that asks a wallet to sign must not be framed by another site
        self.send_header("Content-Security-Policy", csp or ("default-src 'self'; connect-src *; style-src 'self' 'unsafe-inline'; "
                                                           "img-src 'self' data:; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"))
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=()")
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass  # the reader left before the answer: nothing to do

    def _do(self, method: str) -> None:
        path, _, query = self.path.partition("?")
        if method == "GET" and path == "/robots.txt":
            return self._send(200, robots(self._origin()), "text/plain; charset=utf-8")
        if method == "GET" and path == "/sitemap.xml":
            return self._send(200, sitemap(self._origin()), "application/xml")
        if method == "GET" and path == "/manifest.webmanifest":
            return self._send(200, manifest(), "application/manifest+json")
        if method == "GET" and path in ("/llms.txt", "/llm.txt", "/llms-full.txt"):
            return self._send(200, llms(self._origin(), full=path == "/llms-full.txt"), "text/plain; charset=utf-8")
        if method == "GET" and path in STATIC:
            f, ctype = STATIC[path]
            return self._send(200, f.read_bytes(), ctype)
        if method == "GET" and not path.startswith("/api"):
            return self._get_site(path.rstrip("/") or "/")
        body = dict(parse_qsl(query))
        if method == "POST":
            n = int(self.headers.get("Content-Length") or 0)
            if not 0 <= n <= MAX_BODY:
                return self._json(413, {"error": "body too large"})
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                body = None
            if not isinstance(body, dict):
                return self._json(400, {"error": "the body must be a JSON object"})
        for m, rx, fn in ROUTES:
            mt = re.fullmatch(rx, path)
            if m == method and mt:
                try:
                    out = fn(mt, body)
                except (KeyError, ValueError, TypeError) as e:
                    out = 400, {"error": f"bad request: {type(e).__name__}: {e}"}
                except Exception as e:
                    log(NAME, f"error on {method} {path}: {e}\n{traceback.format_exc()}")
                    out = 500, {"error": "internal error"}
                return self._json(*out)
        return self._json(404, {"error": "not found"})

    def _get_site(self, path: str) -> None:
        html_type = "text/html; charset=utf-8"
        if path in PAGES:
            return self._send(200, page(path, self._origin()), html_type)
        m = re.fullmatch(r"/logos/(\d{1,5})\.(png|jpg|gif|webp|svg)", path)
        if m and (LOGOS / f"{m.group(1)}.{m.group(2)}").is_file():
            # a subnet's logo, copied and checked by catalog.logo; its address changes with the file.
            # Opened on its own, an SVG still runs nothing: the policy allows no script.
            return self._send(200, (LOGOS / f"{m.group(1)}.{m.group(2)}").read_bytes(), catalog.IMAGE_TYPES[m.group(2)],
                              cache="public, max-age=86400",
                              csp="default-src 'none'; img-src data:; style-src 'unsafe-inline'; sandbox")
        if path == "/services.md":
            body = services_md(self._origin())
            if body is None:
                return self._send(503, b"The services directory is still loading from the chain: try again in a minute.\n", "text/plain; charset=utf-8")
            return self._send(200, body, "text/markdown; charset=utf-8")
        m = re.fullmatch(r"/services/(\d{1,5})\.md", path)
        if m:
            body = service_md(int(m.group(1)), self._origin())
            if body is None:
                return self._send(404, f"Subnet {m.group(1)} is not in the services directory: see /services.md\n".encode(), "text/plain; charset=utf-8")
            return self._send(200, body, "text/markdown; charset=utf-8")
        m = re.fullmatch(r"/services/(\d{1,5})", path)
        if m:
            return self._send(200, service_page(int(m.group(1)), self._origin()), html_type)
        m = re.fullmatch(r"/docs/(\w+)(\.md)?", path)
        if m and m.group(1) in DOCS:
            if m.group(2):
                return self._send(200, (ROOT / "docs" / f"{m.group(1)}.md").read_bytes(), "text/markdown; charset=utf-8")
            return self._send(200, doc_page(m.group(1), self._origin()), html_type)
        if path == "/assets/icons.js":
            return self._send(200, f"export const ICONS = {json.dumps(ICONS)};\n".encode(), ASSET_TYPES["js"])
        m = re.fullmatch(r"/assets/((?:fonts/)?[a-zA-Z0-9_-]+)\.(css|js|svg|json|woff2|txt|png)", path)
        if m and (WEB / "assets" / f"{m.group(1)}.{m.group(2)}").is_file():
            return self._send(200, (WEB / "assets" / f"{m.group(1)}.{m.group(2)}").read_bytes(), ASSET_TYPES[m.group(2)])
        return self._send(404, not_found(self._origin()), html_type)

    def _origin(self) -> str:
        """The site's address for absolute links: web.public_url, else the request's Host."""
        url = CONFIG.get("web", {}).get("public_url")
        if url:
            return url.rstrip("/")
        host = self.headers.get("Host") or ""
        if not HOST_RX.fullmatch(host):
            return ""
        return ("https" if self.headers.get("X-Forwarded-Proto") == "https" else "http") + "://" + host

    def _json(self, status: int, out) -> None:
        self._send(status, json.dumps(out, default=hx).encode(), "application/json")

    def do_GET(self):  # noqa: N802
        self._do("GET")

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True  # the reader left: not an error of ours

    def do_HEAD(self):  # noqa: N802
        self._do("GET")

    def do_POST(self):  # noqa: N802
        self._do("POST")

    def log_message(self, *a):
        pass


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--host", default=CONFIG.get("web", {}).get("host", "127.0.0.1"))
    ap.add_argument("--port", type=int, default=CONFIG.get("web", {}).get("port", 18100))
    a = ap.parse_args()
    threading.Thread(target=score_loop, daemon=True).start()
    threading.Thread(target=subnets_loop, daemon=True).start()
    threading.Thread(target=catalog_loop, daemon=True).start()
    threading.Thread(target=details_loop, daemon=True).start()
    threading.Thread(target=head_loop, daemon=True).start()
    if H.deployment().get("netuid") is not None:  # the subnet the pages open on, read before anyone asks
        threading.Thread(target=_refresh_subnet, args=(H.deployment()["netuid"],), daemon=True).start()
    httpd = ThreadingHTTPServer((a.host, a.port), Handler)
    log(NAME, f"listening on http://{a.host}:{a.port}")
    httpd.serve_forever()


if __name__ == "__main__":
    main()
