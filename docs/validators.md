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
| `every_s` | 30 | seconds between rounds |
| `window_blocks` | 7200 | trades whose Bittensor lock is in the last this many blocks are scored |
| `round_blocks` | 100 | the window ends at the last multiple of this; use the subnet's weights rate limit |
| `idle` | `owner` | with no scored trade in the window: weight to the subnet owner's UID (`owner`), or set nothing (`skip`) |

Each round:

1. Scores the window (`services/scoring.py`). A filler is any EVM address whose mapped account is the coldkey of a miner UID.
2. Sets each UID's weight to its share of the scores.
3. Submits the weights with the SDK, which conforms them to the subnet's limits and uses commit-reveal when the subnet has it on.

It writes the round's window, scores and weights to `runs/<name>-state.json`. A refused round (the rate limit, no permit yet) is logged and tried again in the next round.

## Agreeing with other validators

Every validator reads the same chains. Windows end at round boundaries, so validators that score within the same round set the same weights. If one validator scores just after a boundary, it counts one more round of trades until the next boundary. Step 8h runs two validators and checks that they set identical weights, and that the miners' incentive follows them.

To check by hand:

```sh
python scripts/score_hl.py --bt-from N --bt-to M    # the scores and weights for a window
```
