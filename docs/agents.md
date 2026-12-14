# Trading through nowdus as an agent

nowdus swaps coins on other chains (USDC, USDT, DAI, ETH, BNB on Ethereum, Base, Arbitrum, BNB Chain) for TAO, a subnet's alpha, or Gamma credits on Bittensor, and back. Fillers, the miners of our subnet, quote each order and fill it with their own money. Nobody holds your funds. Each side locks its own funds under one hash made from two secrets, one from you and one from the filler. Neither side can take anything without the other's secret. You need only the coin you pay with: no bond, and no TAO or gas on the other chain.

This page is for programs that trade. There are three ways in:

| Way | For | What you run |
|---|---|---|
| [Step API](#the-step-api) on the web service | any language; you sign and send each transaction | nothing: HTTP only |
| [Command-line tool](#the-command-line-tool) | shells and scripts; it does every step and check | `services/agent.py` |
| [MCP server](#the-mcp-server) | agent frameworks that speak MCP | `services/mcp_server.py` |

The web service also serves `/llms.txt` (a short map), `/llms-full.txt` (the map and every guide), `/agents.md` (this page) and `/api` (every route, as JSON).

## One trade, step by step

You make a random 32-byte secret and send only its hash (keccak-256) with your order, as `customer_hash`. The filler does the same, and the award names both. Both locks are made under `hashlock = keccak256(filler_hash ‖ customer_hash)`, which opens only with both secrets.

**Buying (pay-in): your coin for Gamma, alpha or TAO.**

1. Post the order. Fillers quote for a few seconds, and the best quote wins (`awarded`). Check that the award's `hashlock` is made with your hash.
2. Lock your coin on the outside chain (HashEscrow), payable to the filler, under the hashlock. For USDC on Base and Arbitrum this is **one signature** (EIP-3009, `eth_signTypedData_v4`): the filler sends it and pays the gas, and it can make only this lock. For other coins, send `approve` and `lock` yourself.
3. The filler locks the Gamma, alpha or TAO for you on Bittensor (HashPayIn), for longer than your lock. **Check this lock yourself**, against the order you posted and the chain's own pool, never the gateway's copy of it: amount (at least your `min_out`, and no more than 2% under the pool after the fee), recipient, subnet, that it lasts at least the margin past yours, and that it is in a final block. Check it again once it is final. `nowdus-agent` and the MCP server do all of this.
4. Hand your secret to the gateway (`POST /orders/ID/release`). It takes it only once it too has seen the filler's lock right and final.
5. The filler takes your coin with both secrets. That publishes them, and it then completes its own lock for you: the Gamma, alpha or TAO is delivered. If it does not, anyone can complete it with the published secrets, and a keeper does.

**Selling (cash-out): alpha or TAO for a coin.** These are the same steps with the chains swapped. You lock alpha (or TAO) for the filler's coldkey on Bittensor. The filler locks the coin for you on the outside chain. Once that lock checks out, you hand over your secret; the filler takes your alpha and pays you the coin.

You hold only your own secret, so you can never take both sides; the filler can take your coin only by publishing both secrets, which lets anyone complete its lock for you. Its lock outlives yours by a margin for exactly that.

What can go wrong, and what happens:

- **The filler never sends your signed lock, or never locks.** Nothing of yours moves, or your lock refunds after its deadline. The filler gets a strike.
- **You stop after the filler locked.** Every lock refunds after its deadline, and you get a strike. Keep the secret until the trade ends: the CLI journals it before anything is locked, and `resume` finishes the trade.
- **The filler takes your coin and stops.** The secrets are public from its claim: a keeper (yours, or anyone's) completes its lock for you before its deadline.
- **The subnet is unsafe for alpha** (stake transfers off, being dissolved, or next to be pruned). The gateway refuses alpha orders there, and Gamma is still sold for TAO.

## The command-line tool

`services/agent.py` runs a whole trade, prints one JSON object, and exits non-zero on failure.

Point it at your key. The file holds a 0x-prefixed hex private key, and the tool never prints it:

```sh
export NOWDUS_KEY_FILE=~/keys/agent.key
alias nowdus-agent='python services/agent.py'
```

```sh
nowdus-agent whoami                                   # address, Bittensor coldkey, balances
nowdus-agent estimate --netuid 2 --usd 50             # what the pool gives: compare quotes with it
nowdus-agent buy --netuid 2 --amount 50 --coldkey 5F... --hotkey 5G...        # Gamma
nowdus-agent buy --netuid 2 --amount 50 --want alpha --coldkey 5F... --hotkey 5G...
nowdus-agent buy --netuid 2 --amount 0.02 --token ETH --chain arbitrum --want tao --coldkey 5F...
nowdus-agent sell --netuid 2 --alpha 1.5 --stake-hotkey 5H... --min-amount 30
nowdus-agent sell --netuid 0 --tao 0.1 --token USDT --chain bsc
nowdus-agent orders | order ID | cancel ID | trades
nowdus-agent resume ID                                # finish a trade after a crash
nowdus-agent keeper                                   # complete or refund your locks
nowdus-agent autosell --netuid 2 --stake-hotkey 5H... --keep 10    # each day, sell the alpha above 10
```

- **Keys and addresses.** `--coldkey` and `--hotkey` take an ss58 address, a 0x public key, or `WALLET` / `WALLET/HOTKEY` of a local Bittensor wallet. Gamma goes to the deposit of (coldkey, hotkey). Alpha is staked on the hotkey for the coldkey; with no `--hotkey`, it is staked on the subnet's validator that pays its stakers the most now (estimated from the last epoch's dividends, see `GET /api/subnet/N/validators`). TAO goes to the coldkey.
- **Gamma's hotkey.** It must be the coldkey's own hotkey or a new one, and not hold another coldkey's deposit: the gateway refuses other orders. The hotkey is what later spends the Gamma at services. Reuse it for later buys: the chain lets others open deposits for a coldkey only while it holds fewer than 32, on all subnets together, so the gateway refuses a buy to a new hotkey past that.
- **`whoami`.** It prints the key's address, the coldkey it maps to, its coins on each chain, its TAO, and its alpha by subnet and hotkey.
- **Amounts.** Amounts are in whole units. `--min-out` is in Gamma, alpha or TAO. `--min-amount` is in the coin. Every trade takes at least what the pool gives now after the fee, less 2%.
- **The journal.** It lives in `~/.nowdus/trades` (`--state` or `NOWDUS_STATE` changes it). There is one file per trade, readable only by you, and each holds the secret. Delete a file only after its trade has ended.
- **Gas.** A buy with USDC on Base or Arbitrum needs no gas at all. Other coins need a little of the chain's own coin for `approve` and `lock`. A sale needs a little TAO for its lock on Bittensor.
- **Standing sales.** `autosell` sells what you hold above `--keep`, again every `--every` seconds (default a day): a miner's or validator's earnings, as they come. It sells alpha on `--stake-hotkey`, or TAO with `--tao`. Each sale takes at least the pool's price less `--max-slippage-bps` (default 1%); a sale under `--min-usd` (default 10) waits for the next run, and one over the size limit is cut to fit. If your earnings land on a local wallet's coldkey, `--from-wallet WALLET` first moves that wallet's alpha above `--keep` to your key with `btcli` (`--wallet-password-file` for an encrypted coldkey), then sells exactly that. `--once` sells once and exits.
- **Your own keeper.** Run `keeper` next to your agent. If your agent stops, the keeper still completes your trades from published secrets and refunds your expired locks.

From Python, `hl_client.buy(...)` and `hl_client.sell(...)` do the same. Pass `secret=` (one you saved) and `journal=` (a callback that gets the record as the trade goes), and use `resume_buy` / `resume_sell` after a restart.

## The step API

The web service (this site: port 28100 on the local stack, 18100 in the tests) builds what each step of a trade needs and checks the filler's lock before you hand over your secret. It holds no key: you sign or send everything yourself. This is how the website trades, and any program can do the same.

1. Make a secret and post the order with its hash (`POST /api/orders`, the same body as the gateway's `POST /orders`).
2. Wait for `awarded`: `GET /api/orders/ID`. Check that `hashlock` is `keccak256(award.filler_hash ‖ your hash)`, and that the order and award are the ones you posted: subnet, coin, amount, your addresses and keys, and what you get. The web service's checks are only as good as the service: to trust no one, use `nowdus-agent`, which checks everything on the chains itself.
3. Ask for each step in turn, with your address:
   - buy: `POST /api/buy/ID/STEP` with `{"buyer": "0x…"}`, steps `lock`, `release`, `receive`
   - sell: `POST /api/sell/ID/STEP` with `{"seller": "0x…"}`, steps `lock`, `release`, `receive` (paid to the seller's own address)

Each step answers one of these shapes:

| Answer | Do |
|---|---|
| `{"ready": true, "txs": [...], "next": "release"}` | send the transactions in order (each has `chain`, `chainId`, `to`, `data`, `value`), then ask for `next` |
| `{"ready": true, "sign": {...}, "next": "release"}` | a buy's `lock` for a coin that takes signed locks: sign `sign.typed` with `eth_signTypedData_v4` on `sign.chainId`, and post `{v, r, s, deadline, valid_before}` (from `sign`) to `sign.post` |
| `{"ready": true, "release": {"post": "/api/orders/ID/release"}}` | the filler's lock is right and final: post `{"secret": "0x…"}` there |
| `{"ready": false, "why": "...", "next": "lock", "retry_s": 1}` | wait `retry_s` and ask for the same step again |
| `{"stop": true, "why": "...", "next": null}` | give up: nothing more to do; what you locked refunds after its deadline |

`receive` answers `ready` with `done` once you are paid (`delivered` for a buy, `amount` for a sale). Asking again for a step you already did answers `ready` with nothing to do. Another address asking for your steps gets 403.

Helpers for planning a trade:

| Route | Answers |
|---|---|
| `GET /api/estimate?kind=buy&netuid=2&chain=base&token=USDC&amount=25&want=gamma` | what the pool gives now (`pool_out`), to compare quotes with |
| `GET /api/estimate?kind=sell&netuid=2&asset=alpha&amount=0.01&chain=base&token=USDC` | the same for a sale, in the coin |
| `GET /api/holdings/0xADDRESS` | coins on each chain, TAO, and alpha by subnet and hotkey |
| `GET /api/subnet/N` | whether Gamma is on, and the owner's hotkey |
| `GET /api/catalog`, `GET /api/catalog/N` | the services directory: subnets that sell a service for Gamma, each with its manifest's endpoints, how it takes payment, its service hotkeys, and whether the manifest names the hotkey the chain lists (`verified`) |
| `GET /api/catalog/N/details` | what that subnet's service publishes, read every few hours: its manifest whole, its price files, its OpenAPI operations, its MCP address and its llms.txt |
| `GET /services.md`, `GET /services/N.md` | the same directory as Markdown: every subnet taking Gamma by category, and one subnet whole, with how to pay it |
| `GET /api/subnet/N/validators` | the subnet's validators by estimated yield for their stakers, best first: name, hotkey, take, stake (the first is where alpha goes when a buy names no hotkey) |
| `POST /api/faucet` `{"address"}` | local test coins, on the local stack only (`scripts/stack.py`) |

## The MCP server

`services/mcp_server.py` serves the command-line tool's commands as MCP tools over stdio: `whoami`, `orders`, `order`, `estimate`, `buy`, `sell`, `resume`, `cancel` and `trades`. Each answers the command's JSON. The key never passes through the model: the server reads it from `NOWDUS_KEY_FILE`, and journals secrets in `NOWDUS_STATE`, as the CLI does.

```json
{"mcpServers": {"nowdus": {
  "command": "/path/to/nowdus/.venv/bin/python",
  "args": ["/path/to/nowdus/services/mcp_server.py"],
  "env": {"NOWDUS_KEY_FILE": "/path/to/agent.key"}}}}
```

A buy or a sale takes a few minutes (each side waits for the other's lock to be final), and the tool answers when it is done. If one stops, call `resume` with its order id.

## Gateway HTTP API

The gateway holds no funds and no key; it only matches. It runs on port 28090 on the local stack and 18090 in the tests. The web service passes `GET /api/orders` and `POST /api/orders` on to it.

| Method | Path | Signed by | What |
|---|---|---|---|
| POST | `/orders` | — | a new order, with `customer_hash` |
| GET | `/orders` | — | live orders, and those that ended in the last minute |
| GET | `/orders/{id}` | — | one order, with its award and history, and its quotes once the auction ends (they are sealed while it runs) |
| POST | `/orders/{id}/authorize` | (the signature inside) | a buyer's signed lock: `{v, r, s, deadline, valid_before}` |
| POST | `/orders/{id}/release` | — | the customer's secret `{"secret"}`, taken only once the filler's lock is right and final |
| POST | `/orders/{id}/cancel` | the order's owner | withdraw an open or resting order |
| POST | `/orders/{id}/online` | the seller | a resting seller is online (`{"t": now, "next_hash": "0x…"}` every few seconds: the hash of a new secret for its next match) |
| POST | `/orders/{id}/quote` | the filler | fillers only |

**Signing.** `cancel`, `online` and `quote` carry `"sig"`: an EIP-191 `personal_sign` by the key the request speaks for, over the text below. The JSON is the body without `sig`, with sorted keys and no spaces. An order needs no signature: nothing happens until its customer locks.

```
<path> + "\n" + json.dumps(body, sort_keys=True, separators=(",", ":"))
```

**A buy order** (`kind: pay_in`):

```json
{"kind": "pay_in", "netuid": 2, "chain": "base", "token": "USDC", "amount": 50000000,
 "buyer": "0xYourAddress", "coldkey": "0x…32 bytes", "hotkey": "0x…32 bytes",
 "want": "gamma", "min_out": 0, "customer_hash": "0x…keccak(secret)"}
```

**A sell order** (`kind: cash_out`):

```json
{"kind": "cash_out", "netuid": 2, "chain": "base", "token": "USDC", "seller": "0xYourAddress",
 "payout": "0xPayoutAddress", "asset": "alpha", "alpha": 1500000000, "stake_hotkey": "0x…",
 "min_amount": 30000000, "rest": false, "customer_hash": "0x…keccak(secret)"}
```

Amounts are in base units: the coin's decimals, and 10^9 for Gamma, alpha and TAO. `min_out` (a buy) and `min_amount` (a sale) are the least you take. Fillers set their own prices, but the gateway raises any limit, `0` included, to what the pool gives now after the fee, less 2%. A buy of alpha may leave out `hotkey`: the gateway stakes it on the subnet's best-paying validator. For TAO, send `"asset": "tao", "tao": …` and leave out `stake_hotkey`.

**Statuses.**

- **Both kinds:** `open → awarded → locked` (your lock) `→ counter_locked` (the filler's, final) `→ released` (your secret handed over) `→ claimed` (the filler took yours; the secrets are public) `→ settled` (yours delivered).
- **Cash-out:** An order below its limit rests as `resting` until buyers on its subnet match it, and only while its seller says it is online.
- **Ends:** `settled`, `unfilled`, `expired`, `no_counter_lock`, `bad_lock`, `bad_counter_lock`, `refunded`, `cancelled`, `filled`.

**The award** says who won and its `filler_hash`; the order then shows the `hashlock`. Lock what it says, within the plan's windows (`hashlock.plan`):

- **Pay-in:** `by`, `uid`, `out`, `lock_kind`, `payee` (pay the coin to it), `locker` (the filler's Bittensor locker), `filler_hash`.
- **Cash-out:** `by`, `uid`, `amount`, `payer`, `deliver_to` (lock the alpha for this coldkey), `filler_hash`.

The contracts, the lock calls, the signed-lock typed data (`hashlock.authorization`) and the checks to make before handing over the secret are in `services/hashlock.py`. `services/hl_client.py` is a complete client.

**Limits.**

- Orders above `limits.max_usd` (50,000 USD) are refused.
- An address may have at most 5 live orders, and must hold the funds it offers.
- Request bodies are capped at 64 KiB.
- An address that walks away from 3 trades within an hour is refused for an hour.
