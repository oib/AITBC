# Node Quick Start: Join the network

**Last updated:** 2026-12-22

Follower join in five steps. For the one-command path, start with
[SETUP.md — Join an island as a follower](./SETUP.md#join-an-island-as-a-follower)
(`setup.sh --open-island` with the hub **base URL**, `https`, no `/rpc` suffix).

## On this page

1. [Download chain configuration](#1-download-chain-configuration)
2. [Node configuration](#2-create-your-node-configuration)
3. [Start the node](#3-start-the-node)
4. [Verify connection](#4-verify-connection)
5. [Welcome grant](#5-claim-your-welcome-grant)
6. [Next hops](#additional-resources)

## 1. Download Chain Configuration

Download the sanitized chain configuration and genesis from the hub, and issue your node a peer key:

```bash
mkdir -p /etc/aitbc
curl -fsS https://hub.example.net/agent/bootstrap.env \
  -o /etc/aitbc/blockchain.env
curl -fsS https://hub.example.net/agent/genesis.json \
  -o /etc/aitbc/genesis.json

# Issue a peer key bound to your node_id (choose a unique one; shown once):
curl -fsS -X POST https://hub.example.net/rpc/join \
  -H 'Content-Type: application/json' -d '{"node_id":"yournode.example.com"}'
# → add the returned value: echo 'BLOCKCHAIN_RPC_API_KEY=<peer_key>' >> /etc/aitbc/node.env
```

A follower needs **only** the two files above plus the peer key. `blockchain-secrets.env` is not required for following and must not be downloaded from any public URL. Wallet, agent-coordinator, or event-bridge installs need that file from the hub operator over an authenticated channel.

Manual downloads are optional when you use `setup.sh` (below), which fetches bootstrap and genesis for you.

## 2. Create Your Node Configuration

Create a local configuration file for your node with a unique identity:

```bash
cat > /etc/aitbc/node.env << EOF
NODE_ID=yournode.example.com
P2P_NODE_ID=yournode.example.com
BLOCKCHAIN_MODE=follower
MARKET_ROLE=customer
HARDWARE_PROFILE=nogpu
EOF
```

Preferred: clone to `/opt/aitbc` and run the setup script (same pattern as [SETUP.md](./SETUP.md)):

```bash
git clone https://github.com/oib/AITBC.git /opt/aitbc
cd /opt/aitbc
sudo ./scripts/deployment/setup.sh --open-island https://hub.example.net --node-id yournode.example.com
```

This sets `default_peer_rpc_url` to the hub base URL, creates the fleet venv, and installs follower units. Deeper env and genesis notes: [Blockchain setup](node/blockchain-setup.md).

## 3. Start the Node

Start the blockchain node service:

```bash
systemctl start aitbc-blockchain-node
```

## 4. Verify Connection

Check that your node is syncing with the network:

```bash
systemctl status aitbc-blockchain-node
journalctl -u aitbc-blockchain-node -f | grep -iE 'subscribed|lease|websocket|Imported block'

# Compare heights after a minute or two (localhost RPC is fine on the node)
watch -n 5 'echo local=$(curl -s http://localhost:8202/rpc/head | jq .height) hub=$(curl -s https://hub.example.net/rpc/head | jq .height)'
```

Same checks as [SETUP.md — Check that it is up](./SETUP.md#3-check-that-it-is-up): `systemctl is-active` and `aitbc blockchain height`.

## 5. Claim Your Welcome Grant

Every new node gets a one-time **3 AIT** grant (≈ 3 compute-hours) — enough to try market jobs and transactions:

```bash
aitbc wallet create --name my-wallet   # if you don't have one yet
aitbc coin-requests request --wallet my-wallet
```

The request authenticates with the `FOLLOWER_API_KEY` already in your `bootstrap.env`; the first grant is auto-approved and paid immediately. See [Get Free AIT](free-ait.md) for details.

## Additional Resources

- [Open island joining guide](../agent/guides/open-island-joining-guide.md)
- [Full setup guide](./SETUP.md)
- [Blockchain setup (env + genesis)](node/blockchain-setup.md)
- [Repository README](../../README.md)
- Hub network discovery: `https://hub.example.net/rpc/network-info`
