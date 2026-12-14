"""The services directory: the subnets that take Gamma for a service, what each one offers, and
how to pay it.

Everything comes from the chain and from each service's own manifest. The chain says which
subnets have Gamma on (getSubnetGammaEnabled), what each subnet calls itself
(SubtensorModule.SubnetIdentitiesV3), and which hotkeys sell a service there, each with the
address of its manifest (SubtensorModule.Services). The manifest, a JSON file the service
publishes, says what it sells, how to call it and how to pay. A manifest that names the same
hotkey as the chain does is "verified": the chain vouches that the hotkey published it.

Manifests are fetched from addresses anyone with a service hotkey can set, so the reader only
follows https links to public hosts, reads at most MAX_BYTES, and keeps text and https links
only. The page shows it as text, never as markup.

Logos are the addresses in the subnets' identities. The site keeps a checked copy of each
(LOGO_BYTES at most, a PNG, JPEG, GIF, WebP or a script-free SVG), so a visitor's browser asks
only this site, never thirty others.

Categories and taglines are not on chain. A manifest may give its own tagline ("tagline", 70
characters) and categories ("categories": ids from
config/catalog.json); otherwise the directory uses that file's list, made from each subnet's own
description, and a subnet with neither gets none.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from chain import GAMMA, SUBNET, Evm, _compact, ss58_encode, twox128
from common import ROOT

MAX_BYTES = 256 * 1024
MODELS_BYTES = 2 * 1024 * 1024
LOGO_BYTES = 512 * 1024
LOGO_EVERY_S = 86400
IMAGE_TYPES = {"png": "image/png", "jpg": "image/jpeg", "gif": "image/gif", "webp": "image/webp", "svg": "image/svg+xml"}
SVG_BAD = re.compile(rb"<script|javascript:|<foreignobject|<iframe|<embed|<object|<use[^>]+href\s*=\s*([\"']?)(?!#)[^\"'\s>]|\son[a-z]+\s*=", re.I)
TIMEOUT_S = 8
TAGS = json.loads((ROOT / "config" / "catalog.json").read_text())
CATEGORY_IDS = {c["id"] for c in TAGS["categories"]}
IDENTITY_FIELDS = ("name", "github", "contact", "url", "discord", "description", "logo", "additional")
MODEL_CATEGORIES = {"inference", "forecasting"}  # where a "models" list means models one can call
URL_RX = re.compile(r"https://[^\s\"'<>]{1,400}")


# ---------- the chain ----------

def _key(item: bytes, tail: bytes = b"") -> str:
    return "0x" + (twox128(b"SubtensorModule") + twox128(item) + tail).hex()


def _keys(evm: Evm, prefix: str) -> list[str]:
    out, start = [], None
    while True:
        keys = evm.rpc_result("state_getKeysPaged", [prefix, 1000, start]) or []
        out += keys
        if len(keys) < 1000:
            return out
        start = keys[-1]


def _get(evm: Evm, key: str) -> bytes | None:
    r = evm.rpc_result("state_getStorage", [key])
    return None if r is None else bytes.fromhex(r[2:])


def _vec(raw: bytes, at: int) -> tuple[str, int]:
    """A SCALE Vec<u8> at `at`, as text: (text, where the next field starts)."""
    size, used = _compact(raw[at:])
    at += used
    return raw[at:at + size].decode("utf-8", "replace"), at + size


def gamma_subnets(evm: Evm) -> list[int]:
    """The subnets with Gamma on. A public node may refuse JSON-RPC batches, so it falls back to
    one call each, a few at a time."""
    if not evm.call(GAMMA, "getGammaEnabled()", (), ("bool",)):
        return []
    prefix = _key(b"NetworksAdded")
    ids = sorted(int.from_bytes(bytes.fromhex(k[len(prefix):]), "little") for k in _keys(evm, prefix))
    ids = [n for n in ids if n]
    calls = [(SUBNET, "getSubnetGammaEnabled(uint16)", (n,), ("bool",)) for n in ids]
    try:
        on = evm.call_many(calls)
    except Exception:
        with ThreadPoolExecutor(6) as ex:
            on = list(ex.map(lambda c: evm.call(*c), calls))
    return [n for n, v in zip(ids, on) if v]


def identity(evm: Evm, netuid: int) -> dict:
    """What the subnet says about itself on chain (SubnetIdentitiesV3, a Blake2_128Concat map)."""
    k = netuid.to_bytes(2, "little")
    raw = _get(evm, _key(b"SubnetIdentitiesV3", hashlib.blake2b(k, digest_size=16).digest() + k))
    if not raw:
        return {}
    out, at = {}, 0
    for f in IDENTITY_FIELDS:
        out[f], at = _vec(raw, at)
    return out


def services(evm: Evm, netuid: int) -> list[tuple[str, str]]:
    """The subnet's service hotkeys and their manifest addresses (Services: netuid, then a
    Blake2_128Concat hotkey, to a Vec<u8> URL)."""
    out = []
    for k in _keys(evm, _key(b"Services", netuid.to_bytes(2, "little"))):
        raw = _get(evm, k)
        if raw:
            out.append((ss58_encode(bytes.fromhex(k[-64:])), _vec(raw, 0)[0]))
    return out


# ---------- manifests ----------

def _public(host: str) -> bool:
    try:
        addrs = {a[4][0] for a in socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)}
    except OSError:
        return False
    return bool(addrs) and all(ipaddress.ip_address(a.split("%")[0]).is_global for a in addrs)


def _https(url) -> str | None:
    """An https link to a public host, or None."""
    if not isinstance(url, str) or len(url) > 400 or not URL_RX.fullmatch(url):
        return None
    host = urllib.parse.urlsplit(url).hostname
    return url if host and "." in host else None


class _Redirects(urllib.request.HTTPRedirectHandler):
    max_redirections = 3

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        url = _https(newurl)
        if not url or not _public(urllib.parse.urlsplit(url).hostname):
            raise urllib.error.HTTPError(newurl, code, "redirect to a non-public or non-https address", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, url)


_opener = urllib.request.build_opener(_Redirects())


def download(url: str, limit: int, accept: str = "application/json") -> bytes:
    """A file, or raises: https to a public host only, `limit` bytes at most."""
    if not _https(url):
        raise ValueError("not an https address")
    if not _public(urllib.parse.urlsplit(url).hostname):
        raise ValueError("not a public host")
    req = urllib.request.Request(url, headers={"Accept": accept, "User-Agent": "nowdus-directory/1"})
    with _opener.open(req, timeout=TIMEOUT_S) as r:
        body = r.read(limit + 1)
    if len(body) > limit:
        raise ValueError("file too large")
    return body


def fetch(url: str, limit: int = MAX_BYTES):
    """A manifest (or any JSON) from an https address of a public host."""
    body = download(url, limit)
    try:
        return json.loads(body)
    except ValueError:
        raise ValueError("not a JSON manifest") from None


def models(url: str) -> list[str]:
    """The model names a service lists: an OpenAI-style {"data": [...]}, a {"models": [...]} or
    {"models": {name: ...}}, or a bare list; each item a name, or an object with id, model or name."""
    j = fetch(url, MODELS_BYTES)
    items = (j.get("data") if isinstance(j.get("data"), list) else j.get("models")) if isinstance(j, dict) else j
    if isinstance(items, dict):
        items = list(items)
    if not isinstance(items, list):
        return []
    out = []
    for x in items:
        name = x if isinstance(x, str) else next(
            (x[k] for k in ("id", "model", "name") if isinstance(x, dict) and isinstance(x.get(k), str)), None)
        if name and name.strip():
            out.append(_text(name, 80))
    return list(dict.fromkeys(out))[:400]


def image_kind(b: bytes) -> str | None:
    """What an image file is, from its first bytes; an SVG only if it carries no script or link out."""
    if b.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if b.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if b[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if b[:4] == b"RIFF" and b[8:12] == b"WEBP":
        return "webp"
    head = b[:4096].lstrip().lower()
    if (head.startswith(b"<svg") or head.startswith(b"<?xml")) and b"<svg" in head and not SVG_BAD.search(b):
        return "svg"
    return None


def logo(netuid: int, url: str, folder: Path | None) -> str | None:
    """This site's copy of a subnet's logo, as the path the page loads it from (it changes with the
    file, so a browser may keep it). Read again once a day, or when the address changes; a copy
    that fails to download keeps the last good one."""
    if folder is None or not _https(url):
        return None
    folder.mkdir(parents=True, exist_ok=True)
    meta_file = folder / f"{netuid}.json"
    try:
        meta = json.loads(meta_file.read_text())
    except (OSError, ValueError):
        meta = {}
    have = meta.get("url") == url and (folder / f"{netuid}.{meta.get('kind')}").is_file()
    if have and time.time() - meta.get("t", 0) < LOGO_EVERY_S:
        return f"/logos/{netuid}.{meta['kind']}?v={meta['v']}"
    try:
        body = download(url, LOGO_BYTES, "image/*")
        kind = image_kind(body)
    except Exception:
        kind = None
    if not kind:
        return f"/logos/{netuid}.{meta['kind']}?v={meta['v']}" if have else None
    v = hashlib.blake2b(body, digest_size=6).hexdigest()
    tmp = folder / f"{netuid}.{kind}.tmp"
    tmp.write_bytes(body)
    tmp.replace(folder / f"{netuid}.{kind}")
    for old in folder.glob(f"{netuid}.*"):
        if old.suffix[1:] in IMAGE_TYPES and old.suffix[1:] != kind:
            old.unlink()
    meta_file.write_text(json.dumps({"url": url, "kind": kind, "v": v, "t": time.time()}))
    return f"/logos/{netuid}.{kind}?v={v}"


def _text(v, n: int) -> str:
    if not isinstance(v, str):
        return ""
    v = " ".join(v.split())
    return v if len(v) <= n else v[:n - 1].rstrip() + "…"


def read_manifest(netuid: int, hotkey: str, url: str) -> dict:
    """One service, as the page shows it. Any fault leaves `ok` false and says why."""
    out = {"hotkey": hotkey, "manifest": _https(url), "ok": False}
    try:
        m = fetch(url)
    except Exception as e:
        out["error"] = _text(str(e) if isinstance(e, ValueError) else type(e).__name__, 80)
        return out
    if not isinstance(m, dict):
        out["error"] = "not a JSON manifest"
        return out
    pubs = m.get("publishers") if isinstance(m.get("publishers"), list) else []
    svcs = [s for s in (m.get("services") if isinstance(m.get("services"), list) else []) if isinstance(s, dict)]
    pays = [p for p in (m.get("payments") if isinstance(m.get("payments"), list) else []) if isinstance(p, dict)]
    endpoints = []
    for s in svcs[:8]:
        link = _https(s.get("endpoint")) or _https(s.get("openapi")) or _https(s.get("spec"))
        endpoints.append({"type": _text(s.get("type"), 20).lower(), "name": _text(s.get("name"), 60),
                          "description": _text(s.get("description"), 200), "url": link,
                          "spec": _https(s.get("spec")) or _https(s.get("openapi"))})

    def link(k):
        if _https(m.get(k)):
            return m[k]
        return next((s[k] for s in svcs if _https(s.get(k))), None)

    text = " ".join([_text(m.get("description"), 2000)] + [_text(s.get("description"), 400) for s in svcs]).lower()
    gamma = [p for p in pays if p.get("type") == "gamma"]
    cats = [c for c in (m.get("categories") if isinstance(m.get("categories"), list) else []) if c in CATEGORY_IDS]
    models_url = _https(m.get("models")) or next((s["models"] for s in svcs if _https(s.get("models"))), None)
    out.update(
        ok=True, models_url=models_url or link("pricing"), name=_text(m.get("name"), 60), tagline=_text(m.get("tagline"), 70), description=_text(m.get("description"), 600),
        verified=any(isinstance(p, dict) and p.get("netuid") == netuid and p.get("hotkey") == hotkey for p in pubs),
        gamma=bool(gamma), signature=_text(gamma[0].get("signature"), 20) if gamma else "",
        x402=any(p.get("type") == "x402" for p in pays), keys=isinstance(m.get("keys"), dict),
        endpoints=endpoints, categories=cats,
        links={k: link(k) for k in ("docs", "pricing", "terms", "console")},
        interfaces=sorted({e["type"] for e in endpoints if e["type"] in ("openapi", "http", "mcp")}),
        openai="openai" in text, anthropic="anthropic" in text)
    return out


# ---------- the directory ----------

def _status(svcs: list[dict]) -> str:
    if not svcs:
        return "no_service"
    if any(s["ok"] and s["gamma"] for s in svcs):
        return "serving"
    if any(s["ok"] for s in svcs):
        return "not_accepting"
    return "no_manifest"


def _site(url: str | None) -> str | None:
    if url and "://" not in url:
        url = "https://" + url
    return _https(url)


def subnet_entry(evm: Evm, netuid: int, logos: Path | None = None) -> dict:
    ident = identity(evm, netuid)
    svcs = [read_manifest(netuid, hk, url) for hk, url in services(evm, netuid)[:6]]
    ok = [s for s in svcs if s["ok"]]
    main = next((s for s in ok if s["gamma"]), ok[0] if ok else None)
    cats = next((s["categories"] for s in ok if s["categories"]), None) or TAGS["subnets"].get(str(netuid), [])
    names: list[str] = []
    if main and main.get("models_url") and set(cats) & MODEL_CATEGORIES:
        try:
            names = models(main["models_url"])
        except Exception:
            pass
    about = _text(ident.get("description"), 300)
    tagline = ((main or {}).get("tagline") or TAGS.get("taglines", {}).get(str(netuid))
               or (about if len(about) <= 70 else ""))
    return {"netuid": netuid, "name": _text(ident.get("name"), 60) or (main or {}).get("name") or f"Subnet {netuid}",
            "tagline": tagline,
            "service": (main or {}).get("name", ""),
            "about": _text(ident.get("description"), 300),
            "description": (main or {}).get("description") or _text(ident.get("description"), 600),
            "website": _site(ident.get("url")), "github": _site(ident.get("github")),
            "logo": logo(netuid, ident.get("logo"), logos) or TAGS.get("logos", {}).get(str(netuid)), "models": names,
            "status": _status(svcs), "categories": [c for c in cats if c in CATEGORY_IDS],
            "verified": any(s.get("verified") for s in ok),
            "openai": any(s.get("openai") for s in ok), "anthropic": any(s.get("anthropic") for s in ok),
            "mcp": any("mcp" in s.get("interfaces", []) for s in ok),
            "openapi": any(e.get("spec") or e["type"] == "openapi" for s in ok for e in s["endpoints"]),
            "keys": any(s.get("keys") for s in ok), "x402": any(s.get("x402") for s in ok),
            "signature": next((s["signature"] for s in ok if s.get("signature")), ""),
            "services": svcs}


def read(evm: Evm, logos: Path | None = None) -> list[dict]:
    """The whole directory: a few reads per subnet with Gamma on, one fetch per manifest, and its
    logo and model list when due."""
    ids = gamma_subnets(evm)
    with ThreadPoolExecutor(4) as ex:
        return list(ex.map(lambda n: subnet_entry(evm, n, logos), ids))
