"""The services directory as Markdown, for language models and the programs they drive.

/services.md lists the subnets that take Gamma: what each sells, how it is called, where its
prices are, and how to pay it. /services/N.md is one subnet whole: its products, its price files,
its API's operations, its models, its manifest and its own llms.txt.

Every text here comes from a subnet's identity or its service's files, which their owners write.
Short texts are put on one line with Markdown's marks escaped; long ones (price files, manifests,
llms.txt) go in fenced blocks, under a line that says whose they are.
"""
from __future__ import annotations

import json
import re
import time

STATUS = {"serving": "taking Gamma now", "not_accepting": "lists a service, but not Gamma payment",
          "no_manifest": "lists a service whose manifest does not load", "no_service": "lists no service yet"}
JSON_BUDGET = 48 * 1024  # a price file or manifest shown in one page, at most
OPS_SHOWN = 150          # operations listed for one spec


def md(s, n: int = 600) -> str:
    """A text on one line with Markdown's marks escaped, so it reads as written and links nowhere."""
    s = " ".join(str(s or "").split())
    s = s if len(s) <= n else s[:n - 1].rstrip() + "…"
    return re.sub(r"([\\`*_{}\[\]<>#|!])", r"\\\1", s)


def code(s) -> str:
    s = " ".join(str(s or "").split()).replace("`", "'")
    return f"`{s}`" if s else ""


def fence(text: str, lang: str = "") -> str:
    """A fenced block no text inside can close."""
    run = max((len(m) for m in re.findall(r"~{3,}|`{3,}", text)), default=0)
    f = "~" * max(4, run + 1)
    return f"{f}{lang}\n{text.rstrip()}\n{f}"


def dump(x, level: int = 0, flat_at: int = 2) -> str:
    """JSON with its outer two levels laid out and the rest on one line: a price file then reads
    one model or product a line."""
    if level >= flat_at or not isinstance(x, (dict, list)) or not x:
        return json.dumps(x, ensure_ascii=False, separators=(", ", ": "))
    pad = " " * (level + 1)
    if isinstance(x, dict):
        rows = [f"{pad}{json.dumps(k, ensure_ascii=False)}: {dump(v, level + 1, flat_at)}" for k, v in x.items()]
        return "{\n" + ",\n".join(rows) + "\n" + " " * level + "}"
    return "[\n" + ",\n".join(f"{pad}{dump(v, level + 1, flat_at)}" for v in x) + "\n" + " " * level + "]"


def json_block(data, budget: int = JSON_BUDGET) -> str:
    """A JSON value, its lists shortened until it fits the budget."""
    from catalog import trim
    for items in (300, 60, 20, 8):
        text = dump(trim(data, items))
        if len(text) <= budget:
            break
    else:
        text = text[:budget] + "\n… cut here: read the whole file at the address above"
    return fence(text, "json")


def when(t: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(t))


def features(r: dict) -> list[str]:
    return [x for x, on in (("OpenAI-compatible", r.get("openai")), ("Anthropic-compatible", r.get("anthropic")),
                            ("MCP", r.get("mcp")), ("OpenAPI", r.get("openapi")), ("API keys", r.get("keys")),
                            ("x402", r.get("x402"))) if on]


def _svc(r: dict) -> dict | None:
    ok = [s for s in r["services"] if s["ok"]]
    return next((s for s in ok if s["gamma"]), ok[0] if ok else None)


def _cats(r: dict, labels: dict) -> str:
    return ", ".join(labels.get(c, c) for c in r["categories"])


def _pay(r: dict, svc: dict, origin: str, tradable: bool, coins: str) -> list[str]:
    n = r["netuid"]
    sign = ("sign each request with your hotkey (btauth/1), as the service's docs say" if r.get("signature") == "btauth/1"
            else "call the API as the service's docs say")
    lines = [
        f"1. Buy Gamma for subnet {n} with {coins}: on the [trade page]({origin}/trade?mode=buy&want=gamma&netuid={n}), "
        f"or as a program through the step API, the command-line tool or the MCP server ([agents' guide]({origin}/docs/agents.md)): "
        f"an order with `want: \"gamma\"` and `netuid: {n}`. The Gamma lands in your deposit on subnet {n}, under your hotkey.",
        f"2. Spend it at the service's hotkey {code(svc['hotkey'])}: the service credits your hotkey's account with it.",
        f"3. Then {sign}." + (" The service can also make API keys." if r.get("keys") else ""),
    ]
    if not tradable:
        lines.append("\nThis nowdus runs on test networks, where these services do not exist: Gamma bought here is a test "
                     "coin. The directory is read from Bittensor mainnet, so buying for these services opens with mainnet.")
    return lines


def index(rows: list[dict], dets: dict, origin: str, source: str, t: float, tradable: bool, labels: dict, coins: str) -> str:
    serving = [r for r in rows if r["status"] == "serving"]
    rest = [r for r in rows if r["status"] != "serving"]
    out = [
        "# Services paid with Gamma",
        "",
        f"> The Bittensor subnets that sell a service for Gamma now: what each sells, how it is called, where its prices are, "
        f"and how to pay it. {len(serving)} take Gamma now. Read from {source} at {when(t)}; the list is read again every "
        f"15 minutes, and each service's files every few hours.",
        "",
        "To choose one: find what you need below, by category or by subnet, then read that subnet's page for its products, "
        "prices, API operations, models and its own notes for language models. To pay it, buy Gamma for that subnet "
        f"(one order, with {coins}) and call the service signed with your hotkey. Each subnet's page says how.",
        "",
        f"The same as JSON: [{origin}/api/catalog]({origin}/api/catalog), and for one subnet "
        f"`{origin}/api/catalog/N/details`. Gamma is credited at 1 USD each unless a service says otherwise.",
        "",
        "## By category",
        "",
    ]
    for cid, label in labels.items():
        names = [f"[{md(r['name'], 60)}]({origin}/services/{r['netuid']}.md) (SN {r['netuid']})" for r in serving if cid in r["categories"]]
        if names:
            out.append(f"- **{md(label)}**: {', '.join(names)}")
    out += ["", f"## Taking Gamma now ({len(serving)})", ""]
    for r in serving:
        svc, det = _svc(r), dets.get(r["netuid"]) or {}
        out += [f"### {md(r['name'], 60)} · subnet {r['netuid']}", ""]
        if r.get("tagline"):
            out += [f"{md(r['tagline'], 100)}.", ""]
        out.append(md(r.get("description") or r.get("about"), 600))
        out.append("")
        facts = [("Sells", md(_cats(r, labels))), ("Works with", ", ".join(features(r))),
                 ("Website", r.get("website") or ""),
                 ("Models", f"{len(r['models'])}: " + ", ".join(code(m) for m in r["models"][:8]) + (", …" if len(r["models"]) > 8 else "") if r["models"] else ""),
                 ("Prices", " · ".join(p["url"] for p in det.get("pricing") or [] if "data" in p) or (svc["links"].get("pricing") or "")),
                 ("API", " · ".join(f"{md(o.get('title') or 'OpenAPI', 80)} ({o['count']} operations)" for o in det.get("openapi") or [] if "count" in o)),
                 ("MCP", " · ".join(det.get("mcp") or [])),
                 ("Its llms.txt", " · ".join(x["url"] for x in det.get("llms") or [])),
                 ("Everything", f"{origin}/services/{r['netuid']}.md")]
        out += [f"- {k}: {v}" for k, v in facts if v]
        out.append("")
    if rest:
        out += [f"## Not taking Gamma yet ({len(rest)})", "",
                "Gamma is on for these subnets, but no service there takes it now.", ""]
        out += [f"- {md(r['name'], 60)} (SN {r['netuid']}): {STATUS.get(r['status'], r['status'])}"
                + (f". {md(r['tagline'], 100)}" if r.get("tagline") else "") for r in rest]
    return "\n".join(out).rstrip() + "\n"


def subnet(r: dict, det: dict | None, origin: str, source: str, t: float, tradable: bool, labels: dict, coins: str) -> str:
    det = det or {}
    svc = _svc(r)
    n = r["netuid"]
    out = [f"# {md(r['name'], 60)}" + (f": {md(r['tagline'], 100)}" if r.get("tagline") else ""), ""]
    if r.get("description") or r.get("about"):
        out += [f"> {md(r.get('description') or r.get('about'), 600)}", ""]
    out += [f"Subnet {n} on {source}, {STATUS.get(r['status'], r['status'])}. Read at {when(t)}"
            + (f"; the service's files at {when(det['t'])}." if det.get("t") else "."), ""]
    facts = [("Sells", md(_cats(r, labels))), ("Works with", ", ".join(features(r))), ("Website", r.get("website") or ""),
             ("GitHub", r.get("github") or ""),
             ("On chain, the subnet calls itself", md(r["about"], 300) if r.get("about") and r["about"] != r.get("description") else "")]
    if svc:
        facts += [("Service hotkey", code(svc["hotkey"]) + (" (verified: its manifest names the hotkey the chain lists)" if svc.get("verified") else "")),
                  ("Manifest", svc.get("manifest") or "")]
        facts += [(k.title(), u) for k, u in (svc.get("links") or {}).items() if u]
    out += ["## At a glance", ""] + [f"- {k}: {v}" for k, v in facts if v] + [""]
    if not svc:
        out += ["No service on this subnet has a manifest that loads, so there is nothing to buy here yet.", ""]
        return "\n".join(out).rstrip() + "\n"
    if r["status"] == "serving":
        out += ["## How to pay with Gamma", ""] + _pay(r, svc, origin, tradable, coins) + [""]
    eps = svc.get("endpoints") or []
    if eps:
        out += ["## Products", "", "What the service's manifest says it sells:", ""]
        for e in eps:
            kind = {"openapi": "OpenAPI", "http": "HTTP API", "mcp": "MCP server", "docs": "Docs"}.get(e["type"], e["type"] or "API")
            line = f"- **{md(e.get('name') or kind, 80)}** ({kind})"
            if e.get("description"):
                line += f": {md(e['description'], 300).rstrip('.')}."
            if e.get("url"):
                line += f" Address: {e['url']}"
            if e.get("spec") and e["spec"] != e.get("url"):
                line += f" Spec: {e['spec']}"
            out.append(line)
        out.append("")
    prices = det.get("pricing") or []
    if prices or svc["links"].get("pricing"):
        out += ["## Prices", "", "As the service publishes them. nowdus copies them and does not check them: the service's "
                "own file is the authority, and it may change.", ""]
        for p in prices:
            out.append(f"### {p['url']}")
            out.append("")
            if "error" in p:
                out += [f"Could not be read ({md(p['error'], 80)}): open it at the address above.", ""]
                continue
            d = p["data"]
            if isinstance(d, dict):
                said = [(k, v) for k, v in d.items() if isinstance(v, (str, int, float)) and not isinstance(v, bool)]
                out += [f"- {md(k, 60)}: {md(v, 400)}" for k, v in said[:12]]
                if said:
                    out.append("")
            out += [json_block(d), ""]
        if not prices:
            out += [f"See {svc['links']['pricing']}.", ""]
    if r["models"]:
        out += [f"## Models ({len(r['models'])})", "", "As the service lists them:", "",
                ", ".join(code(m) for m in r["models"]), ""]
    specs = det.get("openapi") or []
    if specs or det.get("mcp"):
        out += ["## API", ""]
        for o in specs:
            out.append(f"### {md(o.get('title') or 'OpenAPI', 100)}" + (f" (version {md(o['version'], 40)})" if o.get("version") else ""))
            out.append("")
            out.append(f"Spec: {o['url']}")
            if "error" in o:
                out += ["", f"Could not be read ({md(o['error'], 80)}).", ""]
                continue
            if o.get("servers"):
                out.append(f"Base address: {' · '.join(o['servers'])}")
            if o.get("description"):
                out += ["", md(o["description"], 1000)]
            out += ["", f"{o['count']} operations" + (f", the first {OPS_SHOWN}:" if o["count"] > OPS_SHOWN else ":"), ""]
            out += [f"- {code(op['method'] + ' ' + op['path'])}" + (f" {md(op['summary'], 160)}" if op.get("summary") else "")
                    for op in o["operations"][:OPS_SHOWN]]
            out.append("")
        if det.get("mcp"):
            out += ["### MCP", ""] + [f"- {u}" for u in det["mcp"]] + [""]
    for x in det.get("llms") or []:
        out += ["## Its notes for language models", "",
                f"The service's own llms.txt, from {x['url']}" + (", cut short here" if x.get("cut") else "")
                + ". The service wrote it; nowdus does not check it.", "", fence(x["text"], "markdown"), ""]
    if isinstance(det.get("manifest"), (dict, list)):
        out += ["## Its manifest", "", f"As published at {svc['manifest']}:", "", json_block(det["manifest"]), ""]
    return "\n".join(out).rstrip() + "\n"
