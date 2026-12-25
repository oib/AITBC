# Gate-semantics table — RESET-VECTORS-2

Every height/activation setting that shapes consensus or admission behavior,
its code default, its deployed value on the pre-reset `ait-hub` chain (the `deployed` golden
profile, `DEPLOYED_PINS`; historical), its **bc-2 live** value (env read from all five hosts on
19 Nov 2026), the
comparison the code applies, the value that turns the rule **on from the first
produced block** of a `bc-2`-style chain, and what `0` actually does.

The trap this table exists for: **a gate height of `0` does not mean "on from
genesis" for most gates.** The version-resolution code treats `0`/falsy
thresholds as *inactive* — the rule never activates. Only the `>=`-style
non-version gates (`bridge_lock_leaf_v2_height`, `escrow_fee_sweep_pass_min_height`)
treat `0` as "on". The uniform bc-2 value is therefore **`1`**: every produced
block (heights >= 1) resolves to the newest armed ruleset — v27 on this
build — on both the producer and the replay path. Proven empirically by the
`gates1` profile.

Env names are the pydantic field names uppercased (`STATE_TRANSITION_V9_HEIGHT`,
`BRIDGE_LOCK_LEAF_V2_HEIGHT`, `ESCROW_FEE_SWEEP_PASS_MIN_HEIGHT`, ...).

## Version-resolution gates (consensus apply)

| setting | default | deployed | bc-2 live (hub/hub1/node1/node2/node0 env, read 19 Nov) | compare | on from block 1 | `0` does | source |
|---|---|---|---|---|---|---|---|
| `state_transition_v2_height` | 0 | 0 | 1 (env) | `> 0 and h >= t` | 1 | v2 inactive — replay falls to v1, producer still emits v2 (its tail is `if t > 0 and h < t: return 1; return 2`) | `state_transition.py:952-954, 1001-1004`; default `config.py:769` |
| `state_transition_v3_height` | 0 | 5470 | 1 (env) | `> 0 and h >= t` | 1 | v3 inactive (no custody escrow) | `state_transition.py:949-951, 998-1000`; default `config.py:773` |
| `state_transition_v4_height` | 11000 | 11000 | 1 (env) | `> 0 and h >= t` | 1 | v4 inactive | `state_transition.py:946-948, 995-997`; default `config.py:779` |
| `state_transition_v5_height` | 24000 | 24000 | 1 (env) | `> 0 and h >= t` | 1 | v5 inactive — lenient authorities (no fail-closed) | `state_transition.py:943-945, 992-994`; default `config.py:787` |
| `state_transition_v6_height` | 0 | 0 | 1 (env) | `> 0 and h >= t` | 1 | v6 inactive — bridge refunds unbound | `state_transition.py:940-942, 989-991`; default `config.py:794` |
| `state_transition_v7_height` | 24650 | 24650 | 1 (env) | `> 0 and h >= t` | 1 | v7 inactive | `state_transition.py:937-939, 986-988`; default `config.py:802` |
| `state_transition_v8_height` | 24800 | 24800 | 1 (env) | `> 0 and h >= t` | 1 | v8 inactive — and below it the unauthenticated `block_metadata.state_transition_version` stamp **wins** (any relay picks the rules); at/above it the stamp is advisory | `state_transition.py:923-936, 983-985`; default `config.py:817` |
| `state_transition_v9_height` | 30400 | 30400 | 1 (env) | truthy `and h >= t` | 1 | v9 inactive — signatures not enforced | `state_transition.py:980-982`; default `config.py:832` |
| `state_transition_v10_height` | 32100 | 32100 | 1 (env) | truthy `and h >= t` | 1 | v10 inactive | `state_transition.py:977-979`; default `config.py:843` |
| `state_transition_v11_height` | 35400 | 35400 | 1 (env) | truthy `and h >= t` | 1 | v11 inactive | `state_transition.py:974-976`; default `config.py:858` |
| `state_transition_v12_height` | 37500 | 37500 | 1 (env) | truthy `and h >= t` | 1 | v12 inactive | `state_transition.py:971-973`; default `config.py:873` |
| `state_transition_v13_height` | 46100 (`SHARED_ACTIVATION_HEIGHT`, `config.py:57`; `V13_HEIGHT_NOT_ARMED=2**62` parks it, `config.py:47`) | 46100 | 1 (env) | truthy `and h >= t` | 1 | v13 inactive — executes unbound to proposals | `state_transition.py:968-970`; default `config.py:881` |
| `state_transition_v14_height` | 46100 | 46100 | 1 (env) | truthy `and h >= t` | 1 | v14 inactive — no aux-state-root commit/check, unreadable bridge leaves grandfathered | `state_transition.py:965-967`; default `config.py:890` |
| `state_transition_v15_height` | None (`config.py:898`; unset = unarmed) | 0 — never set on the corpus chain (bc-2 carries 1732) | 1732 (env) | truthy `and h >= t` | — | v15 inactive — `edge_node_registration` stays committed | `state_transition.py:965-966`; default `config.py:898` |
| `state_transition_v16_height` | unset | — (unpinned) | 6500 (env) | truthy `and h >= t` | 1 | v16 inactive — GPU_ALLOCATE keeps minting `alloc_<uuid4>` when `allocation_id` is omitted; missing `gpu_id` dies at apply | `state_transition.py` cascade; field `config.py` ~L906 (GPU-ADMISSION-1 #384) |
| `state_transition_v17_height` | 8900 (code-pinned, `config.py:946`) | — | code-pinned 8900 (no env) | truthy `and h >= t` | 1 | v17 inactive — unsigned `STAKE_LOCK`/`STAKE_RELEASE`/`BOUNTY_*` stay rejected as `missing_signature` even with `payload.auth`; HTLC/AUTO_STAKE rejected at every version | `state_transition.py` cascade; field `config.py:946` (BNT-1 revival) |
| `state_transition_v18_height` | 9600 (code-pinned, `config.py:958`) | 9600 — armed fleet-wide 2026-10-28, live on bc-2 | 9600 (env) | truthy `and h >= t` | 1 | v18 inactive — apply stays nondeterministic: `secrets.token_hex` liquidity stake ids and `datetime.now(UTC)` on the apply path (locked_until, accrual, bond verdict) instead of tx-hash-derived ids and the sealed header timestamp | `state_transition.py` cascade top (`:967-969`); field `config.py:958` (v14-aux-root-nondeterminism remediation) |
| `state_transition_v19_height` | None (`config.py:994`; unset = unarmed) | 0 — not set on the pre-reset `ait-hub` fleet (no `STATE_TRANSITION_V19_HEIGHT` in the hub's node env files, 2 Nov) | unset (no env; rules apply via the v26 cascade) | truthy `and h >= t` | 1 | v19 inactive — a `BOND_LOCK` top-up on a bond whose row is not `status=active` is still admitted and raises `amount` while the row keeps its terminal status (the stranded-funds bug, BOND-LOCK-TOPUP-SLASHED-1 #782) | `state_transition.py:972-973`; refusal `state_transition.py:1842-1857` (`block_version >= 19`), admission `rpc/transactions.py:243-261`; field `config.py:994` |
| `state_transition_v20_height` | None (unset = unarmed) | 18200 — armed fleet-wide, live on bc-2 | 18200 (env) | truthy `and h >= t` | 1 | v20 inactive — unsigned `value` may diverge from signed `amount` (#1066) and a `BOND_LOCK` signer need not be the payload provider nor bounded lock_days (#1067) | `state_transition.py:1384-1391`, `:1853-1868` (`block_version >= 20`); field `config.py` after v19 |
| `state_transition_v21_height` | None (unset = unarmed) | 0 — not set on the pre-reset `ait-hub` fleet; operator pin 22000 named on #1142 for the bc-2 restart wave | 22000 (env) | truthy `and h >= t` | 1 | v21 inactive — `AGENT_SESSION_*` replay as generic transfers; session-bound `TRANSFER`/`ESCROW_LOCK` need no `payload.session_id`; no `agent_spend_ledger` charge (AGENT-SPEND-B-1 #1142) | `state_transition.py` cascade top, validate tail + apply tail (`block_version >= 21`), admission `rpc/transactions.py`; `agent_spend.py`; field `config.py` after v20 |
| `state_transition_v22_height` | None (unset = unarmed) | 0 — not set on the pre-reset `ait-hub` fleet; activation is a separate operator pin with the validator restart wave | 20100 (env) | truthy `and h >= t` | 1 | v22 inactive — `BOND_RELEASE`/`BOND_LOCK` keep pre-fix semantics: payload.provider need not equal the signer or persisted `bond.provider` (BOND-RELEASE-001 #1166), top-ups on others' bonds and indefinite lock extension via repeated top-ups (BOND-LOCK-TOPUP-PROVIDER-MISMATCH #1167), NULL `locked_until` stays immediately releasable | `state_transition.py` cascade top (`get_block_version_for_height`), shared `bond_tx_verdict` + validate tail (`block_version >= 22`), `_handle_bond_transaction` defense (`block_version >= 22`), admission `rpc/transactions.py`; `PROTOCOL_MAX_LOCK_DURATION` compile-time constant; field `config.py` after v21 |
| `state_transition_v23_height` | None (unset = unarmed) | 0 — not set on the pre-reset `ait-hub` fleet; activation is a separate operator pin in the post-#752-legs restart wave | 21570 (env) | truthy `and h >= t` | 1 | v23 inactive — `ESCROW_RELEASE`/`ESCROW_REFUND`/`ESCROW_FEE_SWEEP` keep custody-balance semantics: third-party tips raise payout entitlement beyond the job obligation (#1232), fee sweep can drain locked custody (#1230) | `state_transition.py` cascade top (`get_block_version_for_height`), `_escrow_obligation_state`/`_escrow_lock_beneficiaries` + validate tail (`block_version >= 23`), `build_escrow_context` obligation fields + sequential fallback, `pure_state_transition.py` deltas (`block_version >= 23`), admission `admission_authority.py` + `rpc/transactions.py`; field `config.py` after v22 |
| `state_transition_v24_height`| None (unset = unarmed) | 0 — not set on the pre-reset `ait-hub` fleet; activation is a separate operator pin (#1314 R1/R2 wave) | unset (applies via the v26 cascade) | truthy `and h >= t` | 1 | v24 inactive — no identity-map invalidation after raw-SQL writes, no authoritative scalar reads at V1/V5 sites, no per-tx Transaction-row flush on the proposer (#1314) | `state_transition.py` cascade top (`get_block_version_for_height`), `v24_rules.py`, `database.py` `ParitySession`, `authoritative_reads.py`, V1/V5 sites (`block_version >= 24`), `poa.py` R2 flush sites, `sync_block_import.py` nonce mirror; field `config.py` after v23 |
| `state_transition_v25_height`| None (unset = unarmed) | 0 — not set on the pre-reset `ait-hub` fleet; activation is a separate operator pin (#1566 wave) | unset (applies via the v26 cascade) | truthy `and h >= t` | 1 | v25 inactive — GPU_REGISTER `price_per_hour` stays parse-only: negative/NaN/Infinity/oversized prices still apply exactly as sealed history recorded them | `state_transition.py` cascade top (`get_block_version_for_height`), GPU_REGISTER validate tail + `handle_gpu_registration` (`block_version >= 25`, `_gpu_price_per_hour_in_range`); field `config.py` after v24 |
| `state_transition_v26_height`| None (unset = unarmed) | 0 — not set on the pre-reset `ait-hub` fleet; activation is a separate operator pin (#2186 wave) | 31800 (env) | truthy `and h >= t` | 1 | v26 inactive — pre-registered bridge mutations stay governed by the node-local `block_scoped_preregistered_transactions` setting (fleet true, env-false refused at construction); no behaviour change on the corpus | `state_transition_txmeta.py` `get_block_version_for_height` + `block_scoped_preregistered(_for_next_block)`; poa gate `poa_tx_pipeline._seq_block_scoped_credit`; RPC sites `bridge_transfer_intake`/`bridge_transfer_confirm`; field `config.py` after v25 |
| `state_transition_v27_height`| None (unset = unarmed) | 0 — not set on the pre-reset `ait-hub` fleet; activation is a separate operator pin after every validator runs the code (#2252) | 33000 (env; armed 19 Nov, #2252) | truthy `and h >= t` | 1 | v27 inactive — a tx carrying `bridge_signature` still has its nonce rewritten to the account's live nonce at apply (a second same-nonce BRIDGE_LOCK fails signature verification); no behaviour change on the corpus | `state_transition_txmeta.py` `get_block_version_for_height` + `use_account_nonce_override` (`_is_signed_bridge_lock`: BRIDGE_LOCK with a bridge_signature); callers `poa_tx_pipeline._seq_apply_and_record`, `sync_block_import*`, `poa._`; field `config.py` after v26 |
| `state_transition_v28_height`| None (unset = unarmed) | 0 — not set on the fleet; activation is a separate operator pin with the validator restart wave (#2403) | unset | truthy `and h >= t` | 1 | v28 inactive — `GPU_DEALLOCATE` has no consensus meaning: refused at the door and at validation rather than sealed as a plain transfer | `state_transition_validation_gpu.py` `_vt_gpu_deallocate` (`block_version >= 28`), `state/gpu_resources.py` `gpu_deallocate_error` shared with admission `rpc/transactions.py`; field `config.py` after v27 |
| `state_transition_v29_height`| None (unset = unarmed) | 0 — not set on the fleet; activation is a separate operator pin after every validator runs the code (#2480) | unset | truthy `and h >= t` | 1 | v29 inactive — an operator-shaped `payload.auth` (signed message with no account `nonce`) on a gossip-admissible protocol type may lack `auth_nonce` and its `auth.signature` may be applied repeatedly under fresh envelope nonce/fee (the #2480 replay); no behaviour change on the corpus | `state_transition_validation.py` `_vt_protocol_auth_replay` (`block_version >= 29`), same-block `_processed_auth_ids` + sealed-row `protocol_auth_identity_sealed` keyed on (signer, auth_nonce) — signature re-encodings cannot mint a fresh burn key (#2485); producer side `rpc/utils.py` `_operator_auth_nonce_present`; field `config.py` after v28 |
| `state_transition_v30_height`| None (unset = unarmed) | 0 — not set on the fleet; activation is a separate operator pin after every validator runs the code (#2484) | unset | truthy `and h >= t` | 1 | v30 inactive — a `BOUNTY_PAYOUT`/`BOUNTY_REFUND` may push a bounty's total outflow past its summed `BOUNTY_LOCK` value, or pay one `submission_id` twice, with fresh signed auths (distinct authorizations, so the v29 one-shot bound does not see them); no behaviour change on the corpus | `state_transition_validation.py` `_vt_bounty_invariants` (`block_version >= 30`), same-block `_block_bounty_out`/`_block_bounty_subs` + sealed-row `protocol_escrow.bounty_flow_state`; field `config.py` after v29 |
| `state_transition_v31_height`| None (unset = unarmed) | 0 — not set on the fleet; activation is a separate operator pin after every validator runs the code (#2789) | unset | truthy `and h >= t` | 1 | v31 inactive — a tx may carry NaN `value`/`fee` (survives every comparison guard, then `balance ± NaN` binds NULL through sqlite3 and NULLs account balances) or `Infinity` (OverflowError inside `int()`); no behaviour change on the corpus | `state_transition_validation.py` `_vt_finite_amounts` (`block_version >= 31`), strict-int `value`/`fee`/`amount` (bool excluded); `_vt_prepare` v20 amount-compare except widened with `OverflowError`; producer side `rpc/utils.py` `normalize_transaction_data` already emits int; field `config.py` after v30 |
| `state_transition_v32_height`| None (unset = unarmed) | 0 — not set on the fleet; activation is a separate operator pin after every validator runs the code (#3069) | unset | truthy `and h >= t` | 1 | v32 inactive — a tx may carry negative `value`/`fee`: validation's balance check passes trivially while apply raises, leaving a validate-pass/apply-raise divergence (unimportable block); no behaviour change on the corpus | `state_transition_validation.py` `_vt_nonnegative_amounts` (`block_version >= 32`), `value >= 0 and fee >= 0` after `_vt_finite_amounts` guarantees ints; mempool intake already rejects negatives; field `config.py` after v31 |
| `state_transition_v33_height`| None (unset = unarmed) | 0 — not set on the fleet; activation is a separate operator pin after every validator runs the code (#3983) | unset | truthy `and h >= t` | 1 | v33 inactive — `GPU_DEREGISTER` may still leave `active` allocation rows behind, so a deactivated GPU can report active allocations forever; no behaviour change on the corpus | `state_transition_validation_gpu.py` `_vt_gpu_deregister` (`block_version >= 33`), shared `state/gpu_resources.py` `gpu_deregister_error(..., require_no_active_allocations=True)` + admission `rpc/transactions.py`; explicit closure path is v28 `GPU_DEALLOCATE`; field `config.py` after v32 |
| `state_transition_v34_height`| None (unset = unarmed) | 0 — not set on the fleet; activation is a separate operator pin after every validator runs the code (#4967) | unset | truthy `and h >= t` | 1 | v34 inactive — nonce-ahead apply refusals defer forever (a dead nonce gap squats the pool until manual refill; #4810 semantics preserved); no behaviour change on the corpus | `consensus/poa_proposal_gates.py` `_drop_deferrable_nonce_rejections` (`_nonce_gap_bound_armed` via `get_block_version_for_height`), TTL `mempool_nonce_gap_deferral_ttl_seconds` (config_node.py); bound state is proposer-local, terminal `nonce_gap_unfilled` propagates via `rejected_txs` block metadata; field `config.py` after v33 |
| `state_transition_v35_height`| None (unset = unarmed) | 0 — not set on the fleet; activation is a separate operator pin after every validator runs the code (#5032) | unset | truthy `and h >= t` | 1 | v35 inactive — ``_realize_fixed_apy`` re-pays the whole lifetime fixed-APY on every claim/withdraw (the audited #5032 defect is *retained* for replay fidelity); no behaviour change on the corpus | `state/liquidity.py` `_realize_fixed_apy` (`LIQUIDITY_APY_DELTA_RUNG`, `block_version` threaded from both apply paths); watermark column `liquidity_stake.fixed_rewards_realized`; field `config.py` after v34 |
| `state_transition_v36_height`| None (unset = unarmed) | 0 — not set on the fleet; activation is a separate operator pin after every validator runs the code (#5031) | unset | truthy `and h >= t` | 1 | v36 inactive — unsigned protocol transfers may carry a nonzero fee (the escrow-burn vector) and releases may partially spend their locks (the stranding vector); both stay exploitable by design below the rung for replay fidelity; no corpus change (the stream's releases are exact-sum and fee-0) | `state_transition_validation.py` `_vt_protocol_auth_fee_zero`, `state_transition_payload_auth.py` `_load_claimed_locks` exact-sum at v36; field `config.py` after v34 |
| `state_transition_v38_height`| None (unset = unarmed) | 0 — not set on the fleet; activation is a separate operator pin after every validator runs the code (#5048) | unset | truthy `and h >= t` | 1 | v38 inactive — stake/bounty locks need not pay their protocol escrow and non-escrow locks count as locked principal (the escrow-drain vector); both stay possible by design below the rung for replay fidelity — golden synthetic history carries non-escrow locks, so the corpus pins this divergence surface; no corpus change because the stream's real-history locks all pay the correct escrow and the synthetic cases already fail at lower rungs under gates1 | `state_transition_validation.py` `_vt_lock_recipient_escrow`, `state_transition_payload_auth.py` `_load_claimed_locks` recipient check at v38, `protocol_escrow.py` `bounty_flow_state(only_escrow_locks=)`; field `config.py` after v36 |

| `state_transition_v37_height`| None (unset = unarmed) | 0 — not set on the fleet; activation is a separate operator pin after every validator runs the code (#5039). v35/v36 are sibling audit rows in flight; the cascade skips unset numbers so the gap is harmless in either landing order | unset | truthy `and h >= t` | 1 | v37 inactive — IPFS_SUBSCRIPTION payload fields need only exist with the right sign: a 2**63 `duration_blocks`/`quota_bytes` passes validation and raises OverflowError at flush, a list `island_id` raises sqlite3.ProgrammingError, and the proposer aborts the whole block proposal for it — repeatable at no cost since the sender is never charged and the rejection never propagates (AUDIT-IPFS-SUB-UNBOUNDED-FIELDS-1 #5039); no behaviour change on the corpus: the one real-history vector (stream/5469, 100000 blocks / 10 GiB / 36-char island id) passes every bound with headroom | `state_transition_validation.py` `_vt_ipfs_subscription` v37 tail (strict typing + caps + accumulated row-quota bound) + `pure_state_transition_compute.py` `_ipfs_subscription_v37_field_error` shared bounds (`IPFS_SUB_MAX_*`), threaded `block_version` through `_pre_transfer_validation_delta`; field `config.py` after v34 |
| `state_transition_v39_height`| None (unset = unarmed) | 0 — not set on the fleet; activation is a separate operator pin after every validator runs the code (#5033). Renumbered from the v37 allocation that collided with #5039; v38 is #5048's | unset | truthy `and h >= t` | 1 | v39 inactive — fixed-APY realizations dilute into pool-wide reward_per_share (the late-large-staker harvest stays possible); the corpus carries no liquidity traffic so no corpus change beyond the version stamp | `state/liquidity.py` `_realize_fixed_apy` per-stake credit at v39 (`LIQUIDITY_APY_PER_STAKE_RUNG`), `liquidity_stake.fixed_rewards_pending`; field `config.py` after v38 |
| `state_transition_v40_height`| None (unset = unarmed) | 0 — not set on the fleet; activation is a separate operator pin after every validator runs the code (#5072) | unset | truthy `and h >= t` | 1 | v40 inactive — the six unsigned payload-auth types need no canonical custody legs at consensus: a rogue proposer bypassing admission crafts releases/unbonds debiting any victim EOA or escrow-sender locks laundering shared custody through the bounty system (AUDIT-BN-PROTOCOL-ESCROW-LEGS-CONSENSUS-1); the corpus carries four synthetic wrong-leg releases, all already rejected on other grounds — the re-record changes only their rejection *reasons* (leg binding fires first), zero verdict changes; bc-2 recon 2026-12-22 found every sealed row of the six types canonical | `state_transition_validation.py` `_vt_protocol_escrow_legs` (positive leg table + keyless-negative binding) after `_vt_lock_recipient_escrow`; field `config.py` after v39 |
| `state_transition_v41_height` | None (unset = unarmed) | 0 — not set on the fleet; activation is a separate operator pin after every validator runs the code — a bundled rung activating BOTH #5040 and #5074 | unset | truthy `and h >= t` | 1 | v41 inactive — (1) zero-quota IPFS subscriptions validate and are charged while never able to serve a byte (#5040, AUDIT-IPFS-SUB-ZERO-QUOTA-1); (2) a second BRIDGE_RELEASE for one transfer_id is not refused at consensus: two confirms racing a second boundary under the pre-#4430 clock-salted hash credited 1.0 AIT twice on bc-2-island-1 (h27007/h27009, transfer `a5a7dd9f…`, #5074 AUDIT-BN-RELEASE-DEDUP-1), defence in depth behind the #4430 creation-path fix. The corpus carries neither a zero-quota subscription nor a duplicate-transfer release pair, so the re-record is pure version-stamp renumbering (461/461 files diff solely 40->41), zero verdict or reason changes; the live duplicate pair sits far below any activation height, replay byte-identical | (1) `state_transition_validation.py` `_vt_ipfs_subscription` zero-quota refusal + `pure_state_transition_compute.py` `_ipfs_subscription_field_error` same gate; (2) `_vt_bridge_release_dedup` chain member seated before `_vt_bridge_credit` + resolver `_sealed_release_credit_hash` in `state_transition_escrow.py`; field `config.py` after v40 |
| `state_transition_v42_height` | None (unset = unarmed) | 0 — not set on the fleet; activation is a separate operator pin after every validator runs the code (#5118) | unset | truthy `and h >= t` | 1 | v42 inactive — a second GOVERNANCE_PROPOSE for an existing proposal_id seals regardless of sender, and the newest-wins execution binding resolves it without a sender check: any account can replace the payload executors sign, up to one rewriting `governance_executors` to the stranger (#5118, AUDIT-BN-REPROPOSE-REPLACES-PAYLOAD-1). Post-rung a re-propose is valid only when every sealed propose for the id carries its sender — the deliberate same-sender amendment path is untouched. The corpus carries no re-proposal cases, so the re-record is pure version-stamp renumbering (461/461 files diff solely 41→42), zero verdict or reason changes; no re-proposals exist on any live chain (bc-2 recon 2026-12-23: all 12 proposals carry exactly one PROPOSE) | `state_transition_authority.py` `_governance_reproposal_sender_error` — sender-set comparison, `block_height IS NOT NULL` + `status NOT IN (rejected, failed)`, order-invariant; validation chain `_vt_governance_propose` + admission parity `rpc/transactions.py` `_admission_governance_propose_gate`; field `config.py` after v41 |
| `state_transition_v45_height` | None (unset = unarmed) | 0 — not set on the fleet; activation is a separate operator pin after every validator runs the code (#5162). v43/v44 are #5133's/#5164's sibling audit rows in flight; the cascade skips unset numbers so the gaps are harmless in any landing order | unset | truthy `and h >= t` | 1 | v45 inactive — two PROPOSEs for one id sealed in the same block resolve by physical insertion order, which is not canonical across nodes (a transaction first rejected on one node and sealed later inserts in a different position there), so two nodes can disagree about the same EXECUTE's validity — a silent fork surface even though the auditor could not produce a live split (#5162, AUDIT-BN-PROPOSE-SAME-BLOCK-ORDER-1). Post-rung the resolution order is `block_height DESC, nonce DESC, tx_hash DESC` — the sender's last sealed intent wins (coherent with the in-block ascending-nonce application order) and the chain-unique hash closes totality, so resolution is a pure function of the canonical rows. The corpus carries no same-height duplicated-id propose pairs, so the re-record is pure version-stamp renumbering (462/462 files diff solely in `block_version`, 42 → 45 skipping the unregistered sibling rungs), zero verdict or reason changes | `state_transition_authority.py` `_sealed_propose_row` — the one ordering implementation shared by validation/apply (via `_sealed_propose_execution_payload`) and the RPC route; version threading `_governance_binding_verdict`/`_governance_execute_binding_verdict` gain `block_version`; RPC `rpc/transactions.py` `get_sealed_governance_proposal` resolves at next-block version; field `config.py` after v43 |
| `state_transition_v44_height` | None (unset = unarmed) | 0 — not set on the fleet; activation is a separate operator pin after every validator runs the code (#5164). v43 is #5133's sibling audit row in flight; the cascade skips unset numbers so the gap is harmless in either landing order | unset | truthy `and h >= t` | 1 | v44 inactive — AGENT_SESSION_GRANT `expires_at_height`/`agent_id` and GPU_REGISTER `memory_gb`/`model` need only loosely exist: a 2**63 expiry or memory passes validation and raises OverflowError at the SQLite bind, a lone-surrogate text field raises UnicodeEncodeError at the flush, and pre-#5164-part-1 either raise aborted the whole block proposal — repeatable at no cost (AUDIT-BC-PAYLOAD-BLOCK-DROP-1). Post-rung the shapes are refused at validation and at mempool admission. The part-3 fuzz harness additionally proved sibling text fields carry the same class — a surrogate `session_id`/`gpu_id` crashes validation itself on its first bind — so strict typing + UTF-8 + length covers every text field of both types; the corpus carries neither type at all, so the re-record is pure version-stamp renumbering, zero verdict or reason changes | `pure_state_transition_compute.py` `_agent_session_grant_v44_field_error`/`_gpu_register_v44_field_error` shared strictness; grant threading `agent_spend.py` `agent_spend_verdict(block_version=)` into `_grant_payload_verdict`; validation `state_transition_validation_gpu.py` `_vt_gpu_register_fields` v44 tail; admission `rpc/transactions.py` `_admission_gpu_register_gate` + version-threaded `_admission_agent_spend_gate`; part 1 (containment, no height) `consensus/poa_tx_pipeline.py` per-tx savepoint; field `config.py` after v43 |

| `state_transition_v43_height` | None (unset = unarmed) | 0 — not set on the fleet; activation is a separate operator pin after every validator runs the code (#5133) | unset | truthy `and h >= t` | 1 | v43 inactive — the liquidity-withdraw consent `payload.forfeit_fixed_apy` counts on truthiness, so the string "false" (and "0", 1, "true") forfeits the staker's remaining fixed APY against the reader's intent (#5133, AUDIT-BN-FORFEIT-FLAG-TRUTHY-1); post-rung only the boolean `true` consents. The corpus carries no truthy-string withdraw cases, so the re-record is pure version-stamp renumbering, zero verdict changes | `state/liquidity.py` strict-boolean consent check (`block_version >= 43`); field `config.py` after v42 |
| `state_transition_v44_height` | None (unset = unarmed) | 0 — not set on the fleet; activation is a separate operator pin after every validator runs the code (#5189) | unset | truthy `and h >= t` | 1 | v44 inactive — an IPFS_SUBSCRIPTION renewal blind-adds `quota_bytes` into the row: book 1 PiB briefly, renew with 1 byte for years and the record carries the PiB to the far-future expiry; post-expiry renewals resurrect dead quota (#5189, AUDIT-IPFS-SUB-STORAGE-NOT-ENFORCED-1). Post-rung the renewal re-books the declared quota (the expiry merge is untouched — the time side is #5038). The live-chain read the audit published (2026-12-23: 8 subscription records, bookings 0.004–12 GiB) shows no obviously accumulated rows, but the divergence class is renewal-dependent rather than row-dependent: replay is byte-identical below whatever arming height the operator pins, and renewals below that height keep legacy semantics exactly; validation at v44 skips the additive row-total projection (vacuous under replacement). Corpus re-record verified at registration: deployed/gates0 byte-identical, 461/461 gates1 files diff solely in `block_version` 42→44 (full-json comparison with the key stripped), zero verdict or reason changes | `state/state_transition_handlers.py` `_handle_ipfs_subscription` + `state/pure_state_transition.py` `_upsert_ipfs_subscription` replacement gate, `state/state_transition_validation.py` `_vt_ipfs_subscription` v44 tail; field `config.py` after v43 |
| `state_transition_v47_height` | None (unset = unarmed) | 0 — not set on the fleet; activation is a separate operator pin after every validator runs the code (#5038). v44 could not carry this row: v45/v46 armed at 69650 cumulatively take v44 live, so a v44-keyed change would rewrite validation of already-sealed heights (#5246) | unset | truthy `and h >= t` | 1 | v47 inactive — an IPFS_SUBSCRIPTION renewal merges as `expiry = max(old_expiry, current + duration)`: renewing an active subscription throws away the time still left (the audit's repro: 1000 blocks bought, 1000 more bought 100 blocks later — 2 AIT for 1100 blocks of service, and the same shape exists in live rows on hub, #5038 AUDIT-IPFS-SUB-RENEWAL-LOSES-TIME-1). Post-rung the expiry extends from `max(old_expiry, current)` by exactly the paid duration — time always stacks, dead time never resurrects. The quota side is untouched by this rung (#5189's re-booking activated at v44); the composed post-rung truth is the union — time stacks AND quota re-books. The corpus carries exactly one subscription tx and zero renewal shapes, so the re-record is pure version-stamp renumbering (461/462 gates1 files diff solely in `block_version` 46→47, verified by full-json comparison with the key stripped; deployed/gates0 byte-identical), zero verdict, reason, balance, or state-root changes | `state/state_transition_handlers.py` `_handle_ipfs_subscription` + `state/pure_state_transition.py` `_upsert_ipfs_subscription` stacking gate — both writers, identical arithmetic; field `config.py` after v44 |
| `state_transition_v48_height` | None (unset = unarmed) | 0 — not set on the fleet; activation is a separate operator pin after every validator runs the code (#5252) | unset | truthy `and h >= t` | 1 | v48 inactive — a GOVERNANCE_EXECUTE declined at apply seals as a normal transaction while the duplicate refusal reads bare tx-existence: every resend then declines as "already executed", the approved change can never take effect, and the RPC endpoint plus the governance service report it executed (#5252 AUDIT-GOV-REFUSED-EXECUTE-SHOWN-EXECUTED-1). Post-rung the duplicate refusal is applied-aware — `evaluate_governance_executions` reconstructs apply-truth from canonical rows per-height-era and a resend after a decline can apply once its decline condition passes (validation and apply share the one implementation). The corpus carries 14 governance executes across 19 proposals with zero same-proposal duplicates and zero same-or-earlier-block ordering shapes, so the re-record is pure version-stamp renumbering, zero verdict, reason, balance, or state-root changes | `state/state_transition_handlers.py` `_handle_governance_execute` duplicate check + `state/state_transition_authority.py` `evaluate_governance_executions` + validation verdict — one implementation; field `config.py` after v47 |
| `state_transition_v49_height` | None (unset = unarmed) | 0 — not set on the fleet; activation is a separate operator pin after every validator runs the code (#5249) | unset | truthy `and h >= t` | 1 | v49 inactive — the spender named which session counted and only that one's limit applied, so whoever held the agent key could accept a second, unlimited session next to the owner's (a stranger's grant or a self-grant) and walk past the cap: the audit reproduced 500,000,000 units spent against a 1,000,000 daily cap (#5249 AUDIT-BN-SESSION-LIMIT-BYPASS-1). Post-rung `AGENT_SESSION_ACCEPT` activates the session only while every currently-active session of the same agent shares the session's owner — the oldest active session deciding multi-owner legacy ties, canonical tie-break (created height, session id) — checked at the accept, never the grant, because only the accept-time read catches the grant-that-waits ordering (operator ruling, 24 Dec). The corpus carries zero `AGENT_SESSION_ACCEPT` transactions, so the re-record is pure version-stamp renumbering (461/461 gates1 files diff solely in `block_version` 48→49, verified by full-json comparison with the key stripped; deployed/gates0 byte-identical), zero verdict, reason, balance, or state-root changes | `state/agent_spend.py` `_accept_verdict` same-owner clause + `_active_sessions_of_agent` + `_same_owner_decider`; field `config.py` after v48 |
| `state_transition_v50_height` | None (unset = unarmed) | 0 — not set on the fleet; activation is a separate operator pin after every validator runs the code (#5250) | unset | truthy `and h >= t` | 1 | v50 inactive — an IPFS_SUBSCRIPTION renewal booking MORE storage carried the big quota across the whole cheap window: a long cheap small booking plus a one-block big renewal priced 1 PiB for five million blocks at 63 AIT in the audit's reproduction (#5250, AUDIT-IPFS-SUB-SMALL-THEN-BIG-1). Post-rung the remaining time shrinks to what the money already paid buys at the bigger size — `remaining = remaining * old GiB // new GiB` in whole-GiB price steps — before the newly paid duration is added; equality stays pure v47 stacking, less storage stays v47 untouched. The corpus carries exactly one subscription tx and zero renewal shapes, so the registration re-record (composed with v49) was pure version-stamp renumbering (461/461 gates1 files diffing solely in `block_version` 49→50, verified by full-json comparison with the key stripped; deployed/gates0 byte-identical), zero verdict, reason, balance, or state-root changes | `state/state_transition_handlers.py` `_handle_ipfs_subscription` + `state/pure_state_transition.py` `_upsert_ipfs_subscription` time-shrink step, both writers identical arithmetic; field `config.py` after v49 |
| `state_transition_v51_height` | None (unset = unarmed) | 0 — not set on the fleet; activation is a separate operator pin after every validator runs the code — a mid-rollout mixed set would store different types and fork (#5289) | unset | truthy `and h >= t` | 1 | v51 inactive — validation and apply resolve the payload type but both persistence pipelines stored the envelope's outer type, so a payload-typed release sealing as TRANSFER is invisible to the only-once readers (lock already released, bounty in/out totals, proposal already executed) and the same stake lock pays out as often as the sender resubmits — with other people's stakes in the escrow (#5289, AUDIT-BN-PAYLOAD-TYPE-STORAGE-1). Post-rung the sealed row stores the RESOLVED type — what the transaction consensus-wise was; releases sealed pre-rung under the envelope type stay invisible to the lookups, the standard consensus-migration shape accepted deliberately. The live chain verifiably carries zero rows where the two resolutions differ, so the re-record is pure version-stamp renumbering (461/461 gates1 files diff solely in `block_version` 50→54 composed with v52/v53/v54, verified by full-json comparison with the key stripped; deployed/gates0 byte-identical), zero verdict, reason, balance, or state-root changes | `state` persistence pipelines resolved-type store; field `config.py` after v50 |
| `state_transition_v52_height` | None (unset = unarmed) | 0 — not set on the fleet; activation is a fleet-uniform operator pin (#5293) | unset | truthy `and h >= t` | 1 | v52 inactive — a block whose header timestamp is missing or unparseable imported with `datetime.now` substituted — a different value on every importing node for the same block hash — and a missing account/side-table root skipped its comparison entirely, the account-root protection additionally hostage to whether `SYNC_REQUIRE_STATE_ROOT_HEIGHT` was loaded (the `sync_cli` hole) (#5293, AUDIT-BN-MISSING-HEADER-FIELD-SKIPS-CHECK-1). Post-rung the import refuses all three shapes before any state mutation — the hash covers the time text so refusal is the only coherent verdict, and absence is a malformed header, not a comparison outcome, so refusal fires even when comparison is skipped for bulk catch-up. Pre-rung replay byte-identical; the corpus is real sealed history with well-formed headers, so the re-record is pure version-stamp renumbering (composed 50→54, see v51) | `sync_block_import_validation.py` header-field refusals + shared timestamp-parse helper; field `config.py` after v51 |
| `state_transition_v53_height` | None (unset = unarmed) | 0 — not set on the fleet; activation is a fleet-uniform operator pin (#5300) | unset | truthy `and h >= t` | 1 | v53 inactive — the `rejected_txs` block metadata is unsigned (outside the signed header and the block hash), so a relay could inject fabricated entries into served copies and the #5070 stranded-stake repair treated any entry as chain-attested death proof: fabricated entries kill locks the dead never lost (#5300, AUDIT-BN-UNSIGNED-REJECTED-TXS). Post-rung the import re-validates every entry before replicating it: the verification ignores the unsigned free-text reason and asks the terminal-death property — the sender's confirmed nonce in post-application state has passed the stamped nonce, a slot that can never be retried — and entries without that proof are stripped from what the node stores and acts on. Metadata becomes a hint that triggers verification, never evidence; deaths without a reproducible terminal proof never count as death proof (validator ruling: stranded stakes stay stranded rather than dying on fabricated evidence). Hardened further under #5307 before the rung ever armed: sender/nonce are read from the actual transaction resolved in the local mempool, never from the attacker-controlled entry, and nonce-exempt protocol writes can never be proven dead by a nonce. The corpus carries no rejection-metadata shapes the rule alters, so the re-record is pure version-stamp renumbering (composed 50→54, see v51) | `sync_block_import_mempool.py` `_verified_death_entries` + the metadata sanitization before the block-row copy; field `config.py` after v52 |
| `state_transition_v54_height` | None (unset = unarmed) | 0 — not set on the fleet; activation is a fleet-uniform operator pin (#5306) | unset | truthy `and h >= t` | 1 | v54 inactive — since v20 the block hash covers tx hashes, not contents, and the bridge-credit signature resolves semantic fields payload-first-then-top-level, so a BRIDGE_REFUND/BRIDGE_RELEASE copy with `transfer_id`/`lock_tx_hash` moved to the top level validates and applies identically while storing a payload the payload-only payment lookups (refund/release dedup, finalizer, confirm, reconcile) cannot read — the payment returns to pending and is paid again, with a chain split on the second credit (#5306, AUDIT-BN-BRIDGE-CREDIT-FIELDS-MOVED-1). Post-rung the importer canonicalizes the stored payload — the key fields are copied into the payload when absent there, so the two valid wire forms of the same logical transaction store identically; the full delivered form survives in `envelope` either way. The live chain scan found 5 BRIDGE_REFUND and 4 BRIDGE_RELEASE rows all carrying their payload keys, so the re-record is pure version-stamp renumbering (composed 50→54, see v51) | `state/state_transition_validation.py` `_vt_bridge_payload_fields` chain check + both application paths; field `config.py` after v53 |
| `state_transition_v55_height` | None (unset = unarmed) | 0 — not set on the fleet; activation is a fleet-uniform operator pin, and it MUST be pinned before `CONSENSUS_CHAIN_SLASHING_ENABLED` is armed anywhere (#5309) | unset | truthy `and h >= t` | 1 | v55 inactive — the `validator_deactivation` table was in no state hash: a validator removal applied on one node and skipped on another diverged the table with no block ever refused, silent until chain slashing arms and the divergent validator sets produce divergent consensus (#5309, AUDIT-BN-VALIDATOR-REMOVAL-UNHASHED-1). Post-rung the table joins the committed side-table hash set — single apply-only writer as a pure function of the sealed marker tx, so the aux check stays verifiable — and the table is empty fleet-wide at registration, so a rung pinned before the first marker transitions the hash cleanly. The corpus re-record is the first registration whose rung visibly engages a hash: 461/461 gates1 files diff in exactly `block_version` (54→55) and the two side-table fingerprints, the fingerprint shift verified as a pure uniform function of the table-set — 126 distinct pre-fingerprints each mapping to exactly one post-value, zero content-dependent splits — with zero verdict, reason, balance, or account-root changes; deployed/gates0 byte-identical | `state/side_root_shadow.py` `COMMITTED_TABLES_V55` + `committed_tables_for_version`; field `config.py` after v54 |
Replay-path readers: `get_block_version` (`state_transition.py:906-955`)
checks the v8 switch first (`:923-924`), then walks v7..v2 with `> 0 and
height >= t`, stamp wins below v8.
Producer-path readers: `get_block_version_for_height`
(`state_transition.py:958-1014`) walks v21..v9 on truthiness, v8..v3 on
`> 0`, and has the v2 special tail (`if t > 0 and h < t: return 1;
return 2` — with t=0 the `return 2` always hits). The two tails disagree
under all-zero: replay v1, producer v2 — a produced block would not replay
under the rules it was built with. `gates1` removes the divergence: both
paths resolve **1** at height 0 and **29** at every height >= 1.

### Producer-side stamp

- `poa.py:786` — new blocks stamp
  `block_metadata.state_transition_version = get_block_version_for_height(next_height)`;
  under `gates1` every produced block (h >= 1) stamps **27**.
- `poa.py:1153, 1265, 2126` — block building uses the same function; the
  `>= 14` at `:1265` gates aux-root production.
- `remote_attestation.py:183` — `>= 9` check on produced heights.
- `sync_block_import.py:719` — aux root recorded only `block_version >= 14`;
  `:801` — v14 aux-root recompute-and-reject on import.
- `state_transition.py:1445` — v14 BRIDGE_LOCK unreadable-leaf refusal.

## Non-version `>=` gates

| setting | default | deployed | bc-2 live (hub/hub1/node1/node2/node0 env, read 19 Nov) | compare | on from block 1 | `0` does | source |
|---|---|---|---|---|---|---|---|
| `bridge_lock_leaf_v2_height` | `None` | 51000 | 1 (env) | `threshold is not None and height >= threshold` | 1 | **active from every nonnegative height** (opposite trap: 0 turns it ON, not off); `None` disables | `cross_chain/bridge_leaf.py:19-24`; read at `bridge_root_shadow.py:61,67`; default `config.py:710` |
| `escrow_fee_sweep_pass_min_height` | 35400 | 35400 | 1 (env) | `min_height < setting` ⇒ RPC refuses | 1 | sweep pass allowed from height 0 — same "on" direction as 1 for first-block purposes; RPC/sweeper side only, never consulted by apply/replay | `rpc/escrow_routes.py:1103-1109`; `rpc/escrow_settlement_sweeper.py:304,617,628,931`; default `config.py:208` |

## RPC / admission-side height reads (not apply-path)

These mirror consensus gates for early client-visible refusals. With all
version gates at 1 they evaluate "post-gate" on a bc-2 chain from block 1 —
consistent with apply.

| read site | setting | compare | effect |
|---|---|---|---|
| `rpc/staking.py:259`, `rpc/agent_staking.py:250` | `state_transition_v4_height` | `current_height >= t` | stake-release maturity precheck (mirrors v4 window) |
| `rpc/escrow_routes.py:636` | `state_transition_v3_height` | `block_height < t` ⇒ v2-era warning | custody-era routing hint |
| `rpc/transactions.py:206` | v11 via `get_block_version_for_height` | `< 11` ⇒ refuse | ESCROW_FEE_SWEEP admission |
| `rpc/transactions.py:216` | v10 via `get_block_version_for_height` | `< 10` ⇒ refuse | GPU_DEREGISTER admission |

## Boolean flags — not height gates; the release sets each deliberately

On/off switches, not activation heights — do not fold them into the "every
gate at 1" statement. Deployed values sampled from the live service envs
(node2 + hub `aitbc-blockchain-{node,rpc,p2p}` and bridge units); anything
not listed as observed carries its code default.

| setting | code default | deployed (observed) | suggested bc-2 | source |
|---|---|---|---|---|
| `bridge_lock_require_replay_guard` | false | **true** (env) | true | `config.py:535` |
| `cross_chain_require_replay_guard` | false | **true** (env) | true | `config.py:542` |
| `side_root_shadow_enabled` | false | **true** (env) | true | `config.py:718` |
| `bridge_root_shadow_check` | false | unset → false | false | `config.py:701` |
| `parallel_tx_validation` | false | unset → false | false | `config.py:638` |
| `consensus_enforce_proposer_schedule` | true | unset → true | true | `config.py:970` |
| `proposal_freshness_check_enabled` | true | unset → true | true | `config.py:976` |
| `bridge_release_enabled` | false | unset → false | false (release decision) | `config.py:516` |
| `bridge_relayer_enabled` | true | unset → true | true | `config.py:569` |
| `bridge_multisig_enabled` | false | unset → false (env comment says "production fleet: true" — not observed in sampled envs; decide at release) | release decision | `config.py:585` |
| `multi_validator_min_attestations` | — | **2** (env) | 2 (3-of-4 rehearsal) | env observed |

The sync/gossip flag family (`sync_*_enabled`, `gossip_auth_enabled`,
`auto_resync_enabled`, `periodic_sync_enabled`, `subscription_enabled`,
`cross_site_sync_enabled` — `config.py:92-404`) is operational plumbing, not
consensus: inherit live values unless the release decides otherwise.

## Armed features on bc-2 (live env, read 19 Nov 2026)

Not height gates in the table above; each is a deliberate env setting. Code defaults are dormant.

| setting | code default | bc-2 live | note |
|---|---|---|---|
| `mempool_reservation_enabled` | **true** since #5257 (was false — the legacy delete-on-read drain took a tx out of the pool while its block was still being built, and a signer paying again in that window was handed the same nonce twice, AUDIT-OPSSIGN-NONCE-REUSE-DURING-BUILD-1; the whole validator fleet already ran it armed) | **true** (`blockchain.env` on hub, hub1, node1, node2; not node0 — node0 now picks up the armed default) | #1300 reservation drain |
| `attestation_wait_when_certificate_covers_seconds` | None | **2.0** (`node.env` on hub, hub1, node1, node2; also `node-island.env` on hub1, node1; not node0) | #2232 bounded wait when a PBFT certificate already covers the minimum |
| `attestation_post_quorum_linger_seconds` | 0.0 | **2.0** (`node.env` on hub, hub1, node1, node2; node0 via `aitbc-blockchain-node.env`) | |
| `attestation_round_lock_enabled` | false | **true** (`blockchain.env` on hub, hub1, node1, node2; not node0) | |
| `block_scoped_preregistered_transactions` | see v26 | **true** (env) | v26 row |
| `bridge_reconcile_enabled` / `bridge_reconcile_dry_run` | false / true | **true / true** on all five hosts since 19 Nov (#2257) | node-local bookkeeping reconciler, dry-run only; the live flip is a separate operator go |
| `bridge_pbft_commit_proof_height` | None | **31300** in `blockchain-island.env` on hub1 and node1 only (19 Nov); not in `blockchain.env` anywhere | #2249; island-side arm — partial vs the bc-2 hosts, see #2249 spec |
| `consensus_domain_separation_height` | None | unset | #1298 stays dormant |
| `sync_fork_apply_probe_enabled` | false | unset | #1322 stays dormant |

The `deployed` golden profile and `DEPLOYED_PINS` still carry the pre-reset
`ait-hub` pins (v3=5470, v4=11000 ... leaf_v2=51000) and v16-v27 at 0 — they
are a historical regression baseline, not the bc-2 fleet. A bc-2 profile is a
separate decision.

## Proven answers (gates1 profile, 67-case synthetic + 389-block real stream)

- **Uniform `1` is sufficient.** No gate needs another value: every falsy-skip
  gate activates at h>=1 with `height >= 1` true; both `>=`-style gates
  activate at h>=1 too. No stop-trigger setting exists where `1` would trip
  an early boundary.
- **h0:** replay `get_block_version` = 1, producer `for_height` = 1 — agree.
  Genesis is prebuilt, not produced, so this only matters for replaying a
  supplied block 0.
- **h1+:** both paths = **21**. A producer-built block (stamped 21) is
  accepted by the replay path at the same height; an unstamped or mis-stamped
  (stamp=1) block also resolves 21 — stamps cannot downgrade post-v8 blocks.
- **v14 aux-root from block 1:** the v14 rule requires `aux_state_root` on
  import (`sync_block_import.py:801`) and refuses unreadable bridge leaves
  (`state_transition.py:1445`) — both live on the empty h1 block; recorded in
  `firstblock-empty-h1`.
- **`escrow_fee_sweep_pass_min_height=1`:** RPC/sweeper only; apply never
  reads it. `1` is the semantically right "from block 1" value (0 would also
  permit it but means "no minimum").
- **Rejects preserved under gates1:** double bridge-refund, unsigned
  transfer/lock/release (v9), unsigned/mis-signed execute (v9 +
  executors fail-closed), no-payload propose (v13), unknown/duplicate
  proposal (v13 binding), bad-value parameter_change (v12), wrong-authority
  release (v5), deactivated-GPU allocate / non-registrant deregister (v10),
  wrong-recipient fee sweep (v11), unreadable bridge leaf (v14),
  immature/spent stake release (v4) — all recorded in
  `expected/gates1/synthetic/`. At v17+ an unsigned
  `STAKE_*`/`BOUNTY_*` emission additionally needs a verified, field-bound
  `payload.auth` to seal; unsigned HTLC/AUTO_STAKE carry none and stay
  rejected.
- **Era-dependent diffs vs `deployed`:** 55 of 67 cases differ —
  every one because the case deliberately sits below a deployed pin
  (unsigned txs at v1-v8 heights, executes before v13 binding, sweeps
  before v11, stake releases in the v1 era). Breakdown: **12 identical**
  (the post-gate v13/v14/leafv2/aux band — byte-identical between
  `deployed` and `gates1`), **30 version-only** (same verdict, same
  reason, different resolved version), **21 verdict flips**,
  **4 state-only**. No unexpected diff exists.

## Corpus re-recording log

- **#5043 (AUDIT-IPFS-SUB-EXPIRY-HEIGHT-SOURCE-1, 22 Dec 2026):** subscription
  expiry now derives from the applied block's height (`(height - 1) +
  duration_blocks`) instead of `max(Block.height)` at apply time. In-order
  contiguous apply is byte-identical — the row read deterministically yielded
  `height - 1` there — so no version rung is needed and real chain history
  replays exactly. The stream corpus is a *non-contiguous sample* (the vector
  before 5469 sits at 2951), so the old recording captured the sampling
  artifact `2951 + duration` rather than any value a contiguous chain ever
  computed; post-fix the recording carries the deterministic correct value.
  Re-recorded all three profiles: every diff is a fingerprint-only rewrite
  (296 deployed vectors, one line each) — zero verdict, balance, or state-root
  changes. Pre-existing orthogonal drift on main at the time: the synthetic
  `aux-root-v14-block` plain-TRANSFER vector mismatched on unmodified main
  (2 diffs, reproduced in isolation) yet its recording needed no update here —
  mechanism unexplained, but demonstrably unrelated to this change (a plain
  TRANSFER cannot reach the expiry write path). Left as-is.

- **#5072 (AUDIT-BN-PROTOCOL-ESCROW-LEGS-CONSENSUS-1, 22 Dec 2026):** consensus
  validation now binds the canonical custody legs of the six unsigned
  payload-auth protocol types behind the v40 rung. Re-recorded `gates1` only:
  461 files, 465 semantic diffs verified file-by-file — 461 pure version-stamp
  renumbering (39 → 40, every entry embeds the newest armed ruleset) plus
  exactly 4 rejection-*reason* refinements on the synthetic
  `stake-release-signed-*` vectors: those envelopes carry a non-escrow sender
  and were already rejected on lock-binding or payload grounds, so the leg
  binding (ordered earlier in the validation chain) now refuses them first.
  Zero verdict, balance, or state-root changes; `deployed`/`gates0` needed no
  re-record (0 mismatches, the rung is dormant there).

- **#5118 (AUDIT-BN-REPROPOSE-REPLACES-PAYLOAD-1, 23 Dec 2026):** consensus
  validation now binds a re-proposal to the original sender behind the v42
  rung — a PROPOSE for an id whose sealed propose chain carries a different
  sender refuses at validation and at mempool admission alike. Re-recorded
  `gates1` only: 461 files, every diff verified file-by-file as pure
  version-stamp renumbering (41 → 42) — the corpus carries no re-proposal
  cases, so there are zero verdict, reason, balance, or state-root changes;
  `deployed`/`gates0` needed no re-record (the rung is dormant there).

- **#5162 (AUDIT-BN-PROPOSE-SAME-BLOCK-ORDER-1, 23 Dec 2026):** the sealed-propose
  execution binding now orders same-height candidates by `nonce DESC, tx_hash DESC`
  behind the v45 rung instead of physical row order — a canonical resolution for
  a shape that was a silent fork surface. Re-recorded `gates1` only: 462 files,
  every diff verified as pure version-stamp renumbering (461 files stamp 42 → 45 —
  skipping v43/v44, sibling rungs registered in their own in-flight branches and
  absent here; one metadata file carries no stamp) — the corpus holds no
  same-height duplicated-id propose pair, so there are zero verdict, reason,
  balance, or state-root changes; `deployed`/`gates0` needed no re-record (the
  rung is dormant there). Merge-sequencing note: #5164's v44 re-records the same
  files in its own branch; whichever lands second must regenerate or take the
  regenerated corpus — the final stamps converge at the higher rung either way,
  so the resolution is mechanical.
- **#5167/#5169 (AUDIT-CHAIN-AGENTSESCROW-1 / AUDIT-CHAIN-AGENTSELFREVOKE-1,
  24 Dec 2026):** agent-session consent-binding behind the v46 rung
  (``state_transition_v46_height``) — a GRANT
  now writes a *pending* session that binds only once the named agent signs
  the new zero-value lifecycle type ``AGENT_SESSION_ACCEPT``; REVOKE becomes
  owner-only; grants naming the consensus-known keyless protocol escrows
  (stake/bounty/HTLC/bond) refuse at validation and at the mempool door;
  expiry ends the binding itself. Activation state lives in the new
  ``agent_spend_activation`` table, which joins the committed fingerprint set
  at v46 — the separate-table shape (rather than a session-table column) is
  what keeps pre-v46 canonical digests byte-identical across the upgrade.
  Re-recorded `gates1` only: 461 files, every diff verified file-by-file as
  exactly two explainable shapes — pure version-stamp renumbering (42 → 46,
  the highest armed rung in this branch) and the committed-fingerprint
  re-shape from the empty activation table joining the digest set. Zero
  verdict, reason, balance, or account state-root changes (the corpus carries
  no agent-session cases); `deployed`/`gates0` needed no re-record (the rung
  is dormant there). Note for the merge: v44/v45 are in-flight in sibling
  branches — whichever order the rungs land, each branch's corpus records
  its own cascade shape.

- **#5038 (AUDIT-IPFS-SUB-RENEWAL-LOSES-TIME-1, 24 Dec 2026):** renewal
  time-stacking behind the v47 rung (``state_transition_v47_height``) — the
  union the #5038/#5189 composition reconciles to: time stacks AND quota
  re-books. The v44 key was impossible in the safe direction (#5246): the
  69650 arming carries v44 live cumulatively, so the row keys on v47.
  Re-recorded `gates1` only: 462 files — one byte-identical (the corpus's
  one subscription tx is a first purchase, never a renewal, so nothing it
  records can diverge), 461 diffing solely in ``block_version`` 46 → 47
  (verified by full-json comparison with the key stripped), zero verdict,
  reason, balance, or state-root changes; `deployed`/`gates0` needed no
  re-record (dormant there). The pre-v47 era the replay preserves is the
  post-69650 live present: non-stacking merge AND re-booked quota.
