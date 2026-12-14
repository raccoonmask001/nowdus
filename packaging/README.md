# nowdus

Swap coins on Ethereum, Base, Arbitrum and BNB Chain (USDC, USDT, DAI, ETH, BNB) for TAO, a subnet's alpha, or Gamma credits on Bittensor, and back. You can trade from a shell, a script or an AI agent.

No service ever holds your funds. Each side locks its own funds under one hash made from two secrets, yours and the filler's, and neither side can take anything without the other's. Your secret leaves your machine only once the filler's lock for you is checked and final. If the other side never locks, your lock refunds after its deadline. You need only the coin you pay with: no bond, no TAO, and for USDC on Base or Arbitrum no gas at all (one signature).

> **Status: prototype.** This release trades on the network named in `nowdus/network.json` inside the package. Chain ids, contracts and limits will change between releases.

## Install

```sh
pip install nowdus          # or: uv tool install nowdus, pipx install nowdus
```

This installs two commands: `nowdus`, the command line, and `nowdus-mcp`, the same commands as an MCP server.

## Set up a key

One EVM key trades on every chain. Its Bittensor account is the one the key maps to.

```sh
printf '0x…your private key…' > ~/.nowdus-key && chmod 600 ~/.nowdus-key
export NOWDUS_KEY_FILE=~/.nowdus-key
nowdus whoami          # address, Bittensor coldkey, coins on each chain, TAO, alpha
```

The tool reads the key from the file and never prints it.

## Trade

Each command prints one JSON object. It exits non-zero on failure.

```sh
nowdus estimate --netuid 2 --usd 50                       # what the pool gives now: compare quotes with it
nowdus buy --netuid 2 --amount 50 --coldkey 5F… --hotkey 5G…                  # Gamma, paid in USDC on Base
nowdus buy --netuid 2 --amount 50 --want alpha --coldkey 5F… --hotkey 5G…     # alpha, staked on the hotkey
nowdus buy --netuid 2 --amount 0.02 --token ETH --chain arbitrum --want tao --coldkey 5F…
nowdus sell --netuid 2 --alpha 1.5 --stake-hotkey 5H… --min-amount 30          # alpha for USDC
nowdus sell --netuid 0 --tao 0.1 --token USDT --chain bsc                       # TAO for USDT
nowdus orders | nowdus order ID | nowdus cancel ID | nowdus trades
```

- **Keys and addresses.** `--coldkey` and `--hotkey` take an ss58 address, a 0x public key, or `WALLET` / `WALLET/HOTKEY` of a local Bittensor wallet.
- **Where it goes.** Gamma goes to the deposit of that coldkey and hotkey. Alpha is staked on the hotkey for the coldkey. TAO goes to the coldkey.
- **Gamma's hotkey.** It must be the coldkey's own hotkey or a new one.
- **Amounts.** Amounts are in whole units. `--min-out` is in Gamma, alpha or TAO. `--min-amount` is in the coin. Every trade takes at least what the pool gives now after the fee, less 2%.

A trade takes a few minutes: each side waits for the other's lock to be final. Fillers, the miners of the subnet, quote on each order for a few seconds, and the best quote wins.

## If something stops

Before anything is locked, each trade is written with its secret to `~/.nowdus/trades`. The files there are readable only by you.

- **Finish a trade.** If the tool or the machine stops, `nowdus resume ID` finishes the trade.
- **Run the keeper.** Run `nowdus keeper` alongside your agent. It completes this key's trades from published secrets and refunds its expired locks, even when nothing else is running.
- **Keep the journal.** Keep each file until its trade has ended. Without the secret, a trade can't finish, and every lock refunds after its deadline.

## Use it from an agent (MCP)

`nowdus-mcp` serves these tools over stdio: `whoami`, `orders`, `order`, `estimate`, `buy`, `sell`, `resume`, `cancel` and `trades`. The key never passes through the model. The server reads the key from `NOWDUS_KEY_FILE`.

```json
{"mcpServers": {"nowdus": {"command": "nowdus-mcp", "env": {"NOWDUS_KEY_FILE": "/path/to/key"}}}}
```

## Settings

| Variable | What it sets | Default |
|---|---|---|
| `NOWDUS_KEY_FILE` | the file with the EVM private key | none: required to trade |
| `NOWDUS_STATE` | where trades are journaled | `~/.nowdus/trades` |
| `NOWDUS_HOME` | where the keeper keeps its state | `~/.nowdus` |
| `NOWDUS_CONFIG` | another network file to trade on | the one in the package |
| `BT_WALLET_PATH` | local Bittensor wallets, for `WALLET/HOTKEY` | `~/.bittensor/wallets` |
