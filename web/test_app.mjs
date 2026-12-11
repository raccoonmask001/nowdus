// Runs the page's buy or sell (web/app.js) in Node against the local stack. The wallet is a test one:
// step 10h's signer signs with a local test key, as a browser wallet would; everything else is
// the page's own code. Env: WEB (the web service), SIGNER, STORE (a JSON file standing in for the
// browser's storage), MODE (buy | buy_then_close | sell | sell_then_close | continue), PARAMS (JSON),
// HASH (continue: the trade's record, by the hash of its secret).
import { readFileSync, writeFileSync, existsSync } from "node:fs";
import { buy, finish, makeApi, makeStore, makeWallet, sell } from "./app.js";

const env = process.env;
const api = makeApi(env.WEB);
const cfg = await api.get("/api/config");
let chainId = "0x" + cfg.chains.bittensor.chain_id.toString(16);
const rpcOf = Object.fromEntries(Object.values(cfg.chains).map((c) => ["0x" + c.chain_id.toString(16), c.rpc]));

async function post(url, body) {
  const r = await fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  return r.json();
}
const provider = {
  async request({ method, params = [] }) {
    switch (method) {
      case "eth_requestAccounts": return (await post(env.SIGNER, { method: "eth_accounts" })).result;
      case "eth_chainId": return chainId;
      case "wallet_switchEthereumChain": chainId = params[0].chainId; return null;
      case "eth_signTypedData_v4":
      case "eth_sendTransaction": {
        const j = await post(env.SIGNER, { method, params, chainId });
        if (j.error) throw new Error(j.error);
        return j.result;
      }
      default: {
        const j = await post(rpcOf[chainId], { jsonrpc: "2.0", id: 1, method, params });
        if (j.error) throw new Error(j.error.message);
        return j.result;
      }
    }
  },
};
const storage = {
  getItem: (k) => (existsSync(env.STORE) ? JSON.parse(readFileSync(env.STORE, "utf8"))[k] ?? null : null),
  setItem: (k, v) => {
    const all = existsSync(env.STORE) ? JSON.parse(readFileSync(env.STORE, "utf8")) : {};
    all[k] = v;
    writeFileSync(env.STORE, JSON.stringify(all), { mode: 0o600 });
  },
};
const store = makeStore(storage);
const wallet = makeWallet(provider, cfg);
await wallet.connect();
const log = (m) => console.log(m);
const ctx = { api, wallet, store, log, cfg, stopAfter: env.MODE.endsWith("_then_close") ? "lock" : undefined };
let rec;
try {
  rec = env.MODE === "continue" ? await finish(store.all()[env.HASH], ctx)
    : env.MODE.startsWith("sell") ? await sell(JSON.parse(env.PARAMS), ctx) : await buy(JSON.parse(env.PARAMS), ctx);
} catch (e) {
  console.log("RESULT " + JSON.stringify({ error: String(e.message || e) }));
  process.exit(1);
}
const { secret, ...shown } = rec;
console.log("RESULT " + JSON.stringify(shown));
