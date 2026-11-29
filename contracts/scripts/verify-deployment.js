/**
 * Deployment verification script for AITBC smart contracts
 * Verifies contract deployments and performs basic health checks
 */

import { network as hardhatNetwork } from "hardhat";
const connection = await hardhatNetwork.getOrCreate();
const { ethers } = connection;
import fs from "fs";

// #3653: record keys are not always artifact names — deploy-automation
// records "AgentMarketV2" while the artifact/contract is
// AgentMarketplaceV2. Map known record keys to factory names; unknown
// keys fall back to the key itself.
const RECORD_KEY_TO_ARTIFACT = {
  AgentMarketV2: "AgentMarketplaceV2",
};

/**
 * Normalize the three record shapes into [{key, address}]:
 *  - array records: [{contract, address, ...}] (deployments-*.json)
 *  - {contracts: {name: address}} maps (the retired deployments.json shape)
 *  - flat {name: address} maps (deploy-automation's deployments-<net>.json)
 */
function normalizeDeployments(raw) {
  if (Array.isArray(raw)) {
    return raw
      .filter((e) => e && e.address && (e.contract || e.name))
      .map((e) => ({ key: e.contract || e.name, address: e.address }));
  }
  const map = raw.contracts && typeof raw.contracts === "object" ? raw.contracts : raw;
  return Object.entries(map)
    .filter(([, v]) => typeof v === "string" && ethers.isAddress(v))
    .map(([key, address]) => ({ key, address }));
}

async function main() {
  console.log("=== AITBC Smart Contract Deployment Verification ===");

  const network = await ethers.provider.getNetwork();
  console.log("Network:", network.name);
  console.log("Chain ID:", network.chainId.toString());

  // Load deployment addresses
  const deploymentFile = process.env.DEPLOYMENT_FILE || `deployments-${network.name}.json`;

  if (!fs.existsSync(deploymentFile)) {
    console.error(`Deployment file not found: ${deploymentFile}`);
    console.log("Usage: DEPLOYMENT_FILE=deployments-localhost.json npx hardhat run scripts/verify-deployment.js");
    process.exit(1);
  }

  const raw = JSON.parse(fs.readFileSync(deploymentFile, "utf8"));
  const deployments = normalizeDeployments(raw);
  if (deployments.length === 0) {
    console.error(`No contract entries found in ${deploymentFile}`);
    process.exit(1);
  }
  const byKey = Object.fromEntries(deployments.map((d) => [d.key, d.address]));
  console.log("\nLoaded deployments from:", deploymentFile);
  console.log(JSON.stringify(byKey, null, 2));

  const verificationResults = {};

  try {
    // Verify each contract
    for (const { key, address } of deployments) {
      console.log(`\n--- Verifying ${key} ---`);
      const result = await verifyContract(key, address);
      verificationResults[key] = result;
    }

    // Verify contract registry registrations (optional)
    console.log("\n--- Verifying Contract Registry ---");
    if (byKey.ContractRegistry) {
      const registryArtifact = RECORD_KEY_TO_ARTIFACT.ContractRegistry || "ContractRegistry";
      const ContractRegistry = await ethers.getContractFactory(registryArtifact);
      const registry = ContractRegistry.attach(byKey.ContractRegistry);

      // Record keys that should be registered in the registry
      const contractsToRegister = ["TreasuryManager", "AgentMarketV2", "RewardDistributor", "PerformanceAggregator"];

      for (const { key, address } of deployments) {
        if (key === "ContractRegistry" || key === "AIToken") continue;

        // Only check contracts that should be registered
        if (!contractsToRegister.includes(key)) {
          console.log(`⚠️  ${key} not expected to be in registry`);
          verificationResults[`${key}_registry`] = { success: true, skipped: true };
          continue;
        }

        const contractId = ethers.keccak256(ethers.toUtf8Bytes(key));
        try {
          const registeredAddress = await registry.getContract(contractId);

          if (registeredAddress.toLowerCase() === address.toLowerCase()) {
            console.log(`✅ ${key} registered correctly in registry`);
            verificationResults[`${key}_registry`] = { success: true, registered: true };
          } else {
            console.log(`❌ ${key} NOT registered in registry (expected: ${address}, got: ${registeredAddress})`);
            verificationResults[`${key}_registry`] = { success: false, registered: false };
          }
        } catch (error) {
          // ContractNotFound is acceptable - contract may not be registered yet
          if (error.message.includes("ContractNotFound")) {
            console.log(`⚠️  ${key} not registered in registry (acceptable - may be registered later)`);
            verificationResults[`${key}_registry`] = { success: true, skipped: true, notRegistered: true };
          } else {
            console.log(`❌ ${key} registry check failed: ${error.message}`);
            verificationResults[`${key}_registry`] = { success: false, error: error.message };
          }
        }
      }
    }

    // Verify TreasuryManager balance
    console.log("\n--- Verifying TreasuryManager Balance ---");
    if (byKey.TreasuryManager && byKey.AIToken) {
      const AIToken = await ethers.getContractFactory("AIToken");
      const aiToken = AIToken.attach(byKey.AIToken);

      const treasuryBalance = await aiToken.balanceOf(byKey.TreasuryManager);
      console.log("TreasuryManager balance:", ethers.formatEther(treasuryBalance), "AIT");

      verificationResults.TreasuryManagerBalance = {
        success: treasuryBalance > 0,
        balance: ethers.formatEther(treasuryBalance)
      };
    }

    // Summary
    console.log("\n=== Verification Summary ===");
    let allPassed = true;

    for (const [name, result] of Object.entries(verificationResults)) {
      const status = result.success ? "✅" : "❌";
      console.log(`${status} ${name}`);
      if (!result.success) allPassed = false;
    }

    if (allPassed) {
      console.log("\n✅ All verifications passed!");
      process.exit(0);
    } else {
      console.log("\n❌ Some verifications failed!");
      process.exit(1);
    }

  } catch (error) {
    console.error("\n❌ Verification failed:", error);
    process.exit(1);
  }
}

async function verifyContract(key, address) {
  try {
    // Check if address is valid
    if (!ethers.isAddress(address)) {
      console.log(`❌ Invalid address: ${address}`);
      return { success: false, error: "Invalid address" };
    }

    // Check if code exists at address
    const code = await ethers.provider.getCode(address);
    if (code === "0x") {
      console.log(`❌ No contract code at address: ${address}`);
      return { success: false, error: "No contract code" };
    }

    // Try to get contract instance — record keys may differ from artifact
    // names (#3653), so try the mapped artifact name first, then the key.
    const candidates = [RECORD_KEY_TO_ARTIFACT[key] || key, key];
    let contract;
    let lastErr;
    for (const artifactName of [...new Set(candidates)]) {
      try {
        const factory = await ethers.getContractFactory(artifactName);
        contract = factory.attach(address);
        break;
      } catch (e) {
        lastErr = e;
      }
    }
    if (!contract) {
      console.log(`⚠️  Could not attach contract ${key}: ${lastErr.message}`);
      return { success: false, error: lastErr.message };
    }

    console.log(`✅ Contract deployed at: ${address}`);

    // Try to call a view function to verify it's functional
    if (key === "AIToken" || key === "AITBCToken") {
      const totalSupply = await contract.totalSupply();
      console.log(`   Total Supply: ${ethers.formatEther(totalSupply)}`);
    } else if (key === "ContractRegistry") {
      const owner = await contract.owner();
      console.log(`   Owner: ${owner}`);
    } else if (key === "TreasuryManager") {
      const token = await contract.treasuryToken();
      console.log(`   Token: ${token}`);
    }

    return { success: true, address };

  } catch (error) {
    console.log(`❌ Verification error: ${error.message}`);
    return { success: false, error: error.message };
  }
}

main()
  .then(() => process.exit(0))
  .catch((error) => {
    console.error(error);
    process.exit(1);
  });
