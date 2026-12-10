// The home page: a live quote, live stats and the supported coins.
import { $, api, chainBadge, chainName, config, duration, esc, num, stats, tok, usd } from "/assets/site.js";

const badge = (inner, label) => `${inner}<span>${esc(label)}</span>`;

async function quote(cfg) {
  const netuid = cfg.service_netuid ?? 2;
  $("#q-pay-tok").innerHTML = badge(tok("USDC", "base"), "USDC");
  $("#q-subnet").textContent = `Subnet ${netuid}`;
  $("#q-fee").textContent = `${(cfg.fee_bps / 100).toFixed(1)}%`;
  let want = "gamma";
  try {
    const sn = await api.get(`/api/subnet/${netuid}`);
    if (!sn.gamma) want = "alpha";
  } catch { /* keep Gamma */ }
  $("#q-get-tok").innerHTML = badge(tok(want), want === "gamma" ? "Gamma" : "alpha");
  try {
    const e = await api.get(`/api/estimate?kind=buy&netuid=${netuid}&chain=base&token=USDC&amount=100&want=${want}`);
    $("#q-get").textContent = num(e.pool_out * (1 - cfg.fee_bps / 10000), 4);
  } catch {
    $("#q-get").textContent = "—";
  }
}

async function showStats() {
  const s = await stats(true);
  if (!s) return;
  $("#s-volume").textContent = usd(s.volume_usd, true);
  $("#s-volume-sub").textContent = `last ${Number(s.blocks).toLocaleString("en-US")} blocks`;
  $("#s-trades").textContent = num(s.trades);
  $("#s-miners").textContent = num(s.miners);
  $("#s-speed").textContent = duration(s.median_s);
  $("#s-live").textContent = s.live_orders ?? "—";
}

function supported(cfg) {
  const outside = Object.keys(cfg.chains).filter((c) => c !== "bittensor");
  $("#sup-chains").innerHTML = [...outside, "bittensor"].map((c) =>
    `<span class="badge">${chainBadge(c, "")}<span>${esc(chainName(c))}</span></span>`).join("");
  const coins = [...new Set(outside.flatMap((c) => Object.keys(cfg.chains[c].tokens)))];
  $("#sup-coins").innerHTML = coins.map((t) => `<span class="badge">${tok(t)}<span>${esc(t)}</span></span>`).join("");
  $("#sup-bt").innerHTML = [["TAO", "TAO"], ["alpha", "Alpha"], ["gamma", "Gamma"]]
    .map(([t, n]) => `<span class="badge">${tok(t)}<span>${n}</span></span>`).join("");
  $("#lv-coin").innerHTML = tok("USDC", "base", "tok-sm");
  $("#lv-bt").innerHTML = tok("gamma", "bittensor", "tok-sm");
}

config().then((cfg) => { quote(cfg); supported(cfg); });
showStats();
setInterval(showStats, 15000);
