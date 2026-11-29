/**
 * Deployment-record parsing helpers shared by the verify/deploy scripts.
 *
 * Committed deployments-*.json files come in three shapes:
 *  - array records: [{contract, address, ...}]
 *  - {contracts: {name: address}} maps (the retired deployments.json shape)
 *  - flat {name: address} maps (deploy-automation's deployments-<net>.json)
 *
 * Record keys are not always artifact names — deploy-automation records
 * "AgentMarketV2" while the artifact/contract is AgentMarketplaceV2.
 */
import { isAddress } from "viem";

// #3653: known record-key → artifact-name mismatches.
export const RECORD_KEY_TO_ARTIFACT = {
  AgentMarketV2: "AgentMarketplaceV2",
};

/**
 * Normalize any supported record shape into [{key, address}].
 * @param {unknown} raw parsed JSON
 * @returns {{key: string, address: string}[]}
 */
export function normalizeDeployments(raw) {
  if (Array.isArray(raw)) {
    return raw
      .filter((e) => e && typeof e.address === "string" && isAddress(e.address) && (e.contract || e.name))
      .map((e) => ({ key: e.contract || e.name, address: e.address }));
  }
  const map =
    raw && typeof raw === "object" && raw.contracts && typeof raw.contracts === "object" ? raw.contracts : raw;
  if (!map || typeof map !== "object") return [];
  return Object.entries(map)
    .filter(([, v]) => typeof v === "string" && isAddress(v))
    .map(([key, address]) => ({ key, address }));
}

/**
 * Artifact factory names to try for a record key, mapped name first.
 * @param {string} key record key
 * @returns {string[]} deduped candidate artifact names
 */
export function artifactCandidatesFor(key) {
  return [...new Set([RECORD_KEY_TO_ARTIFACT[key] || key, key])];
}
