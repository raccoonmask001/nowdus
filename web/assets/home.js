// The home page: an editable live quote, live figures, the route picture and the coins matrix.
import { $, api, chainBadge, chainName, config, duration, esc, num, stats, tok, tokenName, usd } from "/assets/site.js";

const badge = (inner, label) => `${inner}<span>${esc(label)}</span>`;
let netuid = 2, want = "gamma", seq = 0;

async function quote(cfg) {
  const amount = $("#q-pay").value.replace(",", ".").trim();
  const mine = ++seq;
  $("#q-go").href = `/trade?want=${want}&netuid=${netuid}${Number(amount) > 0 ? `&amount=${encodeURIComponent(amount)}` : ""}`;
  if (!(Number(amount) > 0)) { $("#q-get").textContent = "0"; $("#q-rate").textContent = "—"; return; }
  try {
    const e = await api.get(`/api/estimate?kind=buy&netuid=${netuid}&chain=base&token=USDC&amount=${encodeURIComponent(amount)}&want=${want}`);
    if (mine !== seq) return;
    const got = e.pool_out * (1 - cfg.fee_bps / 10000);
    $("#q-get").textContent = num(got, 4);
    $("#q-rate").textContent = `1 ${want === "gamma" ? "Gamma" : "alpha"} ≈ ${num(Number(amount) / got, 4)} USDC`;
    $("#r-bt-amt").textContent = `${num(got, 2)} ${want === "gamma" ? "Gamma" : "alpha"}`;
    $(".slip-amt span").textContent = `${Number(amount).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })} USDC`;
  } catch {
    if (mine === seq) $("#q-get").textContent = "—";
  }
}

async function setup(cfg) {
  netuid = cfg.service_netuid ?? 2;
  try { if (!(await api.get(`/api/subnet/${netuid}`)).gamma) want = "alpha"; } catch { /* keep Gamma */ }
  $("#q-pay-tok").innerHTML = badge(tok("USDC", "base"), "USDC");
  $("#q-get-tok").innerHTML = badge(tok(want), want === "gamma" ? "Gamma" : "Alpha");
  $("#q-subnet").textContent = `Bittensor, subnet ${netuid}`;
  $("#q-fee").textContent = `${(cfg.fee_bps / 100).toFixed(1)}%`;
  $("#r-coin-chain").innerHTML = `${chainBadge("base", "tok-sm")}Base`;
  $("#r-bt-chain").innerHTML = `${chainBadge("bittensor", "tok-sm")}Bittensor`;
  let t;
  $("#q-pay").addEventListener("input", () => { clearTimeout(t); t = setTimeout(() => quote(cfg), 300); });
  quote(cfg);
  matrix(cfg);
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
  $("#s-volume").textContent = usd(s.volume_usd, true);
  $("#s-volume-sub").textContent = `last ${Number(s.blocks).toLocaleString("en-US")} blocks`;
  $("#s-trades").textContent = num(s.trades);
  $("#s-miners").textContent = num(s.miners);
  $("#s-speed").textContent = duration(s.median_s);
  $("#s-live").textContent = s.live_orders ?? "—";
}

config().then(setup);
figures();
setInterval(figures, 15000);
