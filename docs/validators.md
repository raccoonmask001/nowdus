# Running a validator

A validator of our subnet scores the miners (fillers) from the chains and sets weights. It needs no gateway, no API and no one else's key: every trade is in the HashEscrow and HashPayIn logs.

> Prototype: this runs on local chains only.

## What a validator needs

- **A hotkey registered on our subnet,** with stake. A validator permit goes to the top `max_validators` by stake. The hotkey signs the weights.
- **RPC access** to Bittensor (an archive node: scoring reads pool prices at past blocks) and to every outside chain in the config.

## Run it

```sh
python services/validator.py --wallet my-validator --hotkey default
```

The defaults come from `validator` in `config/nowdus.json`:

| Setting | Default | What |
|---|---|---|
| `every_s` | 12 | seconds between checks for a new epoch |
| `idle` | `owner` | with no scored trade in the epoch: weight to the subnet owner's UID (`owner`), or set nothing (`skip`) |

The scoring window is **one epoch** of our subnet: `tempo + 1` blocks (tempo 360, about 72 minutes at 12-second blocks). Once an epoch ends, the validator:

1. Scores the trades whose Bittensor lock is in that epoch (`services/scoring.py`). A filler is any EVM address whose mapped account is the coldkey of a miner UID.
2. Sets each UID's weight to its share of the scores.
3. Submits the weights with the SDK, which conforms them to the subnet's limits and uses commit-reveal when the subnet has it on.

So it sets weights once per epoch, and a miner is paid for what it filled in the epoch before (two with commit-reveal). The epoch must outlast the weights rate limit (100 blocks). `--epoch-end BLOCK` scores the epoch that ended at that block instead of the last one.

It writes the epoch's window, scores and weights to `<state_dir>/<name>-state.json`. A refused set (the rate limit, no permit yet) is tried again on the next check, until the next epoch ends.

## Idle epochs burn

With no scored trade in an epoch, all the weight goes to the subnet owner's UID. The chain does not pay miner incentive to the owner's hotkeys: it burns it (or recycles it, if the subnet's `RecycleOrBurn` says so), and records the part withheld in `MinerBurned`. The chain then scales the subnet's share of emissions by `1 - MinerBurned` until the next epoch. An idle epoch pays no one, and it also costs the subnet that epoch's emission share. Step 8h checks this on the local chain: `MinerBurned` 1 after an idle epoch, `RecycleOrBurn` Burn.

## Agreeing with other validators

Every validator reads the same chains and the same epoch (the chain's `LastMechansimStepBlock` and `Tempo` for our subnet), so all of them score the same blocks and set the same weights, whenever in the next epoch they run. Step 8h runs two validators and checks that they set identical weights, and that the miners' incentive follows them.

To check by hand:

```sh
python scripts/score_hl.py --bt-from N --bt-to M    # the scores and weights for a window
```
