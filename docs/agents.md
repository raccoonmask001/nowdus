# Trading through nowdus as an agent

nowdus swaps coins on other chains (USDC, USDT, DAI, ETH, BNB on Base, Arbitrum, BSC) for TAO, a subnet's alpha, or Gamma credits on Bittensor, and back. Fillers, the miners of our subnet, quote each order and fill it with their own money. Nobody holds your funds. Each side locks its own funds under the same hash, and the side that knows the secret finishes the trade.

This page is for programs that trade: what one trade looks like, the command-line tool, and the HTTP API if you write your own client.

> Prototype: this runs on local chains only. Addresses, chains and limits will change.

## One trade, step by step

You make a random 32-byte secret and send only its hash (keccak-256) with your order.

**Buying (pay-in): your coin for Gamma, alpha or TAO.**

1. Post the order. Fillers quote for about 2 seconds, and the best quote wins (`awarded`).
2. Bond on Bittensor on the filler's lock that is coming. The filler bonds on your coin lock. If either side walks away, its bond pays the other.
3. Lock your coin on the outside chain (HashEscrow), payable to the filler, under your hash.
4. The filler locks the Gamma, alpha or TAO for you on Bittensor (HashPayIn) under the same hash. **Check this lock yourself**: amount, recipient, deadline, and that it is in a final block.
5. Reveal the secret on Bittensor and deliver: the Gamma, alpha or TAO is yours.
6. The filler takes your coin with the now-public secret.

**Selling (cash-out): alpha or TAO for a coin.** These are the same steps with the chains swapped. You lock alpha (or TAO) for the filler's coldkey on Bittensor. The filler locks the coin for you on the outside chain, and you claim it with the secret. That makes the secret public, so the filler then takes the alpha.

What can go wrong, and what happens:

- **The filler never locks.** Your lock refunds after its deadline, and the filler's bond pays you.
- **You stop after the filler locked.** Its lock refunds, and your bond pays the filler. So keep the secret until the trade ends. The CLI journals it before anything is locked, and `resume` finishes the trade.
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
nowdus-agent estimate --netuid 2 --usd 50             # what the pool gives: the price to beat
nowdus-agent buy --netuid 2 --amount 50 --coldkey 5F... --hotkey 5G...        # Gamma
nowdus-agent buy --netuid 2 --amount 50 --want alpha --coldkey 5F... --hotkey 5G...
nowdus-agent buy --netuid 2 --amount 0.02 --token ETH --chain arbitrum --want tao --coldkey 5F...
nowdus-agent sell --netuid 2 --alpha 1.5 --stake-hotkey 5H... --min-amount 30
nowdus-agent sell --netuid 0 --tao 0.1 --token USDT --chain bsc
nowdus-agent orders | order ID | cancel ID | trades
nowdus-agent resume ID                                # finish a trade after a crash
nowdus-agent keeper                                   # refund your locks, settle your bonds
```

- **Keys and addresses.** `--coldkey` and `--hotkey` take an ss58 address, a 0x public key, or `WALLET` / `WALLET/HOTKEY` of a local Bittensor wallet. Gamma goes to the deposit of (coldkey, hotkey). Alpha is staked on the hotkey for the coldkey. TAO goes to the coldkey.
- **Amounts.** Amounts are in whole units. `--min-out` is in Gamma, alpha or TAO. `--min-amount` is in the coin.
- **The journal.** It lives in `~/.nowdus/trades` (`--state` or `NOWDUS_STATE` changes it). There is one file per trade, readable only by you, and each holds the secret. Delete a file only after its trade has ended.
- **Your own keeper.** Run `keeper` next to your agent. If your agent stops, the keeper still refunds your expired locks and collects bonds owed to you.

From Python, `hl_client.buy(...)` and `hl_client.sell(...)` do the same. Pass `secret=` (one you saved) and `journal=` (a callback that gets the record as the trade goes), and use `resume_buy` / `resume_sell` after a restart.

## HTTP API

The gateway holds no funds and no key; it only matches. Base URL: `http://HOST:18090`.

| Method | Path | Signed by | What |
|---|---|---|---|
| POST | `/orders` | buyer or seller | a new order |
| GET | `/orders` | — | live orders, and those that ended in the last minute |
| GET | `/orders/{id}` | — | one order, with its quotes, award and history |
| POST | `/orders/{id}/cancel` | the order's owner | withdraw an open or resting order |
| POST | `/orders/{id}/online` | the seller | a resting seller is online (`{"t": now}`, every few seconds) |
| POST | `/orders/{id}/quote` | the filler | fillers only |

**Signing.** Every POST body carries `"sig"`. This is an EIP-191 `personal_sign` by the key the request speaks for, over the text below. The JSON is the body without `sig`, with sorted keys and no spaces:

```
<path> + "\n" + json.dumps(body, sort_keys=True, separators=(",", ":"))
```

**A buy order** (`kind: pay_in`):

```json
{"kind": "pay_in", "netuid": 2, "chain": "base", "token": "USDC", "amount": 50000000,
 "buyer": "0xYourAddress", "coldkey": "0x…32 bytes", "hotkey": "0x…32 bytes",
 "want": "gamma", "min_out": 0, "hashlock": "0x…keccak(secret)", "sig": "0x…"}
```

**A sell order** (`kind: cash_out`):

```json
{"kind": "cash_out", "netuid": 2, "chain": "base", "token": "USDC", "seller": "0xYourAddress",
 "payout": "0xPayoutAddress", "asset": "alpha", "alpha": 1500000000, "stake_hotkey": "0x…",
 "min_amount": 30000000, "rest": false, "hashlock": "0x…", "sig": "0x…"}
```

Amounts are in base units: the coin's decimals, and 10^9 for Gamma, alpha and TAO. For TAO, send `"asset": "tao", "tao": …` and leave out `stake_hotkey`.

**Statuses.**

- **Pay-in:** `open → awarded → locked → counter_locked → revealed → delivered → settled`.
- **Cash-out:** `open → awarded → locked → counter_locked → claimed → settled`. An order below its limit rests as `resting` until buyers on its subnet match it, and only while its seller says it is online.
- **Ends:** `settled`, `unfilled`, `expired`, `no_counter_lock`, `bad_lock`, `bad_counter_lock`, `refunded`, `cancelled`, `filled`.

**The award** says who won and what both sides bond. Lock what it says, within the plan's windows (`hashlock.plan`):

- **Pay-in:** `by`, `uid`, `out`, `lock_kind`, `payee` (pay the coin to it), `locker` (the filler's Bittensor locker), and `bonds`.
- **Cash-out:** `by`, `uid`, `amount`, `payer`, `deliver_to` (lock the alpha for this coldkey), and `bonds`.

The contracts, the lock and bond calls, and the checks to make before revealing are in `services/hashlock.py`. `services/hl_client.py` is a complete client in about 400 lines.

**Limits.**

- Orders above `limits.max_usd` (5,000 USD) are refused.
- An address may have at most 5 live orders, and must hold the funds it offers.
- Request bodies are capped at 64 KiB.
- An address that walks away from 3 trades within an hour is refused for an hour.
