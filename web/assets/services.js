// The services directory: the subnets that sell a service for Gamma, filtered like a catalog, and
// one page for each. Every text in it comes from a subnet's manifest or identity, so it is
// escaped, and only https links are followed. Logos are this site's own checked copies.
import { $, $$, api, copy, esc, icon, short } from "/assets/site.js";

const WORKS = [["openai", "OpenAI SDK"], ["anthropic", "Anthropic SDK"], ["mcp", "MCP server"], ["openapi", "OpenAPI spec"]];
const PAY = [["btauth", "Hotkey-signed requests"], ["keys", "API keys"], ["x402", "Also takes x402"]];
const STATUS = {
  serving: ["good", "Taking Gamma"], not_accepting: ["warn", "Not taking Gamma here"],
  no_manifest: ["plain", "No manifest yet"], no_service: ["plain", "No service yet"],
};
const ORDER = { serving: 0, not_accepting: 1, no_manifest: 2, no_service: 3 };
const VERIFIED = "The service's manifest names the hotkey the chain lists for it";
// a picture for each category, so a list can be read at a glance
const CAT_ICON = {
  inference: "chat", compute: "cpu", tee: "shield", sandbox: "terminal", media: "film", search: "search",
  storage: "layers", network: "globe", coding: "code", agents: "bot", forecasting: "trend", training: "activity",
  robotics: "robot", alignment: "scale",
};
const VIEW = "nowdus.services.view";

const https = (u) => (typeof u === "string" && u.startsWith("https://") ? u : null);
const ext = (u, label, cls = "", aria = "") => (https(u)
  ? `<a class="${cls}" href="${esc(u)}" target="_blank" rel="noopener noreferrer nofollow"${aria ? ` aria-label="${esc(aria)}"` : ""}>${label}</a>` : "");
const domain = (u) => { try { return new URL(u).hostname.replace(/^www\./, ""); } catch { return ""; } };
const has = (r, g, v) => (g === "cat" ? r.categories.includes(v)
  : g === "works" ? !!r[v]
  : g === "pay" ? (v === "btauth" ? r.signature === "btauth/1" : !!r[v])
  : g === "only" ? r.status === "serving" : false);

function initials(name) {
  const w = String(name).split(/[^\p{L}\p{N}]+/u).filter(Boolean);
  return (w.length > 1 ? w[0][0] + w[1][0] : (w[0] || "?").slice(0, 2)).toUpperCase();
}

function monogram(r, cls = "svc-av") {
  const h = (r.netuid * 137) % 360;
  return `<span class="${cls}" style="background:hsl(${h} 70% 94%);color:hsl(${h} 55% 30%)" aria-hidden="true">${esc(initials(r.name))}</span>`;
}

function avatar(r, cls = "svc-av") {
  if (!r.logo || !/^\/(logos|assets)\//.test(r.logo)) return monogram(r, cls);
  return `<span class="${cls} has-logo" data-netuid="${r.netuid}" data-name="${esc(r.name)}"><img src="${esc(r.logo)}" alt="" width="64" height="64" loading="lazy" decoding="async"></span>`;
}

// a logo that fails to load gives way to the subnet's initials (error events do not bubble, so
// one listener catches them on the way down)
function logoFallback(root) {
  root.addEventListener("error", (e) => {
    const box = e.target.closest?.(".has-logo");
    if (e.target.tagName !== "IMG" || !box) return;
    box.outerHTML = monogram({ netuid: Number(box.dataset.netuid), name: box.dataset.name }, box.className.replace(" has-logo", ""));
  }, true);
}

const verified = (r) => (r.verified ? `<span class="svc-ver" title="${VERIFIED}">${icon("check")}<span class="sr">Verified</span></span>` : "");
const statusPill = (s) => { const [k, t] = STATUS[s] || STATUS.no_service; return `<span class="pill ${k}">${t}</span>`; };
const catTag = (c) => `<span class="tag cat">${icon(CAT_ICON[c] || "layers")}${esc(label(c))}</span>`;

function features(r) {
  return [r.openai && "OpenAI-compatible", r.anthropic && "Anthropic-compatible", r.mcp && "MCP", r.openapi && "OpenAPI",
    r.keys && "API keys", r.x402 && "x402"].filter(Boolean);
}

function buyButton(r, data, cls = "btn-sm", page = false) {
  if (!data.tradable || r.status !== "serving") return "";
  return `<a class="btn btn-primary ${cls}" href="/trade?mode=buy&want=gamma&netuid=${r.netuid}">Buy Gamma</a>`;
}

const siteLink = (r, cls = "svc-link site") => (r.website
  ? ext(r.website, `${icon("globe")}<span>${esc(domain(r.website))}</span>${icon("external", "ext")}`, cls, `Open ${domain(r.website)} in a new tab`) : "");

function ago(t) {
  const s = Date.now() / 1000 - t;
  return s < 90 ? "just now" : s < 5400 ? `${Math.round(s / 60)} min ago` : `${Math.round(s / 3600)} h ago`;
}

async function load(path, onWait) {
  for (;;) {
    try { return await api.get(path); } catch (e) {
      if (!/loading/.test(e.message || "")) throw e;
      onWait();
      await new Promise((ok) => setTimeout(ok, 10000));
    }
  }
}

// ---------- the directory ----------

const S = { q: "", cat: new Set(), works: new Set(), pay: new Set(), only: new Set(), sort: "serving" };
let data = null;
const label = (id) => data.categories.find((c) => c.id === id)?.label || id;
const words = () => S.q.toLowerCase().split(/\s+/).filter(Boolean);

function readUrl() {
  const p = new URLSearchParams(location.search);
  S.q = p.get("q") || "";
  for (const g of ["cat", "works", "pay", "only"]) S[g] = new Set((p.get(g) || "").split(",").filter(Boolean));
  S.sort = ["serving", "netuid", "name"].includes(p.get("sort")) ? p.get("sort") : "serving";
}

function writeUrl() {
  const p = new URLSearchParams();
  if (S.q) p.set("q", S.q);
  for (const g of ["cat", "works", "pay", "only"]) if (S[g].size) p.set(g, [...S[g]].join(","));
  if (S.sort !== "serving") p.set("sort", S.sort);
  const q = p.toString();
  history.replaceState(null, "", q ? `?${q}` : location.pathname);
}

// the models a search names: a subnet found by its models says which ones
const modelHits = (r) => (words().length ? r.models.filter((m) => words().some((w) => m.toLowerCase().includes(w))) : []);

function matchQ(r) {
  const ws = words();
  if (!ws.length) return true;
  const hay = `${r.name} ${r.tagline} ${r.service} ${r.description} ${r.about} ${domain(r.website || "")} sn${r.netuid} sn ${r.netuid} `
    + `${r.categories.map(label).join(" ")} ${features(r).join(" ")} ${r.models.join(" ")}`.toLowerCase();
  return ws.every((w) => hay.includes(w) || String(r.netuid) === w);
}

// a row passes every group but `skip`; counts in a group are made that way, so each option says
// how many it would show with the other filters as they are
function passes(r, skip = null) {
  if (!matchQ(r)) return false;
  if (skip !== "cat" && S.cat.size && ![...S.cat].some((c) => r.categories.includes(c))) return false;
  for (const g of ["works", "pay", "only"]) if (g !== skip && ![...S[g]].every((v) => has(r, g, v))) return false;
  return true;
}

function sorted(rows) {
  const by = {
    serving: (a, b) => ORDER[a.status] - ORDER[b.status] || a.netuid - b.netuid,
    netuid: (a, b) => a.netuid - b.netuid,
    name: (a, b) => a.name.localeCompare(b.name, undefined, { sensitivity: "base" }),
  }[S.sort];
  return rows.slice().sort(by);
}

function option(g, v, text, n, ico = "") {
  const on = S[g].has(v);
  return `<label class="f-opt${!n && !on ? " none" : ""}"><input type="checkbox" data-g="${g}" value="${esc(v)}"${on ? " checked" : ""}>
    <span>${ico ? icon(ico, "f-ico") : ""}${esc(text)}</span><span class="n">${n}</span></label>`;
}

function renderSide() {
  const count = (g, v) => data.subnets.filter((r) => passes(r, g) && has(r, g, v)).length;
  const group = (title, g, opts) => `<div class="f-group"><h2 class="side-h">${title}</h2>${opts.map(([v, t, i]) => option(g, v, t, count(g, v), i)).join("")}</div>`;
  const any = ["cat", "works", "pay", "only"].some((g) => S[g].size) || S.q;
  $("#svc-groups").innerHTML =
    group("Availability", "only", [["serving", "Taking Gamma now"]])
    + group("Category", "cat", data.categories.map((c) => [c.id, c.label, CAT_ICON[c.id]]))
    + group("Works with", "works", WORKS)
    + group("Paying", "pay", PAY)
    + (any ? `<button class="f-reset" type="button" data-reset>Clear all filters</button>` : "");
  $("#svc-quick").innerHTML = `<button type="button" data-quick=""${S.cat.size ? "" : ' class="on"'}>All</button>`
    + data.categories.filter((c) => data.subnets.some((r) => r.categories.includes(c.id)))
      .map((c) => `<button type="button" data-quick="${c.id}"${S.cat.has(c.id) ? ' class="on"' : ""}>${icon(CAT_ICON[c.id] || "layers")}${esc(c.label)}</button>`).join("");
  const n = ["cat", "works", "pay", "only"].reduce((s, g) => s + S[g].size, 0);
  $("#svc-fcount").hidden = !n;
  $("#svc-fcount").textContent = n;
}

function renderActive() {
  const chips = [];
  const name = { works: Object.fromEntries(WORKS), pay: Object.fromEntries(PAY), only: { serving: "Taking Gamma now" } };
  for (const g of ["only", "cat", "works", "pay"]) {
    for (const v of S[g]) chips.push(`<button type="button" class="f-chip" data-g="${g}" data-v="${esc(v)}" aria-label="Remove filter ${esc(g === "cat" ? label(v) : name[g][v])}">${esc(g === "cat" ? label(v) : name[g][v])}${icon("x")}</button>`);
  }
  $("#svc-active").innerHTML = chips.length ? chips.join("") + `<button type="button" class="f-clear" data-reset>Clear all</button>` : "";
}

// one grey line of facts: what it is, how many models, which SDKs it takes; the rest is on its page
function line(r) {
  const cats = r.categories.map(label);
  const sdk = [r.openai && "OpenAI SDK", r.anthropic && "Anthropic SDK", r.mcp && "MCP"].filter(Boolean);
  const bits = [
    r.status === "serving" ? "" : `<span class="svc-state${r.status === "not_accepting" ? " warn" : ""}">${esc((STATUS[r.status] || STATUS.no_service)[1])}</span>`,
    cats.length ? `${icon(CAT_ICON[r.categories[0]] || "layers")}${esc(cats.join(", "))}` : "",
    r.models.length ? `${r.models.length} ${r.models.length === 1 ? "model" : "models"}` : "",
    sdk.join(", "),
  ].filter(Boolean);
  return bits.length ? `<p class="svc-line">${bits.join('<span class="sep" aria-hidden="true"> · </span>')}</p>` : "";
}

function card(r) {
  const hits = modelHits(r);
  const hit = hits.length ? `<div class="svc-hit">${icon("search")}<span>${hits.slice(0, 3).map((m) => `<code>${esc(m)}</code>`).join(" ")}${hits.length > 3 ? ` and ${hits.length - 3} more` : ""}</span></div>` : "";
  const act = buyButton(r, data) + siteLink(r);
  return `<article class="svc-card${r.status === "serving" ? "" : " off"}"><div class="svc-in">
    ${avatar(r)}
    <div class="svc-body">
      <div class="svc-title"><a href="/services/${r.netuid}">${esc(r.name)}</a><span class="svc-sn">SN ${r.netuid}</span>${verified(r)}</div>
      <div class="svc-tagline">${esc(r.tagline || r.about || "No description yet")}</div>
      ${line(r)}
      ${hit}
    </div>
    ${act ? `<div class="svc-act">${act}</div>` : ""}
  </div></article>`;
}

function render() {
  renderSide();
  renderActive();
  const rows = sorted(data.subnets.filter((r) => passes(r)));
  const serving = rows.filter((r) => r.status === "serving").length;
  $("#svc-count").textContent = `${rows.length} ${rows.length === 1 ? "subnet" : "subnets"}${rows.length ? `, ${serving} taking Gamma now` : ""}`;
  // sorted by availability, the subnets not taking Gamma yet sit under their own heading
  const first = S.sort === "serving" ? rows.findIndex((r) => r.status !== "serving") : -1;
  const head = first > 0 ? `<h2 class="svc-group">Not taking Gamma yet<span>${rows.length - first}</span></h2>` : "";
  $("#svc-list").innerHTML = rows.length ? rows.map((r, i) => (i === first ? head : "") + card(r)).join("")
    : `<div class="empty">${icon("search")}<div>Nothing matches these filters.</div><button class="btn btn-secondary btn-sm" type="button" data-reset style="margin-top:14px">Clear all filters</button></div>`;
  $("#svc-apply").textContent = `Show ${rows.length} ${rows.length === 1 ? "result" : "results"}`;
  writeUrl();
}

function reset() {
  S.q = "";
  $("#svc-q").value = "";
  for (const g of ["cat", "works", "pay", "only"]) S[g].clear();
  render();
}

function sheet(open) {
  $("#svc-side").classList.toggle("open", open);
  $("#svc-scrim").hidden = !open;
  $("#svc-filters").setAttribute("aria-expanded", String(open));
  document.documentElement.classList.toggle("locked", open);
  if (open) $("#svc-side").focus({ preventScroll: true });
  else if (document.activeElement && $("#svc-side").contains(document.activeElement)) $("#svc-filters").focus({ preventScroll: true });
}

function setView(v) {
  const grid = v === "grid";
  $("#svc-list").classList.toggle("grid", grid);
  for (const b of $$("[data-view]")) b.setAttribute("aria-pressed", String(b.dataset.view === v));
  try { localStorage.setItem(VIEW, v); } catch { /* private mode */ }
}

async function directory() {
  readUrl();
  $("#svc-q").value = S.q;
  $("#svc-sort").value = S.sort;
  let saved = "list";
  try { saved = localStorage.getItem(VIEW) || "list"; } catch { /* private mode */ }
  setView(saved);
  logoFallback($("#svc-list"));
  data = await load("/api/catalog", () => { $("#svc-count").textContent = "The directory is loading from the chain. The first read takes about two minutes…"; });
  $("#svc-source").textContent = `From ${data.source} · read ${ago(data.t)}${data.tradable ? "" : " · Buy opens on mainnet"}`;
  if (!data.tradable) $("#svc-source").title = "This site trades on a test network, where these subnets do not exist, so Buy is off here.";
  render();

  let typing;
  $("#svc-q").addEventListener("input", () => { clearTimeout(typing); typing = setTimeout(() => { S.q = $("#svc-q").value.trim(); render(); }, 120); });
  $("#svc-sort").addEventListener("change", () => { S.sort = $("#svc-sort").value; render(); });
  $("#svc-groups").addEventListener("change", (e) => {
    const x = e.target.closest("input[data-g]");
    if (!x) return;
    S[x.dataset.g][x.checked ? "add" : "delete"](x.value);
    render();
  });
  document.addEventListener("click", (e) => {
    if (e.target.closest("[data-reset]")) return reset();
    const v = e.target.closest("[data-view]");
    if (v) return setView(v.dataset.view);
    const chip = e.target.closest(".f-chip");
    if (chip) { S[chip.dataset.g].delete(chip.dataset.v); return render(); }
    const q = e.target.closest("[data-quick]");
    if (q) {
      S.cat.clear();
      if (q.dataset.quick) S.cat.add(q.dataset.quick);
      render();
      $(`[data-quick="${q.dataset.quick}"]`)?.scrollIntoView?.({ inline: "nearest", block: "nearest" });
    }
  });
  $("#svc-filters").addEventListener("click", () => sheet(true));
  $("#svc-side-close").addEventListener("click", () => sheet(false));
  $("#svc-apply").addEventListener("click", () => sheet(false));
  $("#svc-reset2").addEventListener("click", reset);
  $("#svc-scrim").addEventListener("click", () => sheet(false));
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && $("#svc-side").classList.contains("open")) sheet(false);
    // "/" jumps to the search, as on most catalogs, unless one is typing somewhere already
    if (e.key === "/" && !e.ctrlKey && !e.metaKey && !e.altKey && !e.target.closest("input, textarea, select, [contenteditable]")) {
      e.preventDefault();
      $("#svc-q").focus();
    }
  });
  matchMedia("(min-width: 901px)").addEventListener("change", (m) => { if (m.matches) sheet(false); });
}

// ---------- one subnet ----------

function endpoint(e) {
  const kind = { openapi: "OpenAPI", http: "HTTP", mcp: "MCP", docs: "Docs" }[e.type] || e.type.toUpperCase() || "API";
  return `<div class="ep">
    <div class="ep-top"><span class="method">${esc(kind)}</span><b>${esc(e.name || (e.type === "mcp" ? "MCP server" : "API"))}</b></div>
    ${e.description ? `<p class="mute">${esc(e.description)}</p>` : ""}
    ${https(e.url) ? `<div class="ep-url"><code>${esc(e.url)}</code><button class="icon-btn" type="button" data-copy="${esc(e.url)}" aria-label="Copy address">${icon("copy")}</button>${ext(e.url, icon("external"), "icon-btn", "Open in a new tab")}</div>` : ""}
    ${https(e.spec) && e.spec !== e.url ? `<div class="ep-url">${ext(e.spec, `${icon("code")}OpenAPI spec`, "link")}</div>` : ""}
  </div>`;
}

function steps(r, d) {
  const s = r.services.find((x) => x.ok && x.gamma) || r.services[0];
  const docs = r.services.find((x) => x.links?.docs)?.links.docs;
  const sign = r.signature === "btauth/1" ? "Sign each request with your hotkey (btauth/1)" : "Call the API as the service's docs say";
  return `<ol class="svc-steps">
    <li><b>Buy Gamma for subnet ${r.netuid}</b><span>${d.tradable ? `<a class="link" href="/trade?mode=buy&want=gamma&netuid=${r.netuid}">Here</a>` : "Here"}, with USDC, USDT, DAI, ETH or BNB. It lands in your deposit on subnet ${r.netuid}, under your hotkey.</span></li>
    <li><b>Spend it at the service's hotkey</b><span><span class="hk"><code>${esc(short(s.hotkey, 6))}</code><button class="icon-btn" type="button" data-copy="${esc(s.hotkey)}" aria-label="Copy the service hotkey">${icon("copy")}</button></span> The service credits your hotkey's account with it.</span></li>
    <li><b>${sign}</b><span>${r.keys ? "You can also make API keys by API. " : ""}${docs ? ext(docs, "Read the service's docs", "link") : "The service's manifest lists its API below."}</span></li>
  </ol>`;
}

function modelList(r) {
  if (!r.models.length) return "";
  const pricing = r.services.find((s) => s.links?.pricing)?.links.pricing;
  const chips = r.models.map((m) => `<li><code>${esc(m)}</code></li>`).join("");
  return `<div class="svd-sec"><div class="svd-sec-head"><h2>Models <span class="mute">${r.models.length}</span></h2>${pricing ? ext(pricing, `Prices${icon("external")}`, "link") : ""}</div>
    ${r.models.length > 12 ? `<label class="search"><span class="sr">Filter models</span>${icon("search")}<input class="input" id="svd-mq" type="search" placeholder="Filter ${r.models.length} models" autocomplete="off" spellcheck="false"></label>` : ""}
    <ul class="models${r.models.length > 24 ? " folded" : ""}" id="svd-models">${chips}</ul>
    ${r.models.length > 24 ? `<button class="btn btn-ghost btn-sm" type="button" id="svd-mall">Show all ${r.models.length}</button>` : ""}
    <p class="mute small">As the service lists them; read its prices before you buy.</p></div>`;
}

function facts(r) {
  const row = (k, v) => (v ? `<div class="fact"><dt>${k}</dt><dd>${v}</dd></div>` : "");
  const links = new Map();
  for (const s of r.services) for (const [k, u] of Object.entries(s.links || {})) if (https(u) && !links.has(k)) links.set(k, u);
  const names = { docs: "Docs", pricing: "Pricing", terms: "Terms", console: "Console" };
  const linkList = [...links].map(([k, u]) => ext(u, `${esc(names[k] || k)}${icon("external")}`, "fact-link"))
    .concat(r.github ? [ext(r.github, `GitHub${icon("external")}`, "fact-link")] : []).join("");
  const hks = r.services.map((s) => `<span class="hk"><code>${esc(short(s.hotkey, 6))}</code><button class="icon-btn" type="button" data-copy="${esc(s.hotkey)}" aria-label="Copy hotkey">${icon("copy")}</button>${s.verified ? `<span class="svc-ver" title="${VERIFIED}">${icon("check")}</span>` : ""}</span>`).join("");
  const manifests = r.services.map((s) => ext(s.manifest, `Manifest${icon("external")}`, "fact-link")).join("");
  return `<div class="card card-pad facts"><dl>
    ${row("Website", r.website ? ext(r.website, `${esc(domain(r.website))}${icon("external")}`, "fact-link") : "")}
    ${row("Subnet", `SN ${r.netuid}`)}
    ${row("Status", statusPill(r.status))}
    ${row("Category", r.categories.map(catTag).join(" "))}
    ${row("Works with", features(r).map((f) => `<span class="tag">${esc(f)}</span>`).join(" "))}
    ${row("Payment", r.signature ? `Gamma, ${esc(r.signature)}${r.x402 ? ", x402" : ""}` : r.x402 ? "x402" : "")}
    ${row(r.services.length > 1 ? "Service hotkeys" : "Service hotkey", hks)}
    ${row("Links", linkList + manifests)}
  </dl></div>`;
}

async function subnet() {
  const n = Number($("#svd").dataset.netuid);
  let d;
  try {
    d = await load(`/api/catalog/${n}`, () => { $("#svd-sub").textContent = "The directory is loading from the chain…"; });
  } catch {
    $("#svd-av").remove();
    $("#svd-sub").innerHTML = `<span class="mute">Subnet ${n} lists no Gamma services.</span>`;
    $("#svd-main").innerHTML = `<div class="empty">${icon("search")}<div>Nothing is listed for subnet ${n}.</div><a class="btn btn-secondary btn-sm" href="/services" style="margin-top:14px">All services</a></div>`;
    return;
  }
  data = d;
  const r = d.subnet;
  logoFallback($("#svd"));
  $("#svd-av").outerHTML = avatar(r, "svc-av svd-av");
  $("#svd-name").textContent = r.name;
  $("#svd-tagline").textContent = r.tagline || "";
  $("#svd-sub").innerHTML = `<span class="svc-sn">SN ${r.netuid}</span>${statusPill(r.status)}${r.verified ? `<span class="pill info plain" title="${VERIFIED}">${icon("check")}Verified publisher</span>` : ""}${r.categories.map(catTag).join("")}`;
  $("#svd-cta").innerHTML = buyButton(r, d, "", true)
    + (r.website ? ext(r.website, `Open ${esc(domain(r.website))}${icon("external")}`, `btn ${d.tradable && r.status === "serving" ? "btn-secondary" : "btn-primary"}`) : "");
  const ok = r.services.filter((s) => s.ok);
  const eps = ok.flatMap((s) => s.endpoints || []);
  const warn = r.status === "not_accepting"
    ? `<div class="notice">${icon("alert")}<div>This service's manifest lists no Gamma payment. Read its own words before you send it anything.</div></div>` : "";
  const none = r.status === "no_service" ? "This subnet has Gamma on, but no service has published a manifest yet."
    : r.status === "no_manifest" ? "This subnet lists a service, but its address does not serve a manifest yet." : "";
  $("#svd-main").innerHTML = `
    <div class="svd-sec">
      ${warn}
      <p class="svd-lede">${esc(r.description || r.about || none)}</p>
      ${r.about && r.about !== r.description && r.about !== r.tagline ? `<p class="svd-about"><span class="mute">On chain, the subnet describes itself as:</span> ${esc(r.about)}</p>` : ""}
      ${none && (r.description || r.about) ? `<p class="mute">${none}</p>` : ""}
    </div>
    ${r.status === "serving" ? `<div class="svd-sec"><h2>Pay with Gamma</h2>${steps(r, d)}</div>` : ""}
    ${modelList(r)}
    ${eps.length ? `<div class="svd-sec"><h2>What you can call</h2>${eps.map(endpoint).join("")}</div>` : ""}
    ${!d.tradable ? `<div class="notice info">${icon("info")}<div>Read live from ${esc(d.source)}. This site trades on a test network, where this subnet does not exist, so Buy is off here.</div></div>` : ""}`;
  $("#svd-side").innerHTML = facts(r);
  if (r.status === "serving" && d.tradable) {
    $("#svd-bar").innerHTML = `<div><b>${esc(r.name)}</b><span class="mute">SN ${r.netuid}</span></div>${buyButton(r, d, "", true)}`;
    $("#svd-bar").hidden = false;
  }
  $("#svd-mq")?.addEventListener("input", (e) => {
    const q = e.target.value.trim().toLowerCase();
    $("#svd-models").classList.toggle("folded", !q && !$("#svd-models").dataset.all);
    for (const li of $$("#svd-models li")) li.hidden = !!q && !li.textContent.toLowerCase().includes(q);
  });
  $("#svd-mall")?.addEventListener("click", (e) => {
    $("#svd-models").classList.remove("folded");
    $("#svd-models").dataset.all = "1";
    e.currentTarget.remove();
  });
  document.addEventListener("click", (e) => {
    const c = e.target.closest("[data-copy]");
    if (c) copy(c.dataset.copy, "Copied");
  });
}

if ($("#svd")) subnet(); else directory();
