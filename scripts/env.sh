# Shared settings for the nowdus prototype scripts. Source it; do not run it.
# Local chain only: never point these at mainnet.

NOWDUS_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

export BT_WALLET_PATH="$NOWDUS_ROOT/.wallets"
export BT_NETWORK="ws://127.0.0.1:19944"
NOWDUS_RPC_HTTP="http://127.0.0.1:19944"

NOWDUS_CONTAINER="nowdus-localnet"
NOWDUS_IMAGE="ghcr.io/raofoundation/subtensor-localnet:v498"
NOWDUS_MIN_SPEC=495

# 400 USD per TAO, in gamma units (10^9 per USD).
TAO_USD_PRICE=400000000000

BTCLI="$NOWDUS_ROOT/.venv/bin/btcli"
BT_NOISE='^warning:|pip uninstall bittensor-cli|Migration guide|btcli config set'

# btcli with the legacy-install warnings removed; keeps the exit code.
bt() {
  local out rc
  out=$("$BTCLI" "$@" 2>&1) && rc=0 || rc=$?
  printf '%s\n' "$out" | grep -vE "$BT_NOISE" || true
  return $rc
}

# btcli --json, stdout only.
btj() { "$BTCLI" --json "$@" 2>/dev/null; }

ss58_of() { # wallet [hotkey]
  local f
  if [ -n "${2:-}" ]; then f="$BT_WALLET_PATH/$1/hotkeys/${2}pub.txt"; else f="$BT_WALLET_PATH/$1/coldkeypub.txt"; fi
  python3 -I -c 'import json,sys; print(json.load(open(sys.argv[1]))["ss58Address"])' "$f"
}

feed_price() {
  bt call SubtensorModule.feed_tao_usd_price --args "{\"price\": $TAO_USD_PRICE}" -w oracle -y >/dev/null
}

log() { printf '\n== %s\n' "$*"; }
die() { printf 'FAIL: %s\n' "$*" >&2; exit 1; }
