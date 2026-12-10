# Releasing the nowdus client to PyPI

The package is the agent CLI (`nowdus`) and the MCP server (`nowdus-mcp`), built from `services/`. It ships one network file with the public endpoints and contract addresses, so each release trades on one network.

## Before the first upload

- **License.** Choose one. Add its file to this folder and a `license` line to `pyproject.toml`.
- **Name.** Check that the name `nowdus` is still free on PyPI.
- **Account.** Make a PyPI account with two-factor authentication, and an API token for the upload. A trusted publisher from CI also works.
- **Public network.** The contracts must be deployed on the network, and the gateway reachable at a public URL.

## Each release

1. Write the network file from the network's config and deployment, with public endpoints:

   ```sh
   .venv/bin/python scripts/network.py --name testnet \
     --config config/testnet.json --deploy runs/testnet/hashlock-deploy.json \
     --gateway-url https://gateway.example \
     --bittensor-rpc https://bittensor-rpc.example \
     --rpc base=https://base-rpc.example --rpc arbitrum=https://arb-rpc.example --rpc bsc=https://bsc-rpc.example \
     --out packaging/networks/testnet.json
   ```

   Read the file before going on. It holds addresses and URLs only, and the script refuses keys whose names look secret.

2. Bump `version` in `packaging/pyproject.toml`.

3. Build and check. The wheel and sdist go to `dist/`:

   ```sh
   .venv/bin/python packaging/build.py --network packaging/networks/testnet.json
   ```

4. Install it fresh and use it. With `--trade`, the script spends 2 USDC of the key's money on a real buy:

   ```sh
   .venv/bin/python packaging/smoke.py --key-file ~/keys/test.key --trade
   ```

5. Optionally, upload to TestPyPI first:

   ```sh
   uvx twine upload --repository testpypi dist/nowdus-X.Y.Z*
   ```

6. Upload:

   ```sh
   uvx twine upload dist/nowdus-X.Y.Z*
   ```

   twine asks for the token, or reads it from `TWINE_PASSWORD` with `TWINE_USERNAME=__token__`. Keep the token out of files, git config and shell history.

## Trying it against the local stack

```sh
.venv/bin/python scripts/network.py --config config/stack.json --gateway-url http://127.0.0.1:28090 --out build/network-local.json
.venv/bin/python packaging/build.py --network build/network-local.json
.venv/bin/python packaging/smoke.py --key-file KEY --trade
```

The key needs test coins: `POST /api/faucet` on the stack's web service.
