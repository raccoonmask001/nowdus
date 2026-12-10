# Running a miner (a filler)

A miner of our subnet is a **filler**. It quotes every order at the gateway, fills the orders it wins with its own money, and settles through hash locks. Validators read the chains and weight its UID by the trades it filled (see [validators.md](validators.md)).

> Prototype: this runs on local chains only.

## What a filler needs

- **One EVM key.** It is the same address on Bittensor's EVM and on every outside chain, and its mapped account is the filler's coldkey. Validators and the gateway find the filler's UID from this key, so quote and lock with the key you registered with.
- **A UID on our subnet,** registered from that EVM key. The filler can do this itself (below), which burns the registration cost in TAO.
- **TAO on Bittensor** to fill pay-ins: Gamma is minted from TAO, and alpha is bought with it. It also pays for bonds and gas.
- **Coins on the outside chains** (USDC and the rest) to fill cash-outs, plus gas and bonds there.

## Run it

```sh
python services/hl_filler.py --name my-filler --spread-bps 50 --register --hotkey 5F...
```

- `--name` selects the EVM key: `.wallets/evm/<name>.key` locally.
- `--spread-bps` is your margin against the pool price. A negative value means a better price than the pool.
- `--register --hotkey H` registers H on our subnet from the EVM key if the key has no UID. It registers again if the UID is ever lost (deregistered). H is an ss58 address, a 0x public key, or `WALLET/HOTKEY`.

A filler without a UID does not quote: the gateway would refuse it. It checks its UID every minute.

The filler runs its own keeper for its own trades. The keeper claims with public secrets, refunds expired locks and settles bonds, even after a restart. You need no one else's keeper.

## How you are scored

`services/scoring.py` computes the score of each completed trade from the chains alone:

```
score = size in USD x max(price improvement vs the pool, 0) x speed x credit   (0 if the fee was not paid)
```

- **Price improvement** compares what the customer got with what the subnet's pool would have given at the customer's lock. Quoting worse than the pool earns nothing.
- **Speed** gives up to +50% for locking soon after the customer.
- **Credit** ties a fill to real demand. A Gamma pay-in counts 0.25 until its Gamma is spent at a service, and 1.0 once it all is. Alpha and TAO pay-ins and cash-outs count 0 by default, because a filler could trade with itself for them (see step 6h in REPORT.md).

Your weight is your share of all miners' scores in one epoch of our subnet: validators score each epoch once it ends and set weights then. In an epoch with no scored trade, all the weight goes to the subnet owner's UID, and the chain burns it: no miner is paid for an idle epoch.

## What costs you

- **Bonds.** If you win and don't lock, or lock wrong, your bond pays the customer.
- **Strikes.** If you walk away from 3 trades within an hour, the gateway ignores your quotes for an hour.
- **Lost UID.** A fresh key doesn't help: it needs a new UID, and the UID's standing starts over.
