// The page: wires the form and tables to app.js. All trading logic is in app.js.
import { buy, finish, makeApi, makeStore, makeWallet } from "/app.js";

const $ = (id) => document.getElementById(id);
const api = makeApi("");
const store = makeStore(localStorage);
let cfg, wallet;

function text(el, s) { el.textContent = s; return el; }
function row(cells, cls = []) {
  const tr = document.createElement("tr");
  cells.forEach((c, i) => {
    const td = document.createElement("td");
    if (c instanceof Node) td.appendChild(c); else td.textContent = c ?? "";
    if (cls[i]) td.className = cls[i];
    tr.appendChild(td);
  });
  return tr;
}
function log(msg, bad = false) {
  const line = document.createElement("div");
  if (bad) line.className = "err";
  $("log").appendChild(text(line, msg));
  $("log").scrollTop = $("log").scrollHeight;
}

function fillCoins() {
  const chain = $("chain").value;
  $("token").replaceChildren(...Object.keys(cfg.chains[chain].tokens).map((t) => new Option(t, t)));
}

async function init() {
  cfg = await api.get("/api/config");
  const outside = Object.keys(cfg.chains).filter((c) => c !== "bittensor");
  $("chain").replaceChildren(...outside.map((c) => new Option(c, c)));
  $("chain").onchange = fillCoins;
  fillCoins();
  if (cfg.service_netuid != null) $("netuid").value = cfg.service_netuid;
  $("connect").onclick = connect;
  $("buy").onclick = onBuy;
  refresh();
  setInterval(refresh, 3000);
  showMine();
}

async function connect() {
  if (!window.ethereum) { log("No wallet found: install one (MetaMask, Rabby, ...)", true); return; }
  wallet = makeWallet(window.ethereum, cfg);
  const a = await wallet.connect();
  $("connect").textContent = a.slice(0, 6) + "…" + a.slice(-4);
  $("buy").disabled = false;
  showMine();
}

async function onBuy() {
  $("buy").disabled = true;
  $("log").replaceChildren();
  try {
    await buy({ netuid: $("netuid").value, chain: $("chain").value, token: $("token").value, amount: $("amount").value,
      want: $("want").value, coldkey: $("coldkey").value.trim(), hotkey: $("hotkey").value.trim() },
    { api, wallet, store, log, cfg });
  } catch (e) {
    log(String(e.message || e), true);
  } finally {
    $("buy").disabled = false;
    showMine();
  }
}

function showMine() {
  const rows = Object.values(store.all()).sort((a, b) => b.t - a.t).map((r) => {
    const open = r.order && !["settled", "delivered", "unfilled", "expired", "refunded", "cancelled"].includes(r.status);
    let action = "";
    if (open && wallet) {
      action = text(document.createElement("button"), "Continue");
      action.className = "ghost";
      action.onclick = async () => {
        $("log").replaceChildren();
        try { await finish(r, { api, wallet, store, log, cfg }); } catch (e) { log(String(e.message || e), true); }
        showMine();
      };
    }
    return row([r.order || "—", r.what, r.status, action]);
  });
  $("mine").replaceChildren(...rows);
}

async function refresh() {
  try {
    const { orders } = await api.get("/api/orders");
    $("ocount").textContent = orders.length;
    $("orders").replaceChildren(...orders.slice().reverse().map((o) => {
      const amount = o.kind === "pay_in" ? `${o.amount / 10 ** cfg.chains[o.chain].tokens[o.token].decimals} ${o.token}`
        : o.asset === "tao" ? `${o.tao / 1e9} TAO` : `${o.alpha / 1e9} α`;
      return row([o.id, o.kind === "pay_in" ? "buy" : "sell", o.netuid, amount, o.status, o.award?.by ?? ""],
        ["", "", "num", "num"]);
    }));
    const m = await api.get("/api/miners");
    if (m.window) $("window").textContent = `blocks ${m.window[0]}–${m.window[1]}, subnet ${m.netuid}`;
    $("miners").replaceChildren(...(m.miners || []).map((x) =>
      row([`UID ${x.uid}`, x.fills, x.usd.toFixed(2), x.weight.toFixed(4)], ["", "num", "num", "num"])));
    $("trades").replaceChildren(...(m.trades || []).slice(0, 15).map((t) =>
      row([t.kind === "pay_in" ? `buy ${t.lock_kind}` : "sell", t.netuid, t.usd.toFixed(2), t.filler_name || "",
        `${t.improvement_pct >= 0 ? "+" : ""}${t.improvement_pct.toFixed(2)}%`, t.seconds], ["", "num", "num", "", "num", "num"])));
  } catch (e) {
    // the services may be restarting; try again on the next tick
  }
}

init().catch((e) => log(String(e.message || e), true));
