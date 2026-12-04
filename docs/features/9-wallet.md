# Wallet

## 9. Wallet

### Wallet Management

| Feature | Description | Documentation | Status | Release |
|---------|-------------|---------------|--------|---------|
| Create Wallet | Create a new wallet with password and chain ID — `create_wallet` | [docs/architecture/7_wallet.md](../archive/architecture/7_wallet.md) | ✅ | — |
| List Wallets | List all wallets — `list_wallets` | [docs/architecture/7_wallet.md](../archive/architecture/7_wallet.md) | ✅ | — |
| Get Wallet | Get wallet details by ID — `get_wallet` | [docs/architecture/7_wallet.md](../archive/architecture/7_wallet.md) | ✅ | — |
| Delete Wallet | Delete a wallet — `delete_wallet` | [docs/architecture/7_wallet.md](../archive/architecture/7_wallet.md) | ✅ | — |
| Unlock/Lock Wallet | Unlock/lock wallet with password — `unlock_wallet` | [docs/architecture/7_wallet.md](../archive/architecture/7_wallet.md) | ✅ | — |

### Wallet Operations

| Feature | Description | Documentation | Status | Release |
|---------|-------------|---------------|--------|---------|
| Get Balance | Get wallet balance — `get_wallet_balance` | [docs/architecture/7_wallet.md](../archive/architecture/7_wallet.md) | ✅ | — |
| Sign Transaction | Sign a transaction with wallet — `sign_payload` | [docs/architecture/7_wallet.md](../archive/architecture/7_wallet.md) | ✅ | — |
| Send Transaction | Send a transaction from wallet — `send_transaction` | [docs/architecture/7_wallet.md](../archive/architecture/7_wallet.md) | ✅ | — |
| Auto-Import | Auto-import the treasury (genesis) wallet and wallet directory on startup — `import_file_wallets` | [docs/features/auto-import.md](./auto-import.md) | ✅ | — |

### Wallet Bridge Integration

| Feature | Description | Documentation | Status | Release |
|---------|-------------|---------------|--------|---------|
| Bridge Monitoring | Start bridge monitoring on startup — `bridge_monitor` | [docs/features/bridge-monitoring.md](./bridge-monitoring.md) | ✅ | — |
| Bridge Router | Bridge operations via wallet — `bridge_router` | [docs/features/bridge-router.md](./bridge-router.md) | ✅ | — |

---
