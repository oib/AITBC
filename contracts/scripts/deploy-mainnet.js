#!/usr/bin/env node
/**
 * Deploy the mainnet contract set on chainId 1 — rebuilt on the
 * deploy-guards discipline (#3655). The previous version had no chain-id
 * check, no ownership handoff (every Ownable stayed with the disposable
 * deployer), deployed a 1B-supply "(Mock)" AIToken, and overwrote
 * deployments.json in the working directory.
 *
 * Required env:
 *   DEPLOYER_KEY_FILE      - mode-0600 key file (or PRIVATE_KEY fallback via
 *                            the hardhat network account).
 *   BRIDGE_REQUIRE_CHAIN_ID - must be "1"; checked before any key is read.
 *   OWNER_SAFE             - the multisig that takes ownership of every
 *                            Ownable contract; ownership is transferred and
 *                            read back per contract before the next deploy.
 *   PAYMENT_TOKEN          - the existing payment token address. There is
 *                            NO mock-token path: a mainnet deploy never
 *                            mints a placeholder token.
 *   CONFIRM_MAINNET_DEPLOY - must be "yes".
 *
 * Optional:
 *   MAINNET_DEPLOY_RECORD  - record path (default
 *                            contracts/deployments-mainnet.json; sibling
 *                            deployments-* records are refused).
 *   MAINNET_RPC_URL        - RPC for the `mainnet` hardhat network
 *                            (hardhat.config.js; key-file-only accounts).
 *   AITBC_DEPLOY_COMMIT / AITBC_DEPLOY_NOTE - record metadata.
 *
 *   npx hardhat run scripts/deploy-mainnet.js --network mainnet
 */
import { network as hardhatNetwork } from "hardhat";
import { execSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import {
  padPostDeployGas,
  readDeployerKeyFile,
  requireChainIdForKeyFile,
} from "./rehearsal/deploy-guards.js";

const connection = await hardhatNetwork.getOrCreate();
const { ethers } = connection;

const MAINNET_CHAIN_ID = 1;
const CONTRACTS_DIR = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const OWNER_ABI = [
  "function owner() view returns (address)",
  "function transferOwnership(address newOwner)",
];

function requireEnvAddress(name) {
  const value = process.env[name];
  if (!value || !ethers.isAddress(value)) {
    throw new Error(`${name} must be a valid address (got ${JSON.stringify(value)})`);
  }
  return ethers.getAddress(value);
}

/** Record path: default contracts/deployments-mainnet.json. Refuses paths
 *  that would clobber sibling deployment records. */
function resolveMainnetRecord(env) {
  const record = env.MAINNET_DEPLOY_RECORD;
  if (!record) return `${CONTRACTS_DIR}/deployments-mainnet.json`;
  const resolved = path.resolve(record);
  if (path.basename(resolved).startsWith("deployments-") && resolved !== path.resolve(`${CONTRACTS_DIR}/deployments-mainnet.json`)) {
    throw new Error(`refusing a record path that looks like a sibling deployments record: ${resolved}`);
  }
  return resolved;
}

async function main() {
  requireChainIdForKeyFile(process.env);
  const network = await ethers.provider.getNetwork();
  if (BigInt(network.chainId) !== BigInt(MAINNET_CHAIN_ID)) {
    throw new Error(`deploy-mainnet is chainId-1 only: refusing chainId ${network.chainId}`);
  }
  if (process.env.CONFIRM_MAINNET_DEPLOY !== "yes") {
    throw new Error("set CONFIRM_MAINNET_DEPLOY=yes — a mainnet deploy spends real funds");
  }

  const owner = requireEnvAddress("OWNER_SAFE");
  const paymentToken = requireEnvAddress("PAYMENT_TOKEN");
  const deployFile = resolveMainnetRecord(process.env);

  let deployer;
  const keyFile = process.env.DEPLOYER_KEY_FILE;
  if (keyFile) {
    deployer = new ethers.Wallet(readDeployerKeyFile(keyFile), ethers.provider);
  } else {
    [deployer] = await ethers.getSigners();
  }
  if (!deployer) throw new Error("no deployer account (set DEPLOYER_KEY_FILE)");

  const balance = await ethers.provider.getBalance(deployer.address);
  console.log(`Network:      ${network.name} (chainId ${network.chainId})`);
  console.log(`Deployer:     ${deployer.address} (${ethers.formatEther(balance)} ETH)`);
  console.log(`Owner (Safe): ${owner}`);
  console.log(`Payment token:${paymentToken}`);
  console.log(`Record:       ${deployFile}`);
  if (balance < ethers.parseEther("0.05")) {
    throw new Error("insufficient balance for a mainnet deploy");
  }

  const sendCall = async (label, to, data) => {
    let lastErr;
    for (let attempt = 0; attempt < 4; attempt++) {
      try {
        const estimate = await ethers.provider.estimateGas({ from: deployer.address, to, data });
        const tx = await deployer.sendTransaction({ to, data, gasLimit: padPostDeployGas(estimate) });
        const receipt = await tx.wait();
        if (!receipt || receipt.status !== 1) throw new Error(`${label} reverted: ${tx.hash}`);
        console.log(`${label}: ${tx.hash}`);
        return receipt;
      } catch (e) {
        lastErr = e;
        if (attempt === 3 || !/nonce too low|replacement transaction underpriced|already known|transaction underpriced/i.test(String(e))) throw e;
        await new Promise((r) => setTimeout(r, 4000));
      }
    }
    throw lastErr;
  };

  const deploy = async (name, args = []) => {
    const Factory = await ethers.getContractFactory(name, deployer);
    const contract = await Factory.deploy(...args);
    await contract.waitForDeployment();
    const address = await contract.getAddress();
    const tx = contract.deploymentTransaction();
    console.log(`${name} deployed: ${address} (${tx ? tx.hash : "?"})`);
    return { name, address, contract, txHash: tx ? tx.hash : null, args };
  };

  /** transferOwnership + read-back for Ownable contracts; skips non-Ownable. */
  const handoff = async (step) => {
    const probe = new ethers.Contract(step.address, OWNER_ABI, ethers.provider);
    let current;
    try {
      current = await probe.owner();
    } catch {
      console.log(`${step.name}: not Ownable — no handoff`);
      return;
    }
    if (current.toLowerCase() !== deployer.address.toLowerCase()) {
      console.log(`${step.name}: owner is ${current} — skipping handoff`);
      return;
    }
    await sendCall(
      `${step.name}.transferOwnership`,
      step.address,
      probe.interface.encodeFunctionData("transferOwnership", [owner])
    );
    let nowOwner = await probe.owner();
    for (let i = 0; i < 5 && nowOwner.toLowerCase() !== owner.toLowerCase(); i++) {
      await new Promise((r) => setTimeout(r, 2000));
      nowOwner = await probe.owner();
    }
    if (nowOwner.toLowerCase() !== owner.toLowerCase()) {
      throw new Error(`${step.name}: owner read-back is ${nowOwner}, expected ${owner} — aborting before further deploys`);
    }
    console.log(`${step.name}: owner -> ${owner} (read back)`);
  };

  const gitCommit = (() => {
    try {
      return execSync("git rev-parse HEAD", { cwd: CONTRACTS_DIR, encoding: "utf8" }).trim();
    } catch {
      return process.env.AITBC_DEPLOY_COMMIT || "unknown";
    }
  })();

  // Deploy order: verifiers first, then the money set. Every step is
  // recorded; the verifiers are not Ownable so handoff() skips them.
  const argNameSets = {
    ZKReceiptVerifier: [],
    Groth16Verifier: [],
    AgentWallet: ["_paymentToken"],
    AIPowerRental: ["_paymentToken", "_zkVerifier", "_groth16Verifier"],
    PerformanceVerifier: ["_zkVerifier", "_groth16Verifier", "_aiPowerRental"],
    AgentBounty: ["_paymentToken", "_performanceVerifier"],
    DynamicPricing: [],
    AgentStaking: ["_paymentToken", "_performanceVerifier"],
  };

  const steps = [];
  const recordStep = async (name, args) => {
    const step = await deploy(name, args);
    await handoff(step);
    steps.push(step);
    return step.address;
  };

  const zkVerifier = await recordStep("ZKReceiptVerifier", []);
  const groth16Verifier = await recordStep("Groth16Verifier", []);
  await recordStep("AgentWallet", [paymentToken]);
  const aiPowerRental = await recordStep("AIPowerRental", [paymentToken, zkVerifier, groth16Verifier]);
  const performanceVerifier = await recordStep("PerformanceVerifier", [zkVerifier, groth16Verifier, aiPowerRental]);
  await recordStep("AgentBounty", [paymentToken, performanceVerifier]);
  await recordStep("DynamicPricing", []);
  await recordStep("AgentStaking", [paymentToken, performanceVerifier]);

  // Record: append/upsert one entry per contract, same shape as
  // deployments-money-sepolia.json.
  const list = fs.existsSync(deployFile)
    ? JSON.parse(fs.readFileSync(deployFile, "utf8"))
    : [];
  const rows = Array.isArray(list) ? list : [list];
  for (const step of steps) {
    const names = argNameSets[step.name] || [];
    const constructorArgs = {};
    names.forEach((n, i) => (constructorArgs[n] = step.args[i]));
    const entry = {
      contract: step.name,
      address: step.address,
      deployer: deployer.address,
      owner,
      paymentToken,
      network: network.name,
      chainId: MAINNET_CHAIN_ID.toString(),
      timestamp: new Date().toISOString(),
      txHash: step.txHash,
      gitCommit,
      constructorArgs,
      note: process.env.AITBC_DEPLOY_NOTE || "mainnet deploy — ownership handed to OWNER_SAFE at deploy time",
    };
    const idx = rows.findIndex((r) => r.contract === step.name && r.address === step.address);
    if (idx >= 0) rows[idx] = entry; else rows.push(entry);
  }
  fs.writeFileSync(deployFile, JSON.stringify(rows, null, 2) + "\n");

  console.log("\nDeployment Summary:");
  for (const step of steps) console.log(`  ${step.name}: ${step.address} owner=${owner}`);
  console.log(`Record: ${deployFile}`);
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
