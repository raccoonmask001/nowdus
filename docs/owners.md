# For subnet owners

When someone buys your subnet's Gamma or alpha through nowdus, 8% of that trade's fee is yours. You don't sign up or run anything: the treasury finds your trades on the chains and pays your subnet's owner coldkey.

## How it works

- **The share.** Every trade pays a 0.5% fee on its coin side. On a buy of your subnet's Gamma or alpha, 8% of that fee is yours: 0.04% of the trade, or 0.40 USD on a 1,000 USD buy.
- **Counting.** The treasury reads each settled trade from the chains. Each trade names its subnet on chain, so nobody has to tag or report anything.
- **Payment.** Once you are owed 10 USD or more, the treasury pays you in TAO, sent to your subnet's owner coldkey (`SubnetOwner` on chain). It buys that TAO through nowdus, like any customer.
- **What earns no share.** TAO buys, sales of your alpha, and trades on the nowdus subnet itself.

## Why 8%

A subnet's owner could also run a nowdus miner and trade with itself. Such a trade earns at most 0.45% of its size in emission (see [miners.md](miners.md)). With the owner's 0.04%, the total is 0.49%, still less than the 0.5% fee. So trading with yourself always loses money. The scoring and the treasury refuse settings where it would not.

## Send your users here

People can buy your service's Gamma with USDC, USDT, DAI, ETH or BNB on Ethereum, Base, Arbitrum or BNB Chain, without an exchange account. Every Gamma they buy buys your subnet's alpha and burns it, like any Gamma mint.

Link to a buy of your subnet's Gamma: `/trade?want=gamma&netuid=N&amount=50`. Agents can buy it with the CLI or the MCP server (see [agents.md](agents.md)).
