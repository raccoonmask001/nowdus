// The home page: an editable live quote, live figures, the route picture and the coins matrix.
import { $, $$, api, chainBadge, chainName, config, duration, esc, num, stats, tok, tokenName, usd } from "/assets/site.js";

const NAME = { gamma: "Gamma", alpha: "Alpha", tao: "TAO" };
const SYMBOL = { gamma: "gamma", alpha: "alpha", tao: "TAO" };
const badge = (inner, label) => `${inner}<span>${esc(label)}</span>`;
let netuid = 2, want = "gamma", seq = 0;

function amountText() { return $("#q-pay").value.replace(",", ".").trim(); }

async function quote(cfg) {
  const amount = amountText();
  const mine = ++seq;
  $("#q-go").href = `/trade?want=${want}&netuid=${netuid}${Number(amount) > 0 ? `&amount=${encodeURIComponent(amount)}` : ""}`;
  $("#q-go").textContent = `Buy ${NAME[want]}`;
  if (!(Number(amount) > 0)) { $("#q-get").textContent = "0"; $("#q-rate").textContent = "—"; return; }
  if (cfg.max_usd && Number(amount) > cfg.max_usd) {
    $("#q-get").textContent = "—";
    $("#q-rate").innerHTML = `<span class="warn">Up to ${usd(cfg.max_usd)} a trade for now</span>`;
    return;
  }
  $("#q-get").classList.add("loading");
  try {
    const e = await api.get(`/api/estimate?kind=buy&netuid=${netuid}&chain=base&token=USDC&amount=${encodeURIComponent(amount)}&want=${want}`);
    if (mine !== seq) return;
    const got = e.pool_out * (1 - cfg.fee_bps / 10000);
    $("#q-get").textContent = num(got, 4);
    $("#q-rate").textContent = `1 ${NAME[want]} ≈ ${num(Number(amount) / got, 4)} USDC`;
    $("#r-bt-amt").textContent = `${num(got, 2)} ${NAME[want]}`;
    $(".slip-amt span").textContent = `${Number(amount).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })} USDC`;
  } catch {
    if (mine === seq) { $("#q-get").textContent = "—"; $("#q-rate").textContent = "No price right now"; }
  } finally {
    if (mine === seq) $("#q-get").classList.remove("loading");
  }
}

function choose(w, cfg) {
  want = w;
  for (const b of $$("#q-want button")) {
    const on = b.dataset.want === w;
    b.classList.toggle("on", on);
    b.setAttribute("aria-selected", String(on));
  }
  $("#q-get-tok").innerHTML = badge(tok(SYMBOL[w]), NAME[w]);
  $("#q-subnet").textContent = w === "tao" ? "Bittensor, any coldkey" : `Bittensor, subnet ${netuid}`;
  quote(cfg);
}

$("#hero-from").innerHTML = ["ethereum", "base", "arbitrum", "bsc"].map((c) => chainBadge(c)).join("");
$("#hero-to").innerHTML = chainBadge("bittensor");

function setup(cfg) {
  netuid = cfg.service_netuid ?? 2;
  $("#q-pay-tok").innerHTML = badge(tok("USDC", "base"), "USDC");
  $("#q-fee").textContent = `${+(cfg.fee_bps / 100).toFixed(2)}%`;
  $("#r-coin-chain").innerHTML = `${chainBadge("base", "tok-sm")}Base`;
  $("#r-bt-chain").innerHTML = `${chainBadge("bittensor", "tok-sm")}Bittensor`;
  let t;
  $("#q-pay").addEventListener("input", () => { clearTimeout(t); t = setTimeout(() => quote(cfg), 300); });
  $("#q-want").addEventListener("click", (e) => {
    const b = e.target.closest("button[data-want]");
    if (!b || b.disabled) return;
    choose(b.dataset.want, cfg);
  });
  choose(want, cfg);
  matrix(cfg);
  // Gamma may be off on this subnet: then offer alpha first. The quote does not wait for this.
  api.get(`/api/subnet/${netuid}`).then((sn) => {
    if (sn.gamma) return;
    const g = $('#q-want button[data-want="gamma"]');
    g.disabled = true;
    g.title = `Gamma is off on subnet ${netuid}`;
    if (want === "gamma") choose("alpha", cfg);
  }).catch(() => { /* keep Gamma */ });
}

function matrix(cfg) {
  const outside = Object.keys(cfg.chains).filter((c) => c !== "bittensor");
  const col = (c) => `<div><div class="m-head">${chainBadge(c, "")}${esc(chainName(c))}</div>${Object.keys(cfg.chains[c].tokens).map((t) =>
    `<div class="m-item">${tok(t, null, "tok-sm")}<span>${esc(t)}</span><span class="sub">${esc(tokenName(t))}</span></div>`).join("")}</div>`;
  const bt = [["TAO", "TAO", "to any coldkey"], ["alpha", "Alpha", "staked on a hotkey"], ["gamma", "Gamma", "where a subnet has it on"]];
  $("#matrix").innerHTML = outside.map(col).join("") + `<div class="bt"><div class="m-head">${chainBadge("bittensor", "")}Bittensor</div>${bt.map(([k, n, d]) =>
    `<div class="m-item">${tok(k, null, "tok-sm")}<span>${n}</span><span class="sub">${d}</span></div>`).join("")}</div>`;
}

async function figures() {
  const s = await stats(true);
  if (!s) return;
  $("#s-live").textContent = s.live_orders ?? "—";
  if (!s.t) {  // the service is still counting after a start: keep the placeholders, and say why
    $("#s-volume-sub").textContent = "reading the chains…";
    return;
  }
  const hours = s.blocks && s.epoch ? s.blocks * (s.block_s || 12) / 3600 : null;
  $("#s-volume").textContent = usd(s.volume_usd, true);
  $("#s-volume-sub").textContent = hours ? `last ${hours >= 20 ? `${Math.round(hours / 24) || 1} day${Math.round(hours / 24) > 1 ? "s" : ""}` : `${Math.round(hours)} h`}` : "recently";
  $("#s-trades").textContent = num(s.trades);
  $("#s-miners").textContent = num(s.miners);
  $("#s-speed").textContent = s.median_s == null ? "—" : duration(s.median_s);
}

config().then(setup);
figures();
setInterval(() => { if (!document.hidden) figures(); }, 15000);

// A link to one of the questions opens its answer.
function openAnswer() { const d = location.hash && document.getElementById(location.hash.slice(1)); if (d?.tagName === "DETAILS") d.open = true; }
$(".safe-more")?.addEventListener("click", () => { $("#if-wrong").open = true; });
addEventListener("hashchange", openAnswer);
openAnswer();
