import { network as hardhatNetwork } from "hardhat";
import hre from "hardhat";
import { verifyContract } from "@nomicfoundation/hardhat-verify/verify";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
const connection = await hardhatNetwork.getOrCreate();

// Verify contracts recorded in a deployments-*.json array record (#3659/#3658).
//
// The old verify-contracts.js / verify-memory-contracts.js read a
// deployed-contracts-<network>.json record whose producers were deleted,
// used ghost contract names (AITBCToken, ZKVerifier), crashed on __dirname
// under ESM, and carried wrong constructor arguments for eight contracts.
// Both are deleted; this script is the replacement. It reads the array
// records the deploy scripts actually write and uses each entry's recorded
// constructorArgs — entries without them are skipped, never guessed.
//
//   VERIFY_RECORD=contracts/deployments-money-sepolia.json \
//   ETHERSCAN_API_KEY=... npx hardhat run scripts/verify-deployed.js --network sepolia
//
// Run it on the network the record describes (records carry network/chainId;
// the script does not second-guess them).

const CONTRACTS_DIR = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const recordFile = process.env.VERIFY_RECORD || `${CONTRACTS_DIR}/deployments-money-sepolia.json`;
const rows = JSON.parse(fs.readFileSync(recordFile, "utf8"));
const entries = Array.isArray(rows) ? rows : [rows];

async function main() {
  if (connection.networkName === "localhost" || connection.networkName === "hardhat") {
    console.log("skipping verification for local network");
    return;
  }
  if (!process.env.ETHERSCAN_API_KEY) {
    console.warn("ETHERSCAN_API_KEY is not set — verification will fail");
  }

  let verified = 0, skipped = 0, failed = 0;
  for (const entry of entries) {
    const label = `${entry.contract ?? "?"} ${entry.address ?? "?"}`;
    if (entry.deprecated || !entry.address) {
      console.log(`skip ${label} (deprecated or no address)`);
      skipped++;
      continue;
    }
    // constructorArgs absent -> skip; present (even {}) -> Object.values gives
    // the positional args in recorded order ([] for argless contracts).
    if (entry.constructorArgs === undefined) {
      console.log(`skip ${label} (no constructorArgs recorded)`);
      skipped++;
      continue;
    }
    try {
      const ctorArgs = Object.values(entry.constructorArgs);
      const ok = await verifyContract({ address: entry.address, constructorArgs: ctorArgs }, hre);
      console.log(`${ok ? "verified" : "not verified"} ${label}`);
      if (ok) verified++; else failed++;
    } catch (e) {
      console.error(`FAILED ${label}: ${e.shortMessage || e.message}`);
      failed++;
    }
  }
  console.log(`done: ${verified} verified, ${skipped} skipped, ${failed} failed`);
  if (failed > 0) process.exitCode = 1;
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
