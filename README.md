# nowdus

**Buy Gamma on any Bittensor subnet with the coins you already have.**

Gamma is the credit a subnet takes for its service. nowdus lets people and AI agents outside Bittensor buy it directly. Pay USDC, USDT, DAI, ETH or BNB on Base, Arbitrum or BNB Chain. The Gamma lands in your deposit on the subnet you pick, ready for your hotkey to spend.

- **No TAO needed.** You don't need an exchange, a bridge or a Bittensor account to fund first.
- **One signature.** USDC on Base or Arbitrum takes one signature and no gas.
- **Any subnet.** Pick it by number. Every subnet that turns Gamma on is open.
- **Nobody holds your money.** Each trade settles with two hash locks ([how](#how-it-settles)).

The same route also buys a subnet's alpha, staked with its best-paying validator, or TAO. It sells alpha or TAO back for coins too.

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

## How it settles

The buyer and a filler each lock their own funds under one hash, made from two secrets, one each. The buyer reveals its secret only after the filler's lock is final. Any lock that is never completed refunds after its deadline.

- **Fillers** are the subnet's miners. They quote on each order, the best quote wins, and they fill it with their own funds.
- **Validators** check every fill on both chains and score fillers by their prices.

> **Status: prototype.** It runs on local chains and public testnets with test coins. Contracts, chain ids and limits will change.

## Layout

| Path | What it holds |
|---|---|
| `contracts/` | The hash-lock contracts (`HashEscrow` on EVM chains, `HashPayIn` on Bittensor's EVM) and their Foundry tests |
| `services/` | The gateway, filler, validator, keeper, website server, CLI and MCP server |
| `web/` | The website: trade page, activity and developer docs |
| `scripts/` | Local stack, testnet setup, and the end-to-end step and scenario tests |
| `config/` | Network settings for local runs and testnets |
| `docs/` | Guides for [agents](docs/agents.md), [miners](docs/miners.md) and [validators](docs/validators.md) |
| `packaging/` | The `nowdus` client package ([README](packaging/README.md)) |
