// nowdus in the browser: buy TAO, alpha or Gamma with a coin, or sell alpha or TAO for one, from
// your own wallet.
//
// The customer's secret is made here and stays here (and in this browser's storage, so a trade can
// be continued after a reload); only its hash goes with the order. The wallet locks the coin: with
// one signature where the coin takes signed locks (USDC: the filler sends it, no gas), else with
// its own transactions. Once the filler's lock on the other chain is right and final, the page
// hands the secret to the gateway, and the filler completes the trade. The customer needs only the
// coin it pays with. The web service only builds what the wallet signs or sends, and checks the
// filler's lock.
// Works in browsers and in Node (web/test_app.mjs), with any EIP-1193 provider.
//
// ctx: {api, wallet, store, log, cfg, progress?, stopAfter?}. progress, if given, is called with
// {phase: "posted" | "awarded" | "step" | "wait" | "tx" | "end", ...} as the trade moves,
// for a page to draw it; log gets the same story as text.

// ---------- keccak-256 ----------
const MASK = (1n << 64n) - 1n;
const RC = [0x1n, 0x8082n, 0x800000000000808an, 0x8000000080008000n, 0x808bn, 0x80000001n, 0x8000000080008081n,
  0x8000000000008009n, 0x8an, 0x88n, 0x80008009n, 0x8000000an, 0x8000808bn, 0x800000000000008bn, 0x8000000000008089n,
  0x8000000000008003n, 0x8000000000008002n, 0x8000000000000080n, 0x800an, 0x800000008000000an, 0x8000000080008081n,
  0x8000000000008080n, 0x80000001n, 0x8000000080008008n];
const ROT = [[0, 36, 3, 41, 18], [1, 44, 10, 45, 2], [62, 6, 43, 15, 61], [28, 55, 25, 21, 56], [27, 20, 39, 8, 14]];
const rol = (v, n) => (n === 0 ? v : ((v << BigInt(n)) | (v >> BigInt(64 - n))) & MASK);

function keccakF(A) {
  for (let round = 0; round < 24; round++) {
    const C = [0, 1, 2, 3, 4].map((x) => A[x] ^ A[x + 5] ^ A[x + 10] ^ A[x + 15] ^ A[x + 20]);
    const D = [0, 1, 2, 3, 4].map((x) => C[(x + 4) % 5] ^ rol(C[(x + 1) % 5], 1));
    for (let i = 0; i < 25; i++) A[i] ^= D[i % 5];
    const B = new Array(25);
    for (let x = 0; x < 5; x++) for (let y = 0; y < 5; y++) B[y + 5 * ((2 * x + 3 * y) % 5)] = rol(A[x + 5 * y], ROT[x][y]);
    for (let x = 0; x < 5; x++) for (let y = 0; y < 5; y++) {
      A[x + 5 * y] = B[x + 5 * y] ^ (~B[((x + 1) % 5) + 5 * y] & MASK & B[((x + 2) % 5) + 5 * y]);
    }
    A[0] ^= RC[round];
  }
}

export function keccak256(bytes) {
  const rate = 136;
  const A = new Array(25).fill(0n);
  const p = new Uint8Array(Math.floor(bytes.length / rate) * rate + rate);
  p.set(bytes);
  p[bytes.length] ^= 0x01;
  p[p.length - 1] ^= 0x80;
  for (let off = 0; off < p.length; off += rate) {
    for (let i = 0; i < rate / 8; i++) {
      let v = 0n;
      for (let b = 7; b >= 0; b--) v = (v << 8n) | BigInt(p[off + 8 * i + b]);
      A[i] ^= v;
    }
    keccakF(A);
  }
  const out = new Uint8Array(32);
  for (let i = 0; i < 4; i++) {
    let v = A[i];
    for (let b = 0; b < 8; b++) { out[8 * i + b] = Number(v & 0xffn); v >>= 8n; }
  }
  return out;
}

// ---------- bytes, amounts, JSON ----------
export const toHex = (bytes) => "0x" + Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
export const fromHex = (h) => Uint8Array.from((h.slice(2).match(/../g) || []).map((x) => parseInt(x, 16)));
export const utf8 = (s) => new TextEncoder().encode(s);

// the hash both locks are made under: keccak256(filler's hash ‖ customer's hash)
export function lockHash(fillerHash, customerHash) {
  const b = new Uint8Array(64);
  b.set(fromHex(fillerHash), 0);
  b.set(fromHex(customerHash), 32);
  return toHex(keccak256(b));
}

export function units(text, decimals) {
  // "12.5" with 6 decimals -> 12500000n; refuses more decimals than the coin has
  const m = /^(\d+)(?:\.(\d*))?$/.exec(String(text).trim());
  if (!m) throw new Error(`not an amount: ${text}`);
  const frac = m[2] || "";
  if (frac.replace(/0+$/, "").length > decimals) throw new Error(`more than ${decimals} decimals: ${text}`);
  return BigInt(m[1]) * 10n ** BigInt(decimals) + BigInt((frac + "0".repeat(decimals)).slice(0, decimals) || "0");
}

export function canonicalJson(v) {
  // json.dumps(v, sort_keys=True, separators=(",", ":")) for the values an order holds
  if (typeof v === "bigint") return v.toString();
  if (v === null || typeof v !== "object") return JSON.stringify(v);
  if (Array.isArray(v)) return "[" + v.map(canonicalJson).join(",") + "]";
  return "{" + Object.keys(v).sort().map((k) => JSON.stringify(k) + ":" + canonicalJson(v[k])).join(",") + "}";
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// ---------- the web service ----------
export function makeApi(base = "") {
  async function call(method, path, body) {
    const r = await fetch(base + path, {
      method, headers: { "Content-Type": "application/json" },
      body: body === undefined ? undefined : canonicalJson(body),
    });
    const j = await r.json();
    if (!r.ok) throw new Error(j.error || `HTTP ${r.status}`);
    return j;
  }
  return { get: (p) => call("GET", p), post: (p, b) => call("POST", p, b) };
}

// ---------- the wallet ----------
export function makeWallet(provider, cfg, known = null) {
  // known: an account the wallet already shares with this site (from eth_accounts), so a page
  // that reloads takes it back without asking the wallet again
  let account = known;
  const byId = Object.fromEntries(Object.entries(cfg.chains).map(([name, c]) => ["0x" + c.chain_id.toString(16), [name, c]]));
  const w = {
    provider,
    async connect() {
      [account] = await provider.request({ method: "eth_requestAccounts" });
      return account;
    },
    use(a) { account = a; return account; },
    account: () => account,
    async switchTo(chainId) {
      const now = await provider.request({ method: "eth_chainId" });
      if (BigInt(now) === BigInt(chainId)) return;
      try {
        await provider.request({ method: "wallet_switchEthereumChain", params: [{ chainId }] });
      } catch (e) {
        if (e.code !== 4902) throw e;
        const [name, c] = byId[chainId];
        await provider.request({ method: "wallet_addEthereumChain", params: [{
          chainId, chainName: `${name} (nowdus)`, rpcUrls: [c.rpc],
          nativeCurrency: { name: c.native, symbol: c.native, decimals: 18 } }] });
      }
    },
    async signTyped(chainId, typed) {
      // EIP-712 (eth_signTypedData_v4): the wallet shows what it allows, on the chain it names
      await w.switchTo(chainId);
      const sig = await provider.request({ method: "eth_signTypedData_v4", params: [account, JSON.stringify(typed)] });
      let v = parseInt(sig.slice(130, 132), 16);
      if (v < 27) v += 27;
      return { v, r: "0x" + sig.slice(2, 66), s: "0x" + sig.slice(66, 130) };
    },
    async send(tx, log) {
      await w.switchTo(tx.chainId);
      const hash = await provider.request({ method: "eth_sendTransaction", params: [{
        from: account, to: tx.to, data: tx.data, value: tx.value }] });
      log(`  ${tx.what} on ${tx.chain}: ${hash}`);
      for (let i = 0; i < 600; i++) {
        const rc = await provider.request({ method: "eth_getTransactionReceipt", params: [hash] });
        if (rc) {
          if (BigInt(rc.status) !== 1n) throw new Error(`${tx.what} on ${tx.chain} failed (${hash})`);
          return rc;
        }
        await sleep(500);
      }
      throw new Error(`${tx.what} on ${tx.chain}: no receipt`);
    },
  };
  return w;
}

// ---------- the trade's journal ----------
export function makeStore(storage) {
  // storage: localStorage, or anything with getItem/setItem/removeItem and keys()
  const KEY = "nowdus.trades";
  const all = () => JSON.parse(storage.getItem(KEY) || "{}");
  return {
    all,
    save(rec) { const a = all(); a[rec.hash || rec.hashlock] = rec; storage.setItem(KEY, JSON.stringify(a)); },
    forget(hash) { const a = all(); delete a[hash]; storage.setItem(KEY, JSON.stringify(a)); },
  };
}

// ---------- buying ----------
export const ASSET = { gamma: "Gamma", alpha: "alpha", tao: "TAO" };
const ENDS = ["settled", "unfilled", "expired", "no_counter_lock", "bad_lock", "bad_counter_lock", "refunded", "cancelled"];

const noop = () => {};

async function poll(fn, ok, timeoutS, everyMs = 700) {
  const end = Date.now() + timeoutS * 1000;
  let last;
  while (Date.now() < end) {
    last = await fn();
    if (ok(last)) return last;
    await sleep(everyMs);
  }
  return last;
}

export async function buy(p, ctx) {
  // p: {netuid, chain, token, amount (text), want, coldkey, hotkey, minOut (text)}
  const { api, wallet, store, log, cfg } = ctx;
  const buyer = wallet.account();
  if (!buyer) throw new Error("connect a wallet first");
  const key32 = (k) => toKey32(api, k);
  const decimals = cfg.chains[p.chain].tokens[p.token].decimals;
  const secret = crypto.getRandomValues(new Uint8Array(32));
  const hash = toHex(keccak256(secret));
  const body = { kind: "pay_in", netuid: Number(p.netuid), chain: p.chain, token: p.token,
    amount: units(p.amount, decimals), buyer, coldkey: await key32(p.coldkey), customer_hash: hash,
    min_out: units(p.minOut || "0", 9) };
  if (p.hotkey) body.hotkey = await key32(p.hotkey);
  else if (p.want === "gamma") throw new Error("your hotkey for the Gamma deposit?"); // alpha: the gateway picks the best-paying validator
  if (p.want) body.want = p.want;
  const rec = { kind: "buy", hash, secret: toHex(secret), buyer, order: null, status: "posting", done: {}, t: Date.now(),
    what: `${p.amount} ${p.token} on ${p.chain} for ${ASSET[p.want] || "Gamma"} on subnet ${p.netuid}` };
  store.save(rec); // the secret is saved before the order exists
  log(`order: ${rec.what}`);
  const o = await postAndAward(rec, body, ctx);
  const a = o.award;
  rec.out = String(a.out); store.save(rec);
  log(`awarded to ${a.by} (miner UID ${a.uid}): at least ${Number(a.out) / 1e9} ${ASSET[o.want] || "Gamma"}`);
  return finish(rec, ctx);
}

async function postAndAward(rec, body, ctx) {
  const { api, store, log } = ctx;
  const emit = ctx.progress || noop;
  const res = await api.post("/api/orders", body);
  rec.order = res.id; rec.status = "open"; store.save(rec);
  emit({ phase: "posted", rec });
  log(`order ${res.id} posted; fillers are quoting`);
  const o = await poll(() => api.get(`/api/orders/${res.id}`), (x) => x.status !== "open", 60);
  if (o.status !== "awarded") {
    rec.status = o.status; store.save(rec);
    emit({ phase: "step", step: "match", state: "error", why: `no fill: ${o.status}`, rec });
    throw new Error(`no fill: ${o.status}`);
  }
  if (lockHash(o.award.filler_hash, rec.hash) !== o.hashlock) { // the locks must need our secret
    rec.status = "bad_award"; store.save(rec);
    emit({ phase: "step", step: "match", state: "error", why: "the award is not under your secret", rec });
    throw new Error("the award is not under your secret");
  }
  emit({ phase: "awarded", rec, order: o });
  return o;
}

async function toKey32(api, k) {
  return k.startsWith("0x") ? k : (await api.get(`/api/ss58/${k}`)).hex;
}

// ---------- selling ----------
export async function sell(p, ctx) {
  // p: {netuid, asset ("alpha" | "tao"), amount (text), stakeHotkey (alpha: the hotkey it is staked on),
  //     chain, token, minAmount (text, in the coin)}; paid to the wallet's own address
  const { api, wallet, store, log, cfg } = ctx;
  const seller = wallet.account();
  if (!seller) throw new Error("connect a wallet first");
  const decimals = cfg.chains[p.chain].tokens[p.token].decimals;
  const secret = crypto.getRandomValues(new Uint8Array(32));
  const hash = toHex(keccak256(secret));
  const asset = p.asset === "tao" ? "tao" : "alpha";
  const body = { kind: "cash_out", netuid: Number(p.netuid), seller, payout: seller, chain: p.chain, token: p.token,
    min_amount: units(p.minAmount || "0", decimals), rest: false, customer_hash: hash, asset, [asset]: units(p.amount, 9) };
  if (asset === "alpha") {
    if (!p.stakeHotkey) throw new Error("which hotkey is the alpha staked on?");
    body.stake_hotkey = await toKey32(api, p.stakeHotkey);
  }
  const rec = { kind: "sell", hash, secret: toHex(secret), seller, order: null, status: "posting", done: {},
    t: Date.now(), what: `${p.amount} ${ASSET[asset]} on subnet ${p.netuid} for ${p.token} on ${p.chain}` };
  store.save(rec); // the secret is saved before the order exists
  log(`order: sell ${rec.what}`);
  const o = await postAndAward(rec, body, ctx);
  rec.out = String(o.award.amount); rec.decimals = decimals; store.save(rec);
  log(`awarded to ${o.award.by} (miner UID ${o.award.uid}): ${Number(o.award.amount) / 10 ** decimals} ${p.token}`);
  return finish(rec, ctx);
}

// ---------- the steps after the award (both kinds); safe to call again after a reload ----------
// lock: sign the lock (or send it); release: once the filler's lock is right and final, hand over
// the secret; receive: the filler completes its lock for you (a keeper does, if it does not).
const STEPS = {
  buy: { path: "buy", who: "buyer", steps: ["lock", "release", "receive"],
    waits: { lock: 180, release: 900, receive: 1200 } },
  sell: { path: "sell", who: "seller", steps: ["lock", "release", "receive"],
    waits: { lock: 180, release: 900, receive: 1200 } },
};

export async function finish(rec, ctx) {
  const { api, wallet, store, log } = ctx;
  const emit = ctx.progress || noop;
  const k = STEPS[rec.kind || "buy"];
  const step = (s) => api.post(`/api/${k.path}/${rec.order}/${s}`, { [k.who]: rec[k.who] });
  const send = async (s, tx) => {
    const rc = await wallet.send(tx, log);
    emit({ phase: "tx", step: s, what: tx.what, chain: tx.chain, hash: rc?.transactionHash, rec });
  };
  for (const s of k.steps) {
    if (rec.done[s]) { emit({ phase: "step", step: s, state: "done", rec }); continue; }
    log(`${s}…`);
    emit({ phase: "step", step: s, state: "active", rec });
    const asked = () => step(s).then((x) => { if (!x.ready && !x.stop) emit({ phase: "wait", step: s, why: x.why, rec }); return x; });
    const r = await poll(asked, (x) => x.ready || x.stop, k.waits[s], 1000);
    if (r.stop || !r.ready) {
      rec.status = `stopped at ${s}`; store.save(rec);
      emit({ phase: "step", step: s, state: "error", why: r.why || "timed out", rec });
      throw new Error(`${s}: ${r.why || "timed out"}`);
    }
    if (r.why) log(`  ${r.why}`);
    try {
      if (r.sign) { // one signature: the filler sends it and pays the gas; it can make only this lock
        const sig = await wallet.signTyped(r.sign.chainId, r.sign.typed);
        await api.post(r.sign.post, { ...sig, deadline: r.sign.deadline, valid_before: r.sign.valid_before });
        log("  signed: the filler sends your lock");
        emit({ phase: "tx", step: s, what: "signed the lock", chain: r.sign.chain, rec });
      }
      for (const tx of r.txs || []) await send(s, tx);
      if (r.release && !r.done) {
        await api.post(r.release.post, { secret: rec.secret });
        log("  the filler's lock is right and final: your secret is handed over");
      }
    } catch (e) {
      emit({ phase: "step", step: s, state: "error", why: String(e.message || e), rec });
      throw e;
    }
    rec.done[s] = true;
    rec.status = s === "receive" ? (k.path === "buy" ? "delivered" : "claimed") : `${s} done`;
    if (r.delivered != null) rec.out = String(r.delivered);
    store.save(rec);
    emit({ phase: "step", step: s, state: "done", rec });
    if (s === "receive") log(k.path === "buy" ? "delivered to your coldkey" : "paid to your address");
    if (ctx.stopAfter === s) return rec; // tests: the tab closes here
  }
  const o = await poll(() => api.get(`/api/orders/${rec.order}`), (x) => ENDS.includes(x.status), 60, 1000);
  rec.status = o.status; store.save(rec);
  log(`order ${rec.order}: ${o.status}`);
  emit({ phase: "end", status: o.status, rec });
  return rec;
}
