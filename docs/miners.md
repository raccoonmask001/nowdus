# Running a miner (a filler)

A miner of our subnet is a **filler**. It quotes every order at the gateway, fills the orders it wins with its own money, and settles through hash locks. Quotes are sealed: no filler sees another's quote until the auction ends, so send your best price the first time. All quotes are shown after the award. Validators read the chains and weight its UID by the trades it filled (see [validators.md](validators.md)).

## What a filler needs

- **One EVM key.** It is the same address on Bittensor's EVM and on every outside chain, and its mapped account is the filler's coldkey. Validators and the gateway find the filler's UID from this key, so quote and lock with the key you registered with.
- **A UID on our subnet,** registered from that EVM key. The filler can do this itself (below), which burns the registration cost in TAO.
- **TAO on Bittensor** to fill pay-ins: Gamma is minted from TAO, and alpha is bought with it. It also pays the gas there.
- **Coins on the outside chains** (USDC and the rest) to fill cash-outs, plus gas there: you send a buyer's signed USDC lock (one call, on the buyer's behalf) and claim each coin you are paid.

## Run it

```sh
python services/hl_filler.py --name my-filler --spread-bps 50 --register --hotkey 5F...
```

- `--name` selects the EVM key: `.wallets/evm/<name>.key` locally.
- `--spread-bps` is your margin against the pool price. A negative value means a better price than the pool.
- `--register --hotkey H` registers H on our subnet from the EVM key if the key has no UID. It registers again if the UID is ever lost (deregistered). H is an ss58 address, a 0x public key, or `WALLET/HOTKEY`.

A filler without a UID does not quote: the gateway would refuse it. It checks its UID every minute.

## One trade

Each side has its own secret; both locks are made under `keccak256(filler_hash ‖ customer_hash)`. With each quote the filler sends `filler_hash`, the hash of a new secret it keeps (in its state folder, readable only by it). For a pay-in it won:

1. It sends the buyer's signed lock (or waits for the buyer's own lock), and checks it on the buyer's chain: amount, payee, deadline, final.
2. It locks the Gamma, alpha or TAO for the buyer on Bittensor, until the buyer's lock's deadline plus the margin.
3. Once the buyer's check passes, the gateway shows the buyer's secret. The filler claims the coin with both secrets, then completes its own lock for the buyer.

A cash-out is the same with the chains swapped. The filler's lock always outlives the customer's, so once it has taken the customer's side, anyone can complete its side for the customer: it cannot keep both. The customer never sees the filler's secret before the filler has the customer's coin, so it cannot take both either.

The filler runs its own keeper for its own trades. The keeper completes locks with public secrets and refunds expired locks, even after a restart. You need no one else's keeper.

## How you are scored

`services/scoring.py` computes the score of each completed trade from the chains alone:

```
score = size in USD x price improvement vs the pool, from 0 up to 0.15% x speed   (0 if the fee was not paid)
```

- **Price improvement** compares what the customer got with what the subnet's pool would have given for the customer's money after the fee, at the customer's lock. So your cost is only what you give the customer. Quoting worse than the pool earns nothing.
- **The 0.15% cap** applies to every trade: Gamma, alpha and TAO buys, and sales. A filler could trade with itself, and what it gets back is worth something to it: TAO and alpha can be sold, and Gamma pays for a service it wanted anyway. With the cap, one trade earns at most 0.45% of its size in emission, less than the 0.5% fee it pays, so trading with yourself always loses money (scripts/step6h.py tests this).
- **Speed** gives up to +50% for locking soon after the customer.
- A Gamma trade counts in full as soon as it is delivered, however long the customer keeps the Gamma.

Win trades by price: 0.15% better than the pool after the fee is the most that scores. The reference miner sets it with `--spread-bps` for Gamma and `--liquid-spread-bps` for alpha, TAO and sales.

Your weight is your share of all miners' scores in one epoch of our subnet: validators score each epoch once it ends and set weights then. Miners earn at most 2 dollars of emission for each scored dollar (`scoring.emission_per_scored_usd`). When the epoch's scores are worth less than that, the rest of its miner emission goes to the subnet owner's UID, and the chain burns it. So one small trade can't take a quiet epoch. In an epoch with no scored trade, all the weight goes to the owner's UID: no miner is paid for an idle epoch.

Equal quotes are drawn by lot, not by who quoted first, so there is no speed race to the gateway. Beat a tie by a better price.

## Where the fees go

The escrows keep the 0.5% fee for the treasury (`services/treasury.py`):

- **8% of the fee** on each buy of a subnet's Gamma or alpha goes to that subnet's owner, paid in TAO. Owners then have a reason to send their users here (see [owners.md](owners.md)).
- **The rest buys this subnet's alpha** (`fee_policy` `buy_alpha`, at most `treasury.max_buy_usd` a run). That puts TAO into our pool, which backs the alpha your emission is paid in. `buy_and_burn` burns it too; `hold` keeps the coins.

## What costs you

- **Strikes.** If you win and don't lock (or don't send a signed lock), lock wrong, or take the customer's side without completing yours, that is a strike. With 3 within an hour, the gateway ignores your quotes for an hour.
- **Waiting.** A customer may walk away after you lock: your lock comes back after its deadline, and the customer gets a strike. That costs you only the time your money was locked.
- **Lost UID.** A fresh key doesn't help: it needs a new UID, and the UID's standing starts over.
