// The activity page: the gateway's live orders and the trades settled on chain.
import { $, ASSET_NAME, api, chainName, config, duration, esc, icon, num, pct, stats, statusPill, tok, usd } from "/assets/site.js";

let cfg;
const empty = (cols, text) => `<tr><td colspan="${cols}"><div class="empty">${icon("inbox")}<div>${esc(text)}</div></div></td></tr>`;
const coinCell = (t, c, amount) => `<span class="cell">${tok(t, c, "tok-sm")}<span>${amount != null ? `${num(amount, 4)} ` : ""}${esc(t)}<div class="sub">${esc(chainName(c))}</div></span></span>`;
const btCell = (asset, amount) => `<span class="cell">${tok(asset === "tao" ? "TAO" : asset, "bittensor", "tok-sm")}<span>${amount != null ? `${num(amount, 6)} ` : ""}${esc(ASSET_NAME[asset] || asset)}</span></span>`;
const age = (t) => { const s = Date.now() / 1000 - t; return s < 60 ? `${Math.max(0, Math.round(s))} s` : s < 3600 ? `${Math.round(s / 60)} min` : `${Math.round(s / 3600)} h`; };

async function orders() {
  try {
    const { orders } = await api.get("/api/orders");
    if (!orders.length) { $("#orders").innerHTML = empty(8, "No live orders right now. New orders appear here the moment they are posted."); return; }
    $("#orders").innerHTML = orders.slice().reverse().map((o) => {
      const buy = o.kind === "pay_in";
      const dec = cfg.chains[o.chain]?.tokens?.[o.token]?.decimals ?? 6;
      const coin = coinCell(o.token, o.chain, buy ? Number(o.amount) / 10 ** dec : o.award ? Number(o.award.amount) / 10 ** dec : null);
      const asset = buy ? (o.want || "gamma") : (o.asset || "alpha");
      const btAmt = buy ? (o.award ? Number(o.award.out) / 1e9 : null) : Number(o.asset === "tao" ? o.tao : o.alpha) / 1e9;
      const bt = btCell(asset, btAmt);
      return `<tr><td class="mono">${esc(o.id.slice(0, 8))}</td><td><span class="side-chip ${buy ? "buy" : "sell"}">${buy ? "BUY" : "SELL"}</span></td>
        <td>${buy ? coin : bt}</td><td>${buy ? bt : coin}</td><td>${o.netuid}</td><td>${statusPill(o.status)}</td>
        <td>${o.award ? `UID ${esc(o.award.uid)}` : '<span class="mute">—</span>'}</td><td class="r mute">${o.created ? age(o.created) : ""}</td></tr>`;
    }).join("");
  } catch { /* the gateway may be restarting */ }
}

async function trades() {
  try {
    const m = await api.get("/api/miners");
    if (!m.t) return;  // still scoring after a start: keep the placeholders
    const list = m.trades || [];
    if (!list.length) { $("#trades").innerHTML = empty(9, "No trades settled in this window yet."); return; }
    $("#trades").innerHTML = list.map((t) => {
      const buy = t.kind === "pay_in";
      const asset = buy ? ({ tao_to_gamma: "gamma", alpha_to_gamma: "gamma", alpha: "alpha", tao: "tao" }[t.lock_kind] || "gamma") : (t.lock_kind === "tao" ? "tao" : "alpha");
      const imp = t.improvement_pct;
      return `<tr><td><span class="side-chip ${buy ? "buy" : "sell"}">${buy ? "BUY" : "SELL"}</span></td>
        <td>${btCell(asset, null)}</td><td>${coinCell(t.token, t.chain)}</td><td>${asset === "tao" ? '<span class="mute">—</span>' : t.netuid}</td>
        <td class="r tnum">${usd(t.usd)}</td><td>${esc((t.filler_name || "—").replace(/^uid (\d+)$/, "UID $1"))}</td>
        <td class="r tnum ${imp >= 0 ? "good" : "mute"}">${pct(imp)}</td><td class="r tnum">${duration(t.seconds)}</td>
        <td class="r mono mute">${t.delivery_block ?? ""}</td></tr>`;
    }).join("");
  } catch { /* scoring may be warming up */ }
}

async function head() {
  const s = await stats(true);
  if (!s) return;
  $("#a-live").textContent = s.live_orders ?? "—";
  if (!s.t) return;
  $("#a-volume").textContent = usd(s.volume_usd, true);
  $("#a-blocks").textContent = `settled on chain in the last ${Number(s.blocks).toLocaleString("en-US")} blocks`;
  $("#a-trades").textContent = num(s.trades);
  $("#a-speed").textContent = s.median_s == null ? "—" : duration(s.median_s);
}

config().then((c) => { cfg = c; orders(); trades(); head(); });
setInterval(() => { if (cfg && !document.hidden) orders(); }, 3000);
setInterval(() => { if (!document.hidden) { trades(); head(); } }, 15000);
