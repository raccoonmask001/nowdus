# nowdus

**Buy Gamma, alpha or TAO on any Bittensor subnet with the coins you already have.**

nowdus lets people and AI agents outside Bittensor use any subnet directly. Pay USDC, USDT, DAI, ETH or BNB on Ethereum, Base, Arbitrum or BNB Chain, and get:

- **Gamma**, the credit a subnet takes for its service. It lands in your deposit on that subnet, ready for your hotkey to spend.
- **Alpha**, the subnet's token. It's staked with the subnet's best-paying validator, or one you pick.
- **TAO**, sent to your coldkey.

Why it's easy:

- **No TAO to start.** You don't need an exchange, a bridge or a Bittensor account to fund first.
- **One signature.** USDC on Base or Arbitrum takes one signature and no gas.
- **Any subnet.** Pick it by number. Gamma works on every subnet that turns it on.
- **Nobody holds your money.** Each trade settles with two hash locks ([how](#how-it-settles)).

You can sell alpha or TAO back for coins the same way.

## For agents

An agent with an EVM key can pay for a subnet's service on its own, with no human and no TAO.

```sh
export NOWDUS_KEY_FILE=~/keys/agent.key
python services/agent.py buy --netuid 2 --want gamma --amount 50 --coldkey 5F… --hotkey 5G…   # 50 USDC on Base → Gamma on subnet 2
```

- **Command line:** `services/agent.py`
- **MCP server:** `services/mcp_server.py`
- **Step API:** HTTP, for any language
- **Guides:** `/llms.txt` on the website, and the [agents guide](docs/agents.md)

## For people

The website does the same in a browser: connect a wallet, pick a subnet, and sign once. It runs from `services/web.py`, with pages in `web/`.

![A settled buy on the trade page: 10 USDC on Base for 1.5303 alpha on subnet 703, with one signature and no gas](docs/images/trade.png)

## How it settles

The buyer and a filler each lock their own funds under one hash, made from two secrets, one each. The buyer reveals its secret only after the filler's lock is final. Any lock that is never completed refunds after its deadline.

- **Fillers** are the subnet's miners. They quote on each order, the best quote wins, and they fill it with their own funds.
- **Validators** check every fill on both chains and score fillers by their prices.
- **Fees.** Each trade pays 0.5%. On a buy of a subnet's Gamma or alpha, 8% of the fee goes to that subnet's owner. The rest buys our subnet's alpha (`services/treasury.py`).

> **Status: prototype.** It runs on local chains and public testnets with test coins. Contracts, chain ids and limits will change.

## Layout

| Path | What it holds |
|---|---|
| `contracts/` | The hash-lock contracts (`HashEscrow` on EVM chains, `HashPayIn` on Bittensor's EVM) and their Foundry tests |
| `services/` | The gateway, filler, validator, keeper, website server, CLI and MCP server |
| `web/` | The website: trade page, activity and developer docs |
| `scripts/` | Local stack, testnet setup, and the end-to-end step and scenario tests |
| `config/` | Network settings for local runs and testnets |
| `docs/` | Guides for [agents](docs/agents.md), [miners](docs/miners.md), [validators](docs/validators.md) and [subnet owners](docs/owners.md) |
| `packaging/` | The `nowdus` client package ([README](packaging/README.md)) |
