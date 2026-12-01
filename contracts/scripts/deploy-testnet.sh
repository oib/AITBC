#!/usr/bin/env bash
# Deploy ZKReceiptVerifier to testnet
#
# Prerequisites:
#   cd contracts && npm install
#
# Usage:
#   ./scripts/deploy-testnet.sh [--network <network>]
#
# Networks: localhost, sepolia (see hardhat.config.js; `testnet` is a
# chainId-31337 local stand-in). HARDHAT_NETWORK is honoured as the default
# when no --network argument is given (#3659).

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONTRACTS_DIR="$(dirname "$SCRIPT_DIR")"

# Accept both documented forms. This was `NETWORK="${2:-localhost}"`, which only worked
# for `--network <name>`; the bare positional form shown in the usage text silently
# deployed to localhost instead of the network the operator asked for. The
# HARDHAT_NETWORK env var is the default so an exported environment is not
# silently ignored (#3659).
NETWORK="${HARDHAT_NETWORK:-localhost}"
while [[ $# -gt 0 ]]; do
    case "$1" in
        --network)
            [[ $# -ge 2 ]] || { echo "error: --network requires a value" >&2; exit 2; }
            NETWORK="$2"
            shift 2
            ;;
        --network=*)
            NETWORK="${1#*=}"
            shift
            ;;
        -h|--help)
            sed -n '2,12p' "${BASH_SOURCE[0]}"
            exit 0
            ;;
        -*)
            echo "error: unknown option '$1'" >&2
            exit 2
            ;;
        *)
            NETWORK="$1"
            shift
            ;;
    esac
done

echo "=== AITBC ZK Contract Deployment ==="
echo "Network: $NETWORK"
echo "Contracts: $CONTRACTS_DIR"
echo ""

cd "$CONTRACTS_DIR"
if [[ ! -f "hardhat.config.js" || ! -d "node_modules" ]]; then
    echo "error: contracts dependencies missing — run: cd contracts && npm install" >&2
    exit 1
fi

# Step 1: Generate Groth16Verifier from circuit (if snarkjs available)
echo "--- Step 1: Check Groth16Verifier ---"
if [[ -f "$CONTRACTS_DIR/contracts/Groth16Verifier.sol" ]]; then
    echo "Groth16Verifier.sol exists"
else
    echo "Generating Groth16Verifier.sol from circuit..."
    ZK_DIR="$CONTRACTS_DIR/../apps/zk-circuits"
    ZKEY="$(ls "$ZK_DIR"/*_final.zkey "$ZK_DIR"/*_0001.zkey 2>/dev/null | head -1 || true)"
    if [[ -n "$ZKEY" ]]; then
        npx snarkjs zkey export solidityverifier \
            "$ZKEY" \
            "$CONTRACTS_DIR/contracts/Groth16Verifier.sol"
        echo "Generated contracts/Groth16Verifier.sol"
    else
        echo "WARNING: no final zkey found under $ZK_DIR. Using the checked-in verifier."
        echo "To regenerate: cd apps/zk-circuits && npx snarkjs zkey export solidityverifier <final.zkey> ../contracts/contracts/Groth16Verifier.sol"
    fi
fi

# Step 2: Compile contracts
echo ""
echo "--- Step 2: Compile Contracts ---"
npx hardhat compile

# Step 3: Deploy
echo ""
echo "--- Step 3: Deploy to $NETWORK ---"
if [[ ! -f "scripts/deploy.js" ]]; then
    echo "error: scripts/deploy.js not found in $CONTRACTS_DIR" >&2
    echo "       Expected alongside hardhat.config.js; see contracts/scripts/deploy.js" >&2
    exit 1
fi
npx hardhat run scripts/deploy.js --network "$NETWORK"

echo ""
echo "=== Deployment Complete ==="
