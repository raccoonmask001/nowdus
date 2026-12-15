# nowdus: what is built, and where it stands

As of 15 December 2026 (commit `26de049`). For the day-by-day log of every step, see [REPORT.md](REPORT.md).

## In short

nowdus is a Bittensor subnet for cross-chain swaps. People and AI agents pay with coins they already hold on Ethereum, Base, Arbitrum or BNB Chain. They get Gamma, alpha or TAO on any subnet. They can also sell alpha or TAO back for coins.

- **No custody.** Every trade settles with two hash locks, one on each chain. No key, ours included, can move a customer's funds.
- **Customers need only the coin they pay with.** They need no TAO and post no bond. For USDC on Base or Arbitrum, a buy takes one signature and no gas.
- **Miners are fillers.** They quote each order, fill the orders they win with their own funds, and earn emission for every trade they settle.

**Status:** a working prototype. It passes every local end-to-end test, and runs on public testnets with test coins. It is not on mainnet. A third contract review (December 15) found 5 issues that are not fixed yet ([Open items](#open-items)).

## What a customer can do

| Pay with | On | Get | Where it lands |
|---|---|---|---|
| USDC, USDT, DAI, ETH, BNB | Ethereum, Base, Arbitrum, BNB Chain | **Gamma** | A Gamma deposit on the chosen subnet, ready for the customer's hotkey to spend |
| the same | the same | **Alpha** | Staked with the subnet's best-paying validator, or one the customer picks |
| the same | the same | **TAO** | The customer's coldkey |
| Alpha or TAO | Bittensor | **USDC, USDT, …** | The customer's address on the chosen chain |

- Any subnet works. Each order names its subnet, one contract serves them all, and a subnet's owner has to do nothing.
- Gamma works where the subnet's owner has turned it on. Alpha and TAO work on every subnet.
- There are three ways in:
  - **The website.** People connect a wallet and sign.
  - **A command-line tool.** It resumes after a crash.
  - **An MCP server and an HTTP step API.** These are for agents, in any language.
- **Services directory.** The website also lists the services that take Gamma, read from the chain and each service's own manifest.

## How a trade settles

1. **Two secrets.** The customer and the winning filler each make a secret and share only its hash. Both locks open only with both secrets.
2. **The customer locks first.** For USDC this is one signature, which the filler sends and pays the gas for.
3. **The filler locks second, and for longer.** Its lock lasts until the customer's deadline plus a safety margin.
4. **The customer checks the filler's lock itself.** It checks the terms, the deadline and that the block is final. Then it hands over its secret.
5. **The filler claims the customer's coin with both secrets.** That claim makes both secrets public. Anyone can then complete the filler's lock for the customer: the filler, a keeper, or the customer's own client.

Any lock that is never completed goes back to whoever made it after its deadline.

| If this party stops | Customer | Filler |
|---|---|---|
| Filler never locks | Nothing moved, or the coin comes back after its deadline | A strike |
| Filler locks wrong terms | Keeps its secret; the coin comes back | Lock comes back; a strike |
| Filler takes the coin and stops | Completed from the public secrets | A strike; it gains nothing |
| Customer walks away | Coin comes back; a strike | Lock comes back; it loses only time |

Three strikes within an hour shut an address out for an hour.

## The parts

| Part | Files | What it does |
|---|---|---|
| Escrow contract | `contracts/src/HashEscrow.sol` (253 lines) | Holds the customer's or filler's coin on Ethereum, Base, Arbitrum and BNB Chain. It is the same bytecode on every chain. It keeps the 0.75% fee for one treasury address. |
| Bittensor contract | `contracts/src/HashPayIn.sol` (299 lines) | Holds TAO or alpha on Bittensor's EVM and delivers Gamma, alpha or TAO. One deployment serves every subnet. |
| Gateway | `services/hl_gateway.py` | Runs the sealed auction for each order and passes messages. It holds no key and no funds. |
| Filler (miner) | `services/hl_filler.py` | Quotes, locks, claims and completes trades, and registers itself as a miner. |
| Customer client | `services/hl_client.py`, `agent.py`, `mcp_server.py` | Buys and sells. It checks each award against its own order and against the pool price on the chain, so it trusts the gateway with nothing. |
| Keeper | `services/keeper.py` | Completes locks from public secrets, refunds expired locks, and pays out claims whose first payout failed. Every filler runs one. |
| Validator | `services/validator.py`, `scoring.py` | Scores each epoch's trades from the chains alone and sets weights. |
| Website | `services/web.py`, `web/` | Pages for trading, activity, miners, developers and the services directory. |
| Treasury | `services/treasury.py` | Collects fees. It can also buy and burn our alpha. |
| Tests | `contracts/test/`, `scripts/step*h.py`, `scripts/scenarios.py` | Contract tests, end-to-end tests on local chains, and scenarios on the public testnets. |

## Fees, prices and rewards

| Setting | Value | Notes |
|---|---|---|
| Fee | 0.75% of every trade | All of it goes to the treasury, and subnet owners get no share. The treasury holds only fees, never customer funds, so it can be a hardware wallet or a multisig. By default it just holds them (`fee_policy: hold`). |
| Price limit | A quote may be at most 2% worse than the pool after the fee | The gateway refuses worse quotes, the customer's client checks each award against the pool, and validators score worse fills 0. |
| Order limit | 50,000 USD per order | |
| Miner score | size × 0.225% × speed | The same rate for every kind of trade. Speed adds up to 50% for locking fast. |
| Emission per trade | at most 0.675% of its size | Always less than the 0.75% fee, so trading with yourself always loses money. |
| Epoch cap | miners earn at most 2 USD of emission per scored USD | The rest of the epoch's miner emission goes to the owner's UID and the chain burns it. An epoch with no trades burns all of it. |
| Filler profit | its own spread, up to 2% | On top of emission. The best price wins, and equal quotes are drawn by lot. |

For a 10,000 USD trade:
- The fee is 75 USD, to the treasury.
- The filler earns at most 67.50 USD of emission, and that emission is new alpha, not taken from the fee.
- The filler also keeps its spread, at most 200 USD.

## How it was built

| Date | Milestone |
|---|---|
| Dec 9 | **First prototype on a local chain:** a pay-in, a match, fillers, an escrow on a second chain, and validator scoring. A wash-trading test found a hole in cash-out scoring. |
| Dec 10 | **Hash locks replace the attester.** The whole service runs on hash locks. Scoring is redone and wash trading no longer pays. The contracts are cut by half, take any coin, and work on several chains. A keeper is added for parties that go offline. The first independent review found one critical and one high issue; both were fixed. |
| Dec 11 | **Our own subnet and the public testnets:** miners register, validators set weights on chain, and there is an agent CLI, an MCP server and a website. Two secrets replace bonds, so a customer needs only its coin. |
| Dec 12–13 | **Sealed quotes, ties drawn by lot, and the epoch cap on emission.** Bought alpha is staked with the best-paying validator. The website and README are built out. |
| Dec 14 | **Ethereum added as a fourth chain, and the services directory page.** Also: the treasury and standing sales; one reward rate for every trade; the 0.75% fee; the 2% price limit; the 50,000 USD limit. A second review led to fixes in the contracts and services. The testnet was redeployed with the fixed contracts. |
| Dec 15 | **Third contract review:** 5 findings, not yet fixed. |

## Test results

### Contract tests

`forge test` in `contracts/` runs 36 unit tests and 2 invariant suites, and all pass. The invariant suites run random sequences of locks, claims, refunds, hotkey swaps and time passing. After every call, each contract must hold exactly what it owes.

### End-to-end tests on local chains

These run on a local Bittensor chain plus one local chain each for Base, Arbitrum, BNB Chain and Ethereum. All last passed on December 14, after the second review's fixes.

| Test | What it covers | Checks | Result |
|---|---|---|---|
| Step 3h | Settlement for every coin and kind of trade, and the contracts' rules | 90 | PASS |
| Step 5h | The whole service: gateway, two fillers, buyers and sellers, on a subnet with Gamma and one without | 57 | PASS |
| Step 6h | Scoring, the 2% limit, wash trading never paying, and forged awards refused by the customer | 20 | PASS |
| Step 7h | Failures (R1–R13): walk-aways, crashes, cheated terms, strikes, size limits, risky subnets, forged requests, spam, price feeds | 59 + R13 | PASS |
| Step 8h | Our subnet: self-registration, two validators, weights and incentive on chain, idle epochs burned | 23 | PASS |
| Step 9h | The agent CLI and MCP server: buy, sell, crash and resume, cancel, the trade journal | 25 | PASS |
| Step 10h | The website: every page, a one-signature buy, a closed tab that resumes, sales, routes for agents | 24 | PASS |
| Step 11h | The treasury: fee collection, buy and burn, standing sales | 13 | PASS |

Step 7h's R13 was rerun alone after its order size was fixed; R1–R12 passed in the full run.

The local test chain has been trading for days, and its alpha price on the test subnet has climbed to millions of dollars. Small test trades then fell below the contract's 1,000 rao minimum lock, so the tests now size their trades above that minimum. Only the tests changed; no contract or service needed a fix for this.

### Scenarios on the public testnets

These ran on the Bittensor testnet (subnet 703), Base Sepolia, Arbitrum Sepolia and BSC testnet, on December 14, on the newly deployed contracts. All 11 pass. Logs: `runs/testnet/scenarios-20261214-215346`.

| Scenario | Result |
|---|---|
| S1 Agents and estimates | 10 USD buys 9.89 Gamma, 1.50 alpha or 0.068 TAO on subnet 703 |
| S2 Three buys at once | 4.95 Gamma for 5 USDC on Base; 0.75 alpha for 5 USDT on Arbitrum; 0.034 TAO for 5 USDT on BSC |
| S3 Gamma for ETH | 1.12 Gamma for 0.0008 ETH on Base |
| S4 Two sales at once | 0.75 alpha sold for 4.95 USDC on Base; 0.03 TAO sold for 4.34 USDT on Arbitrum |
| S5 Crash and resume | A buy and a sale were stopped mid-trade, then finished by `resume` |
| S6 MCP server | An agent bought 4.92 Gamma through the tool, and its output carried no secret |
| S7 Website | 13 pages and APIs served. The page bought 4.86 Gamma for 5 USDC with one signature and no ETH. A TAO sale in a closed tab was paid on BSC when the tab was reopened. |
| S8 Buyer walks away | The buyer's USDC and the filler's lock both came back after their deadlines; the buyer got a strike |
| S9 Filler never locks | A signed USDC lock it never sent moved nothing; USDT came back after its deadline; 2 strikes |
| S10 Validator | Counted all 12 trades and set the weights on chain. With the epoch cap, miners got 0.03% of the epoch and the rest was burned. |
| S11 Filler takes the coin and stops | The keeper completed the trade from the public secrets, and the buyer got 4.99 Gamma |

### Testnet contracts (deployed December 14)

| Chain | Contract | Address |
|---|---|---|
| Base Sepolia | HashEscrow | `0x3c868d73bb2941cfc9ac6d6c04d9836096219142` |
| Arbitrum Sepolia | HashEscrow | `0x40c4244a8dbe4d8e555e3fa1b28c50fe66b87dcb` |
| BSC testnet | HashEscrow | `0x637502e5fe8d943389ed3c96519b3c6ef6235cfc` |
| Ethereum Sepolia | HashEscrow | `0x254f4d230bcb282c78beb827f9a5ac9fca9247f6` |
| Bittensor testnet | HashPayIn | `0x860bc3af8e465bf5022fe8f9d21301d5fac5af14` |

## Security reviews

Each review was done by a separate reviewer that was given the code but not the earlier reasoning.

**Review 1 (December 10). Fixed.**
- **Critical:** a validator's hotkey swap could take locked alpha. Locked alpha now sits on the contract's own hotkey.
- **High:** bond timing could cost an honest filler its bond. Later, bonds were removed altogether.
- **Medium:** plain alpha could get stuck after a reveal. A fallback payout was added.
- **Slither:** found a re-entry through a token's callback and a zero treasury address. Both were fixed.

**Review 2 (December 14). Fixed.**

| Severity | Finding | Fix |
|---|---|---|
| High | The customer's client trusted the gateway's copy of its order | The client now checks each award against its own order and the chain's pool price |
| Medium | An escrow lock id could be taken first with a fake token | The lock id now includes the token |
| Medium | A failed payout (blocked payee, or a contract refusing ETH) reverted the claim | The claim stands and the amount is recorded as owed; the payee can have it paid to another address |
| Low | A reused subnet number let old locks reach the new subnet's alpha | Locks record the subnet's registration; no alpha lock on a subnet being dissolved |
| Low | Lock terms were not checked again once final | Checked again after finality |
| Low | No cap on how far off the other side's deadline may be | Capped |
| Info | A leftover USDT allowance could block the next approve | The allowance is reset first |

**Review 3 (December 15). Not yet fixed.** It found nothing critical or high: no one can steal locked funds, and no key can move them.

| Severity | Finding | Effect |
|---|---|---|
| Medium | A dissolved subnet pays its stakers in TAO, and for locked alpha that TAO lands in HashPayIn with no way out | Sellers lose refunds and buyers lose their alpha. It can happen on its own, or anyone can trigger it at a high cost. |
| Medium | Third parties can block alpha moves at chain level: dust stake on 128 of the contract's hotkeys, or a coldkey-swap reservation | Funds are frozen, not stolen. The first lasts forever, the second as long as the attacker pays. |
| Low | Someone can take a buyer's Gamma deposit slot | The buyer gets plain TAO or alpha instead of Gamma |
| Low | An escrow refund to a payer that cannot receive the coin has no owed-and-pay-later fallback | The coin stays in the escrow |
| Low | The minimum lock (1,000 rao) is far below the chain's minimum stake move (0.0001 TAO) | Small alpha locks freeze if the alpha price falls |

## Open items

**Fixes:**
1. **Review 3.** Fix the five findings above.
2. **Outside audit.** Have an outside firm audit the contracts before mainnet.

**Decisions:**
1. **Chain halts.** Deadlines are still the only defence if a chain halts or a rollup's clock lags. One option: a filler bond paid to whoever completes a trade.
2. **Production timing.** On mainnet the halt margin is 180 s. It should follow each chain's worst outage, and each chain's finality wait still has to be chosen.
3. **The mainnet treasury address.** A hardware wallet or a multisig, fixed when the escrows are deployed.
4. **Coin price feeds** for each coin on each chain, and how old a price may be. Without a feed, stablecoins are counted at 1 USD, so a depeg would go unseen.
5. **Who runs the shared keeper and hosts the website.** Each filler already runs its own keeper.
6. **The customer's free option.** A customer can walk away after the filler locks, at the cost of a strike. Are strikes enough?
7. **The filler's cushion.** The reference filler locks 0.5% extra so a delivery can't fall short. That costs it money.
8. **The cost of a filler identity.** Right now it is one registration.

**Already decided:**
- No custody.
- Customers post nothing.
- Idle epochs burn.
- All fees go to the treasury.
- One reward rate for every trade.
- The 2% price limit.
- The 50,000 USD order limit.

## Read more

- [README.md](README.md): what nowdus is, for users.
- [REPORT.md](REPORT.md): the step-by-step log, with numbers from each run (through December 14).
- [docs/agents.md](docs/agents.md), [docs/miners.md](docs/miners.md), [docs/validators.md](docs/validators.md): guides for agents, miners and validators.
- [design.md](design.md): the original brief.
