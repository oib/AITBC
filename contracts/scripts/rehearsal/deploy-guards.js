/**
 * Guards for deploy-bridge.js's DEPLOYER_KEY_FILE path — pure functions so
 * the hardhat suite can exercise every refusal without a network.
 *
 * The DEPLOYER_KEY_FILE path is the rehearsal/throwaway-key path: when it is
 * used, the script must be explicit about the chain (BRIDGE_REQUIRE_CHAIN_ID)
 * and about where the deployment record goes (BRIDGE_DEPLOY_RECORD, never the
 * real contracts/deployments-bridge-*.json files or anywhere inside
 * contracts/). When DEPLOYER_KEY_FILE is unset the historical behaviour is
 * byte-identical.
 */
import path from "node:path";

// Re-exported for the deploy scripts that import it from this module; the
// implementation lives in ../deployer-key-file.js so hardhat.config.js can
// use the same key-file discipline without loading this file's deps.
export { readDeployerKeyFile } from "../deployer-key-file.js";

const REAL_RECORD_RE = /^deployments-bridge-.*\.json$/;

/**
 * DEPLOY-BRIDGE-GAS-1: floor for post-deploy owner calls. During REDEPLOY-2
 * ethers' auto-estimate priced transferOwnership at 17,466 gas while the
 * real send needed 30,424 — the padded estimate (est + est/3) still lands
 * under that, so a floor sized ~2x the observed use is applied on top.
 * Unused gas is refunded; an under-priced owner call reverts the deploy.
 */
export const MIN_POST_DEPLOY_GAS = 60_000n;

export function padPostDeployGas(estimate) {
  const padded = estimate + estimate / 3n;
  return padded < MIN_POST_DEPLOY_GAS ? MIN_POST_DEPLOY_GAS : padded;
}

/** With DEPLOYER_KEY_FILE set, the chain must be pinned — checked before any
 *  key file is touched. */
export function requireChainIdForKeyFile(env) {
  if (env.DEPLOYER_KEY_FILE && !env.BRIDGE_REQUIRE_CHAIN_ID) {
    throw new Error(
      "BRIDGE_REQUIRE_CHAIN_ID is required when DEPLOYER_KEY_FILE is set — a key file must never guess the chain"
    );
  }
}

/**
 * Resolve the deployment-record path. With DEPLOYER_KEY_FILE set the record
 * must be explicit and must not collide with the real records: no basename
 * matching deployments-bridge-*.json and nothing inside contractsDir. Without
 * DEPLOYER_KEY_FILE the previous behaviour is preserved (env override or the
 * network-named default).
 */
export function resolveDeployRecord(env, contractsDir, networkName) {
  const record = env.BRIDGE_DEPLOY_RECORD;
  if (!env.DEPLOYER_KEY_FILE) {
    // Unchanged historical behaviour: raw env value or the
    // "<contractsDir>/deployments-bridge-<network>.json" template verbatim.
    return record || `${contractsDir}/deployments-bridge-${networkName}.json`;
  }
  if (!record) {
    throw new Error(
      "BRIDGE_DEPLOY_RECORD is required when DEPLOYER_KEY_FILE is set — a rehearsal must never touch the real deployments records"
    );
  }
  const resolved = path.resolve(record);
  if (REAL_RECORD_RE.test(path.basename(resolved))) {
    throw new Error(`refusing a record path named like a real deployments file: ${resolved}`);
  }
  if (path.dirname(resolved) === path.resolve(contractsDir)) {
    throw new Error(`refusing a record path inside contracts/ next to the real records: ${resolved}`);
  }
  return resolved;
}
