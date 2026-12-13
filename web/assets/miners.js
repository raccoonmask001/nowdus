// The miners page: this epoch's progress and the leaderboard for this epoch or the last.
import { $, $$, api, duration, esc, icon, num, stats, usd } from "/assets/site.js";

let view = "now";
let data = null;

const opened = Date.now();
function board() {
  if (!data?.t) {  // the service is still scoring after a start
    if (Date.now() - opened > 8000) $("#board").innerHTML = `<tr><td colspan="6"><div class="empty">${icon("clock")}<div>Scoring this epoch's fills from the chains. The board appears here in a few minutes.</div></div></td></tr>`;
    return;
  }
  const v = view === "now" ? { window: data.window, miners: data.miners || [], paid_share: data.paid_share,
    emission_per_scored_usd: data.emission_per_scored_usd } : data.last || { miners: [] };
  const rows = v.miners || [];
  const top = Math.max(...rows.map((r) => r.weight), 0) || 1;
  $("#board").innerHTML = rows.length ? rows.map((r, i) => `<tr>
      <td><span class="rank${i === 0 ? " r1" : ""}">${i + 1}</span></td>
      <td><div class="cell"><span class="avatar-uid">${esc(r.uid ?? "?")}</span><span><div>${esc(r.name || "filler")}</div><div class="sub">UID ${esc(r.uid ?? "—")}</div></span></div></td>
      <td class="r tnum">${num(r.fills)}</td><td class="r tnum">${usd(r.usd)}</td><td class="r tnum">${num(r.score, 4)}</td>
      <td class="r"><div class="wbar"><div class="bar"><i style="width:${(100 * r.weight / top).toFixed(1)}%"></i></div><span class="tnum">${(100 * r.weight).toFixed(2)}%</span></div></td>
    </tr>`).join("")
    : `<tr><td colspan="6"><div class="empty">${icon("trophy")}<div>${view === "now" ? "No scored fills in this epoch yet." : "No scored fills last epoch, so its weight went to the owner and was burned."}</div></div></td></tr>`;
  const burned = rows.length && v.paid_share < 1
    ? ` Miners earned ${(100 * v.paid_share).toFixed(2)}% of the epoch's emission: at most ${usd(v.emission_per_scored_usd)} per scored dollar. The rest is burned.`
    : "";
  $("#board-note").textContent = v.window ? `Blocks ${v.window[0].toLocaleString("en-US")} to ${v.window[1].toLocaleString("en-US")} on subnet ${data.netuid}. ${view === "now" ? "Validators set these weights when the epoch ends." : "Validators set these weights at the end of that epoch."}${burned}` : "";
}

async function epoch() {
  const s = await stats(true);
  if (!s?.epoch) return;
  const e = s.epoch, len = e.next - e.start;
  const done = Math.min(len, Math.max(0, e.head - e.start));
  const left = Math.max(0, e.next - e.head);
  $("#e-label").textContent = left ? `Next epoch on subnet ${e.netuid} in` : `Epoch on subnet ${e.netuid}`;
  $("#e-next").textContent = !left ? "closing now" : s.block_s ? duration(left * s.block_s) : `${left} blocks`;
  $("#e-bar").style.width = `${(100 * done / len).toFixed(1)}%`;
  $("#e-range").textContent = `Blocks ${e.start.toLocaleString("en-US")} to ${(e.next - 1).toLocaleString("en-US")}`;
  $("#e-meta-a").textContent = `${done} of ${len} blocks done`;
}

async function load() {
  try { data = await api.get("/api/miners"); board(); } catch { /* warming up */ }
}

$$("#view-seg button").forEach((b) => {
  b.onclick = () => { view = b.dataset.view; $$("#view-seg button").forEach((x) => x.classList.toggle("on", x === b)); board(); };
});
load();
epoch();
setInterval(() => { if (!document.hidden) load(); }, 15000);
setInterval(() => { if (!document.hidden) epoch(); }, 6000);
