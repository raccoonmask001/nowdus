// The developers page: fills in this host's real chain id in the sample answer.
import { $$, config } from "/assets/site.js";

config().then((cfg) => {
  const base = cfg.chains.base;
  if (!base) return;
  for (const s of $$(".code .s")) if (s.textContent === '"0x2105"') s.textContent = `"0x${base.chain_id.toString(16)}"`;
});
