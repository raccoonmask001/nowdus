# nowdus

A Bittensor subnet for cross-chain swaps. Coins on Base, Arbitrum and BNB Chain (USDC, USDT, DAI, ETH, BNB) go to TAO, a subnet's alpha, or Gamma credits on Bittensor, and back.

No key can take customer funds. Each side locks its own funds under one hash made from two secrets, the customer's and the filler's. The customer reveals its secret only once the filler's lock is final. If either side never locks, every lock refunds after its deadline. Customers need only the coin they pay with: they post no bond, and paying USDC on Base or Arbitrum takes one signature and no gas.

- **Fillers** (miners) quote each order and fill it with their own funds.
- **Validators** read both chains, check each fill, and score fillers by their prices.

> **Status: prototype.** It runs on local chains and public testnets. Contracts, chain ids and limits will change.

## Layout

| Path | What it holds |
|---|---|
| `contracts/` | The hash-lock contracts (`HashEscrow` on EVM chains, `HashPayIn` on Bittensor's EVM) and their Foundry tests |
| `services/` | The gateway, filler, validator, keeper, website server, and the `nowdus` CLI and MCP server |
| `web/` | The website: trade page, activity and developer docs |
| `scripts/` | Local stack, testnet setup, and the end-to-end step and scenario tests |
| `config/` | Network settings for local runs and testnets |
| `docs/` | Guides for [agents](docs/agents.md), [miners](docs/miners.md) and [validators](docs/validators.md) |
| `packaging/` | The `nowdus` client package ([README](packaging/README.md)) |
