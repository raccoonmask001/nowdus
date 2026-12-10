// The miners page: this epoch's progress and the leaderboard for this epoch or the last.
import { $, $$, api, duration, esc, icon, num, stats, usd } from "/assets/site.js";

let view = "now";
let data = null;

function board() {
  if (!data) return;
  const v = view === "now" ? { window: data.window, miners: data.miners || [] } : data.last || { miners: [] };
  const rows = v.miners || [];
  const top = Math.max(...rows.map((r) => r.weight), 0) || 1;
  $("#board").innerHTML = rows.length ? rows.map((r, i) => `<tr>
      <td><span class="rank${i < 3 ? ` r${i + 1}` : ""}">${i + 1}</span></td>
      <td><div class="cell"><span class="avatar-uid">${esc(r.uid ?? "?")}</span><span><div>${esc(r.name || "filler")}</div><div class="sub">UID ${esc(r.uid ?? "—")}</div></span></div></td>
      <td class="r tnum">${num(r.fills)}</td><td class="r tnum">${usd(r.usd)}</td><td class="r tnum">${num(r.score, 4)}</td>
      <td class="r"><div class="wbar"><div class="bar"><i style="width:${(100 * r.weight / top).toFixed(1)}%"></i></div><span class="tnum">${(100 * r.weight).toFixed(2)}%</span></div></td>
    </tr>`).join("")
    : `<tr><td colspan="6"><div class="empty">${icon("trophy")}<div>${view === "now" ? "No scored fills in this epoch yet." : "No scored fills last epoch: its weight went to the owner and was burned."}</div></div></td></tr>`;
  $("#board-note").textContent = v.window ? `Blocks ${v.window[0].toLocaleString("en-US")}–${v.window[1].toLocaleString("en-US")} on subnet ${data.netuid}. ${view === "now" ? "Weights are set when the epoch ends." : "Validators set these weights at the end of that epoch."}` : "";
  const now = data.miners || [];
  $("#m-active").textContent = now.filter((r) => r.fills).length;
  $("#m-fills").textContent = num(now.reduce((a, r) => a + r.fills, 0));
  $("#m-volume").textContent = usd(now.reduce((a, r) => a + r.usd, 0), true);
  $("#m-netuid").textContent = data.netuid ?? "—";
}

async function epoch() {
  const s = await stats(true);
  if (!s?.epoch) return;
  const e = s.epoch, len = e.tempo + 1;
  const done = Math.min(len, Math.max(0, e.head - e.start));
  $("#e-label").textContent = `Epoch on subnet ${e.netuid}`;
  $("#e-range").textContent = `Blocks ${e.start.toLocaleString("en-US")}–${(e.next - 1).toLocaleString("en-US")}`;
  $("#e-bar").style.width = `${(100 * done / len).toFixed(1)}%`;
  const left = Math.max(0, e.next - e.head);
  $("#e-next").textContent = s.block_s ? duration(left * s.block_s) : `${left} blocks`;
  $("#e-meta-a").textContent = `${done} of ${len} blocks`;
  $("#e-meta-b").textContent = `Head block ${e.head.toLocaleString("en-US")}`;
}

async function load() {
  try { data = await api.get("/api/miners"); board(); } catch { /* warming up */ }
}

$$("#view-seg button").forEach((b) => {
  b.onclick = () => { view = b.dataset.view; $$("#view-seg button").forEach((x) => x.classList.toggle("on", x === b)); board(); };
});
load();
epoch();
setInterval(load, 15000);
setInterval(epoch, 6000);
