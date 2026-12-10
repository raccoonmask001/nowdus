#!/usr/bin/env bash
# Step 0: a fresh local Subtensor chain with EVM and Gamma on, a service subnet
# with Gamma enabled and a published service, and a normal wallet that mints
# Gamma with TAO and spends it at the service through the CLI. Then our own subnet and a
# validator (scripts/subnet_setup.py).
#
# Usage: scripts/step0.sh            (restarts the chain from scratch)
# Output is logged to runs/step0-<time>.log.
set -euo pipefail
source "$(dirname "$0")/env.sh"

mkdir -p "$NOWDUS_ROOT/runs"
exec > >(tee "$NOWDUS_ROOT/runs/step0-$(date +%Y%m%d-%H%M%S).log") 2>&1

log "start local chain ($NOWDUS_IMAGE)"
docker rm -f "$NOWDUS_CONTAINER" >/dev/null 2>&1 || true
# chain/localnet.sh is the image's own start script with the RPC node as an archive node.
docker run -d --name "$NOWDUS_CONTAINER" \
  -v "$NOWDUS_ROOT/chain/localnet.sh:/scripts/localnet.sh:ro" \
  -p 127.0.0.1:19944:9944 -p 127.0.0.1:19945:9945 "$NOWDUS_IMAGE" >/dev/null
for _ in $(seq 1 60); do
  spec=$(curl -s -H 'Content-Type: application/json' \
    -d '{"jsonrpc":"2.0","id":1,"method":"state_getRuntimeVersion","params":[]}' "$NOWDUS_RPC_HTTP" \
    | python3 -I -c 'import sys,json; print(json.load(sys.stdin)["result"]["specVersion"])' 2>/dev/null) && break
  sleep 2
done
[ -n "${spec:-}" ] || die "chain did not answer RPC"
echo "runtime spec $spec"
[ "$spec" -ge "$NOWDUS_MIN_SPEC" ] || die "runtime $spec has no current Gamma; need $NOWDUS_MIN_SPEC or later"
chain_id=$(curl -s -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"eth_chainId","params":[]}' "$NOWDUS_RPC_HTTP" \
  | python3 -I -c 'import sys,json; print(int(json.load(sys.stdin)["result"],16))')
echo "evm chain id before setup $chain_id"
sleep 5 # let a few blocks pass before the first extrinsic

log "wallets"
if [ ! -f "$BT_WALLET_PATH/alice/coldkeypub.txt" ]; then
  # Public Substrate dev seed for //Alice; funded and sudo only on a local chain.
  bt wallet regen-coldkey -w alice --no-password \
    --seed 0xe5be9a5092b81bca64be81d212e7f2f9eba183bb7a90954f7b76361f6edb5c0a >/dev/null
fi

log "root: make the EVM ready (chain id 945, no deploy whitelist)"
bt evm setup-localnet -w alice -y | grep -E '✓|extrinsic'
for w in oracle owner buyer; do
  [ -f "$BT_WALLET_PATH/$w/coldkeypub.txt" ] || bt wallet create -w "$w" -H default --no-password >/dev/null
done
[ -f "$BT_WALLET_PATH/buyer/hotkeys/gamma1pub.txt" ] || bt wallet new-hotkey -w buyer -H gamma1 >/dev/null
for w in alice oracle owner buyer; do echo "$w $(ss58_of $w)"; done
echo "buyer/gamma1 $(ss58_of buyer gamma1)"

log "fund wallets from alice"
bt tx transfer --dest owner --amount-tao 5000 -w alice -y | grep -E 'extrinsic'
bt tx transfer --dest buyer --amount-tao 200 -w alice -y | grep -E 'extrinsic'
bt tx transfer --dest oracle --amount-tao 10 -w alice -y | grep -E 'extrinsic'

log "root: set oracle, enable gamma network-wide"
bt call AdminUtils.sudo_set_tao_usd_price_oracle --args "{\"oracle\": \"$(ss58_of oracle)\"}" --sudo -w alice -y | grep -E 'extrinsic'
bt call AdminUtils.sudo_set_gamma_enabled --args '{"enabled": true}' --sudo -w alice -y | grep -E 'extrinsic'

log "oracle: feed TAO/USD"
feed_price
btj query tao-usd-price

log "owner: register service subnet"
reg=$(btj tx register-subnet -w owner -H default -y)
echo "$reg"
NETUID=$(printf '%s' "$reg" | python3 -I -c 'import sys,json; d=json.load(sys.stdin); print(d.get("netuid") or d["data"]["netuid"])')
echo "service subnet netuid $NETUID"
bt tx start-call --netuid "$NETUID" -w owner -y | grep -E 'extrinsic'

log "owner: turn on gamma_enabled (retry outside the admin freeze window)"
for i in $(seq 1 60); do
  if out=$(bt sudo set --netuid "$NETUID" --name gamma_enabled --value true -w owner -y); then
    echo "$out" | grep -E 'extrinsic'; break
  fi
  echo "$out" | grep -q AdminActionProhibited || { echo "$out"; die "gamma_enabled refused"; }
  sleep 3
done
bt sudo get --netuid "$NETUID" | grep -E 'gamma_enabled'

log "owner: publish service"
SERVICE_HOTKEY=$(ss58_of owner default)
bt tx set-service --netuid "$NETUID" --url http://127.0.0.1:18080/services.json -w owner -H default -y | grep -E 'extrinsic'
bt query services --netuid "$NETUID"

log "buyer: mint gamma with 10 TAO into buyer/gamma1"
feed_price
bt query quote-mint-gamma --netuid "$NETUID" --amount-tao 10
bt gamma mint --netuid "$NETUID" --hotkey buyer/gamma1 --amount-tao 10 -w buyer -y | grep -E 'extrinsic|minted'
bt gamma show --netuid "$NETUID" --hotkey buyer/gamma1

log "buyer/gamma1: spend 5 gamma at the service"
before=$(btj query gamma-spent --netuid "$NETUID" --hotkey "$(ss58_of buyer gamma1)" --service-hotkey "$SERVICE_HOTKEY")
bt gamma spend --netuid "$NETUID" --service-hotkey "$SERVICE_HOTKEY" --amount-gamma 5 -w buyer -H gamma1 -y | grep -E 'extrinsic'
after=$(btj query gamma-spent --netuid "$NETUID" --hotkey "$(ss58_of buyer gamma1)" --service-hotkey "$SERVICE_HOTKEY")
echo "gamma spent at service: before $before, after $after"
bt gamma show --netuid "$NETUID" --hotkey buyer/gamma1 | grep -E 'balance|spendable'

python3 -I -c 'import sys,json
b=json.loads(sys.argv[1]); a=json.loads(sys.argv[2])
v=lambda x: float(x if not isinstance(x, dict) else next(iter(x.values())))
sys.exit(0 if abs(v(a)-v(b)-5) < 1e-9 else 1)' "$before" "$after" || die "spend not recorded at service"

log "our subnet (the Clearing Subnet) and a validator"
"$NOWDUS_ROOT/.venv/bin/python" "$NOWDUS_ROOT/scripts/subnet_setup.py"

log "STEP 0 PASS (netuid $NETUID, service hotkey $SERVICE_HOTKEY)"
