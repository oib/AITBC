# Ops signer rollout runbook (SEC-2)

Operator-only steps for `aitbc-ops-signer` — wallet creation, funding,
credential, allow-list, unit install, canary, rollback. All steps run on
**hub** as root. The agent wrote the code; the operator performs every
step that touches a wallet, a passphrase, or a host file.

Design: [../design/node-held-wallet-access.md](../design/node-held-wallet-access.md)
Operator decisions (12 Oct): 50 AIT float, caps 1 AIT/tx and 5 AIT/day
(`OPS_MAX_PER_TX=36000000`, `OPS_MAX_PER_DAY=180000000`), hub only,
minimal allow-list.

## Step 1 — create the ops wallet

```bash
cd /opt/aitbc && AITBC_WALLET_DIR=/var/lib/aitbc/wallets \
  venv/bin/python -m aitbc_cli wallet create --name ops
# copy the address it prints — verify with:
venv/bin/python -m aitbc_cli wallet --wallet-name ops address
```

The wallet lands at `/var/lib/aitbc/wallets/ops.json`. It **must** live
under `/var/lib/aitbc` — the unit runs with `ProtectHome=yes`, so a
wallet in `/root/.aitbc/wallets` (root's default `AITBC_WALLET_DIR`)
would be invisible to the service. `AITBC_WALLET_DIR` on the `create`
line is what places it correctly; `--wallet-name` is a group-level
option that sits before the subcommand. The CLI creates the file `0644` —
tighten it immediately:

```bash
chmod 600 /var/lib/aitbc/wallets/ops.json
```

Record the printed `0x…` address; it is needed in step 2's
sender/recipient check and the post-canary balance check.

## Step 2 — fund it with 50 AIT

The funding leg is signed on the **IDE host** — the live treasury key
exists only there. On hub, `--wallet-name treasury` resolves to the
**retired** `0x716a…` fee-recipient wallet (~99,457 units), not the live
treasury `0x34FFfAd1…`. Before sending, the sender address must match
`keys/treasury_cold.address` **and** carry the real treasury balance
(address match alone is not enough — check both):

```bash
# on the IDE host, /opt/aitbc — NOT on hub:
cd /opt/aitbc && venv/bin/python -m aitbc_cli wallet --wallet-name treasury address
# must print the live treasury 0x34FFfAd1… — compare with
# keys/treasury_cold.address, then check the on-chain balance is the
# treasury float, not the retired 0x716a… wallet's ~99,457 units.

venv/bin/python -m aitbc_cli wallet --wallet-name treasury send \
  --to-address <ops-address-from-step-1> \
  --amount 50 --fee 0.0001
# (the helper scratch/sec3/fund_ops_wallet.py is staging-only on the IDE
# host and not in the repo — the plain CLI send above is the path)
```

Verify the funding leg sealed:

```bash
sqlite3 "file:/var/lib/aitbc/data/ait-hub.example.net/chain.db?mode=ro" \
  "SELECT balance, nonce FROM account WHERE address='<ops-address>'"
# expect 1,800,000,000 units (50 AIT)
```

## Step 3 — write the credential and the allow-list

```bash
# /etc/aitbc/credentials already exists on hub (root:aitbc 0750) holding
# other credentials — do NOT install -d it. Encrypt via a non-hanging
# recipe — 'systemd-creds encrypt - file' reads stdin SILENTLY until EOF
# (no prompt), so pipe it instead of typing at it:

# bash (hub's root shell):
read -rs OPSPASS && printf %s "$OPSPASS" | \
  systemd-creds encrypt --name=ops-wallet-pass - /etc/aitbc/credentials/ops-wallet-pass
unset OPSPASS
# zsh equivalent: read -rs "OPSPASS?"  — same printf pipeline.
chmod 600 /etc/aitbc/credentials/ops-wallet-pass
# hub's TPM2 reports 'partial' (systemd-analyze has-tpm2): the credential
# is sealed against the host key rather than a TPM — the service's
# systemd-creds decrypt path (or LoadCredentialEncrypted where the mount
# works) handles either.

# allow-list — start from the shipped example, edit to the real list:
install -m 600 -o root -g root \
  /opt/aitbc/apps/ops-signer/ops-signer.allow.example /etc/aitbc/ops-signer.allow
# verify contents (one address per line, comments allowed):
cat /etc/aitbc/ops-signer.allow
```

## Step 4 — install and start the unit

```bash
# ops-signer.env: policy values (root-owned, not a secret file)
install -m 600 -o root -g root /dev/null /etc/aitbc/ops-signer.env
cat >> /etc/aitbc/ops-signer.env <<'EOF'
OPS_SIGNER_SOCK=/run/aitbc-ops-signer.sock
OPS_SIGNER_GROUP=aitbc-ops
OPS_SIGNER_ALLOW_FILE=/etc/aitbc/ops-signer.allow
OPS_MAX_PER_TX=36000000
OPS_MAX_PER_DAY=180000000
OPS_FEE_UNITS=3600
OPS_LEDGER_PATH=/var/lib/aitbc-ops-signer/ledger.db
OPS_AUDIT_LOG=/var/lib/aitbc-ops-signer/audit.log
OPS_WALLET_PATH=/var/lib/aitbc/wallets/ops.json
OPS_SIGNER_RPC_URL=http://127.0.0.1:8202
EOF
# OPS_WALLET_PATH must match where step 1 put the wallet — it must be
# under /var/lib/aitbc (the unit's ProtectHome=yes hides /root).

# The unit's StateDirectory=aitbc-ops-signer creates /var/lib/aitbc-ops-signer
# (root:root 0700) and ReadWritePaths covers only it plus /run — the service
# creates the ledger and audit log itself on first write. Existing installs
# migrate per "Upgrading an existing install" below BEFORE enabling.

groupadd --system aitbc-ops   # the agent/operator client accounts join this group
install -m 644 -o root -g root \
  /opt/aitbc/apps/ops-signer/aitbc-ops-signer.service \
  /etc/systemd/system/aitbc-ops-signer.service
systemctl daemon-reload
systemctl enable --now aitbc-ops-signer
systemctl status aitbc-ops-signer --no-pager
journalctl -u aitbc-ops-signer -n 20 --no-pager
# expect a line starting:
#   ops signer starting: sock=/run/aitbc-ops-signer.sock group=aitbc-ops caps=36000000/180000000
#   (the logged line also ends with " allow_file=/etc/aitbc/ops-signer.allow")
ls -l /run/aitbc-ops-signer.sock   # srw-rw---- root aitbc-ops
# the socket can appear a moment after 'systemctl enable --now' returns —
# if ls shows nothing, re-run 'ls -l /run/aitbc-ops-signer.sock' once
# before treating it as a failure.
```

## Step 5 — dry-run, then the 1-unit canary

Dry-run runs every check (peer, allow-list, caps, memo) without signing
or sending — safe pre-flight:

```bash
python3 - <<'EOF'
import json, socket
s = socket.socket(socket.AF_UNIX); s.connect("/run/aitbc-ops-signer.sock")
s.sendall(json.dumps({"op":"sign_payment","to":"<allow-listed addr>",
                      "amount_units":1,"memo":"SEC-2","dry_run":True}).encode()+b"\n")
print(s.recv(4096).decode()); s.close()
EOF
# expect: {"ok": true, "result": "dry_run_pass"}
```

Canary — a 1-unit send to an allow-listed address:

```bash
python3 - <<'EOF'
import json, socket
s = socket.socket(socket.AF_UNIX); s.connect("/run/aitbc-ops-signer.sock")
s.sendall(json.dumps({"op":"sign_payment","to":"<allow-listed addr>",
                      "amount_units":1,"memo":"SEC-2"}).encode()+b"\n")
print(s.recv(4096).decode()); s.close()
EOF
# expect: {"ok": true, "result": "signed", "tx_hash": "0x…"}
# re-sending the identical memo+to+amount answers
#   {"ok": true, "result": "replay", "tx_hash": "0x…"} — the SAME hash,
#   marked replay in the reply and the audit line so it is not counted
#   as a second transfer (#3492)
```

Verify on-chain (read-only, on hub):

```bash
sqlite3 "file:/var/lib/aitbc/data/ait-hub.example.net/chain.db?mode=ro" \
  "SELECT block_height,type,sender,recipient,value,fee FROM \"transaction\"
    WHERE tx_hash='<pasted hash>'"
# expect TRANSFER, sender = ops address, value = 1, fee = 3600
tail -3 /var/lib/aitbc-ops-signer/audit.log   # one line, tx hash only
```

## Diagnosing `error`/`internal` on the canary

The journal carries a `sign request failed: <ClassName>: <message>`
WARNING per failed request since SEC-3b. To isolate the stage directly,
run this as root on hub — it exercises the same credential path the unit
sees and prints stage names + exception **class names only**:

```bash
set -a; . /etc/aitbc/ops-signer.env; set +a
cd /opt/aitbc && PYTHONPATH=/opt/aitbc:/opt/aitbc/apps/ops-signer/src \
  venv/bin/python - <<'EOF'
import sys
from aitbc_ops_signer.config import Config
from aitbc_ops_signer import signer

cfg = Config.from_env()

def stage(name, fn):
    try:
        out = fn()
    except Exception as e:
        print(f"{name}: FAIL ({type(e).__name__})")
        sys.exit(1)
    print(f"{name}: ok")
    return out

pw = stage("credential", lambda: signer._credential_password(cfg.credential_file))
wallet = stage("wallet decrypt", lambda: signer._load_wallet(cfg.wallet_path, pw))
key = stage("private key", lambda: signer._private_key(wallet))
http = signer.Signer(cfg)._http()
chain_id = stage("chain id", lambda: signer.resolve_chain_id(http))
stage("nonce", lambda: signer.fetch_nonce(http, wallet["address"]))
EOF
```

A plain root shell reproduces the unit's credential view on hub's LXC —
`CREDENTIALS_DIRECTORY` is unset there, so this runs the same
`systemd-creds decrypt` fallback the service uses.

## Refusal checks (optional pre-flight)

```bash
# not allow-listed -> {"ok":false,"result":"refused","reason":"not_allowlisted"}
# missing memo      -> {"ok":false,"result":"refused","reason":"bad_memo"}
# amount > cap      -> {"ok":false,"result":"refused","reason":"over_tx_cap"}
```

## Host notes

- **hub1 LXC drop-in:** hub1's container cannot apply several sandbox
  directives, so a *global* drop-in
  (`/run/systemd/system/service.d/zzz-lxc-service.conf`) disables
  `NoNewPrivileges`, `ProtectProc`/`ProcSubset`, `ProtectControlGroups`,
  `ProtectKernelTunables` and `PrivateNetwork` for **every** unit there.
  That is a host limitation, not a policy choice — the shipped unit
  keeps the full set regardless, and the directives the drop-in does
  not name (capability bounding, `ReadWritePaths`, `InaccessiblePaths`,
  `SystemCallFilter`, `Restrict*`, `UMask`, `PrivateDevices`) still
  apply on hub1. Re-check `systemctl cat aitbc-ops-signer` after host
  updates and remove the drop-in as soon as the platform allows.
- **State dir:** `/var/lib/aitbc-ops-signer/` (the unit's
  `StateDirectory`, root:root 0700) holds `ledger.db` and `audit.log`
  at 0600. It sits outside `/var/lib/aitbc` deliberately — any AITBC
  service can rename entries inside the aitbc-owned tree, so even a
  root-owned subdirectory there is swappable (#3496). The unit can
  write nothing else and cannot even see `/var/lib/aitbc/data` (chain
  dbs).
- **Plaintext keys refused (#3497):** `_load_wallet` requires the
  wallet's `private_key` to be the encrypted dict produced by
  `aitbc wallet create`. A wallet file carrying a bare hex key — the
  shape hub1 was found running — is refused at load, before any node
  contact. To repair such a wallet, recreate it with the CLI (which
  encrypts) and re-fund, or re-encrypt the key in place with
  `aitbc.security.encryption.encrypt_value` under the ops password.
- **hub1 decision (#3497):** hub1's signer was unusable by construction
  — plaintext wallet, no `/etc/aitbc/ops-signer.allow`, no
  `ops-wallet-pass` credential, and no client env referencing the
  socket — and hub1 is a demoted follower that originates no ops
  payments. It was disabled there (`systemctl disable --now
  aitbc-ops-signer`); the signer runs on hub only. If hub1 ever needs
  one, install it fully per this runbook — encrypted wallet, credential,
  allow-list — never by copying hub's wallet.

## Rollback

```bash
systemctl disable --now aitbc-ops-signer
rm /etc/systemd/system/aitbc-ops-signer.service && systemctl daemon-reload
```

The wallet file, allow-list, credential, ledger and audit log all stay
in place (nothing is deleted). If the wallet itself is ever suspect:
sweep its balance back to the funding wallet (normal operator send),
then re-run steps 1–5 with a fresh `ops-2` wallet and an updated
`OPS_WALLET_PATH`.

### Upgrading an existing install (#3496)

The ledger and audit trail moved out of `/var/lib/aitbc` (writable by
unprivileged AITBC services) into the unit's `StateDirectory` —
`/var/lib/aitbc-ops-signer/`, root-only 0700, files 0600. To migrate a
live install:

```bash
systemctl stop aitbc-ops-signer
install -d -m 700 -o root -g root /var/lib/aitbc-ops-signer
# ledger — pick whichever source exists (#3498-era dir or the original
# /var/lib/aitbc/data location):
for src in /var/lib/aitbc/ops-signer/ledger.db /var/lib/aitbc/data/ops-signer-ledger.db; do
  [ -f "$src" ] && mv "$src" /var/lib/aitbc-ops-signer/ledger.db && break
done
# audit log — same, whichever source exists:
for src in /var/lib/aitbc/ops-signer/audit.log /var/lib/aitbc/ops-signer-audit.log; do
  [ -f "$src" ] && mv "$src" /var/lib/aitbc-ops-signer/audit.log && break
done
chown root:root /var/lib/aitbc-ops-signer/* 2>/dev/null; chmod 600 /var/lib/aitbc-ops-signer/* 2>/dev/null
# update OPS_LEDGER_PATH/OPS_AUDIT_LOG in /etc/aitbc/ops-signer.env, install the
# new unit file (StateDirectory + UMask), then:
systemctl daemon-reload && systemctl start aitbc-ops-signer
# verify the dedupe survived: an identical retry must answer result=replay,
# not sign a second transfer.
```

Do NOT delete the old ledger without moving it — the spends rows are
the day-cap state and the #2827/#3491 dedupe/reconcile handle.

## What stays operator-owned

- the passphrase itself (typed once into `systemd-creds encrypt`);
- the float amount and any future changes to the caps;
- adding/removing allow-list entries;
- joining users to the `aitbc-ops` group (`usermod -aG aitbc-ops <user>`).
