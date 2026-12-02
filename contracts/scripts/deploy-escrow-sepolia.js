/**
 * Redeploy EscrowService alone on Sepolia (#3516).
 *
 * The money-suite deploy (deploy-money-sepolia.js, #1557) shipped
 * setReleaseCondition with an unconditional requiredVerifications =
 * oracleVerificationThreshold — a depositor-seeded single-oracle panel
 * could never reach its threshold. The fix (eba2a82f23, #3508) derives the
 * threshold from the real panel size; this script redeploys only
 * EscrowService so the live rehearsal instance carries it. The other
 * money contracts are untouched — their addresses come from env with the
 * live deployments-money-sepolia.json values as defaults.
 *
 * DEFAULT MODE IS A DRY RUN: prints the plan (constructor args, post-deploy
 * owner calls, record path) and broadcasts nothing. Pass --live (or
 * ESCROW_DEPLOY_LIVE=1) to deploy — operator GO is a separate gate, same
 * as the suite deploy.
 *
 *   npx hardhat run scripts/deploy-escrow-sepolia.js --network sepolia
 *   npx hardhat run scripts/deploy-escrow-sepolia.js --network sepolia --live
 *
 * Env (same conventions as deploy-money-sepolia.js):
 *   DEPLOYER_KEY_FILE          - 0600 file holding the deployer key.
 *   BRIDGE_REQUIRE_CHAIN_ID    - must be 11155111 when the key file is set.
 *   ETH_RPC_URL                - Sepolia RPC (hardhat.config sepolia net).
 *   PAYMENT_TOKEN              - default Sepolia AIT 0x87fC…23A.
 *   AIPOWER_RENTAL_ADDRESS     - default live 0x7bD9…986B.
 *   PAYMENT_PROCESSOR_ADDRESS  - default live 0x535d…6d5b.
 *   OWNER_ADDRESS              - post-deploy owner; default the 2-of-3 Safe
 *                                0xdd32…aC7.
 *   ESCROW_ORACLES             - comma-separated authorizeOracle each.
 *   ESCROW_ARBITERS            - comma-separated authorizeArbiter each.
 *   ESCROW_ORACLE_THRESHOLD    - setOracleVerificationThreshold (1..10).
 *   ESCROW_ORACLE_DELAY        - setOracleVerificationDelay (seconds).
 *   ESCROW_SERVICE_ADDRESS      - resume: attach to an already-deployed
 *                                EscrowService instead of deploying anew
 *                                (used when a prior --live deployed but
 *                                died before the post-deploy calls).
 *   MONEY_DEPLOY_RECORD        - record path override (default
 *                                contracts/deployments-money-sepolia.json).
 *   AITBC_DEPLOY_COMMIT / AITBC_DEPLOY_NOTE - record stamps.
 */
import { network as hardhatNetwork } from "hardhat";
import { execSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import {
  padPostDeployGas,
  readDeployerKeyFile,
  requireChainIdForKeyFile,
} from "./rehearsal/deploy-guards.js";
import { postDeployCalls } from "./deploy-money-sepolia-lib.js";

const connection = await hardhatNetwork.getOrCreate();
const { ethers } = connection;

const SEPOLIA_CHAIN_ID = 11155111;
const DEFAULT_PAYMENT_TOKEN = "0x87fCf1bB267Bd4d56539b22f4e44137dCF71423A";
// Live money-suite addresses (deployments-money-sepolia.json, #1557).
const DEFAULT_AIPOWER_RENTAL = "0x7bD9485aE10c7d5AB63071D72cd666E02044986B";
const DEFAULT_PAYMENT_PROCESSOR = "0x535d8daf97efa4aCE5E4c4bd999891f3e7F86d5b";
const DEFAULT_OWNER = "0xdd32618fa14eeeC4731882C958Ac80b194EA5aC7";
const MIN_LIVE_BALANCE = ethers.parseEther("0.005");

function isAddressListEnv(name) {
  return (process.env[name] || "")
    .split(",")
    .map((s) => s.trim())
    .filter(Boolean);
}

function requireAddress(name, fallback) {
  const value = process.env[name] || fallback;
  if (!value || !ethers.isAddress(value)) {
    throw new Error(`${name} must be a valid address (got ${JSON.stringify(value)})`);
  }
  return ethers.getAddress(value);
}

function addressList(name) {
  return isAddressListEnv(name).map((a) => {
    if (!ethers.isAddress(a)) {
      throw new Error(`${name} entry is not a valid address: ${JSON.stringify(a)}`);
    }
    return ethers.getAddress(a);
  });
}

function uintEnv(name) {
  const raw = process.env[name];
  if (raw === undefined || raw === "") return undefined;
  if (!/^\d+$/.test(raw)) throw new Error(`${name} must be a non-negative integer`);
  return BigInt(raw);
}

/** Same record file as the suite deploy; MONEY_DEPLOY_RECORD overrides. */
function resolveRecord(contractsDir) {
  const record = process.env.MONEY_DEPLOY_RECORD;
  if (record) {
    const resolved = path.resolve(record);
    if (path.dirname(resolved) === path.resolve(contractsDir)) {
      throw new Error(`refusing a deployments record inside contracts/: ${resolved}`);
    }
    return resolved;
  }
  return `${contractsDir}/deployments-money-sepolia.json`;
}

function gitCommit() {
  if (process.env.AITBC_DEPLOY_COMMIT) return process.env.AITBC_DEPLOY_COMMIT;
  try {
    return execSync("git rev-parse --short=9 HEAD", { encoding: "utf8" }).trim();
  } catch {
    return "unknown";
  }
}

/** #3654 parity: skip authorizations already in place on resume. */
async function authorizationInPlace(call, c) {
  const arg = call.args[0];
  let getter;
  if (call.fn === "authorizeOracle") getter = () => c.authorizedOracles(arg);
  else if (call.fn === "authorizeArbiter") getter = () => c.authorizedArbiters(arg);
  else return false; // setters are idempotent — resending is harmless
  // Load-balanced public RPCs can serve pre-deploy state (empty returndata)
  // right after the deploy receipt — retry before believing "not in place".
  for (let i = 0; i < 5; i++) {
    try {
      return await getter();
    } catch (e) {
      if (i === 4) throw e;
      await new Promise((r) => setTimeout(r, 3000));
    }
  }
}

async function main() {
  const live = process.argv.includes("--live") || process.env.ESCROW_DEPLOY_LIVE === "1";
  const contractsDir = `${import.meta.dirname}/..`;

  requireChainIdForKeyFile(process.env);
  const network = await ethers.provider.getNetwork();
  const required = process.env.BRIDGE_REQUIRE_CHAIN_ID;
  if (required && network.chainId.toString() !== required) {
    throw new Error(`refusing chainId ${network.chainId} (required ${required})`);
  }
  if (live && BigInt(network.chainId) !== BigInt(SEPOLIA_CHAIN_ID)) {
    throw new Error(
      `--live is Sepolia-only: refusing chainId ${network.chainId} (required ${SEPOLIA_CHAIN_ID})`
    );
  }

  const deployFile = resolveRecord(contractsDir);

  const paymentToken = requireAddress("PAYMENT_TOKEN", DEFAULT_PAYMENT_TOKEN);
  const aiPowerRental = requireAddress("AIPOWER_RENTAL_ADDRESS", DEFAULT_AIPOWER_RENTAL);
  const paymentProcessor = requireAddress("PAYMENT_PROCESSOR_ADDRESS", DEFAULT_PAYMENT_PROCESSOR);
  const owner = requireAddress("OWNER_ADDRESS", DEFAULT_OWNER);

  const keyFile = process.env.DEPLOYER_KEY_FILE;
  let deployer = null;
  if (keyFile) {
    deployer = new ethers.Wallet(readDeployerKeyFile(keyFile), ethers.provider);
  } else {
    [deployer] = await ethers.getSigners();
  }

  const env = {
    escrowOracles: addressList("ESCROW_ORACLES"),
    escrowArbiters: addressList("ESCROW_ARBITERS"),
    escrowOracleThreshold: uintEnv("ESCROW_ORACLE_THRESHOLD"),
    escrowOracleDelay: uintEnv("ESCROW_ORACLE_DELAY"),
  };
  if (env.escrowOracleThreshold !== undefined &&
      (env.escrowOracleThreshold < 1n || env.escrowOracleThreshold > 10n)) {
    throw new Error("ESCROW_ORACLE_THRESHOLD must be between 1 and 10");
  }
  if (env.escrowOracleDelay !== undefined && env.escrowOracleDelay > 24n * 3600n) {
    throw new Error("ESCROW_ORACLE_DELAY must be <= 86400 seconds");
  }

  const step = { name: "EscrowService" };
  const calls = postDeployCalls(step, env, deployer ? deployer.address : "<deployer>");

  console.log(`\n=== AITBC EscrowService Sepolia redeploy (#3516) (${live ? "LIVE" : "DRY RUN"}) ===`);
  console.log(`Network:      ${network.name} (chainId: ${network.chainId})`);
  console.log(`Deployer:     ${deployer ? deployer.address : "(none — would use network account)"}`);
  console.log(`Owner (Safe): ${owner}`);
  console.log(`Args:         _paymentToken=${paymentToken} _aiPowerRental=${aiPowerRental} _paymentProcessor=${paymentProcessor}`);
  console.log(`Record:       ${deployFile}`);
  for (const c of calls) {
    console.log(`  post: ${c.fn}(${c.args.join(", ")})`);
  }
  console.log(`  post: transferOwnership(${owner})`);

  if (deployer) {
    try {
      const bal = await ethers.provider.getBalance(deployer.address);
      console.log(`Balance:      ${ethers.formatEther(bal)} ETH`);
      if (live && bal < MIN_LIVE_BALANCE) {
        throw new Error(`insufficient balance for EscrowService deploy (need >= ${ethers.formatEther(MIN_LIVE_BALANCE)} ETH)`);
      }
    } catch (e) {
      if (live) throw e;
      console.log(`Balance:      (unavailable offline)`);
    }
  }

  if (!live) {
    console.log("\nDRY RUN — nothing broadcast, no record written. Re-run with --live after operator GO.");
    return;
  }
  if (!deployer) throw new Error("no deployer account (set DEPLOYER_KEY_FILE or PRIVATE_KEY)");

  // --- live deploy -------------------------------------------------------
  const sendCall = async (label, to, data) => {
    let lastErr;
    for (let attempt = 0; attempt < 4; attempt++) {
      try {
        const estimate = await ethers.provider.estimateGas({ from: deployer.address, to, data });
        const gasLimit = padPostDeployGas(estimate);
        const tx = await deployer.sendTransaction({ to, data, gasLimit });
        const receipt = await tx.wait();
        if (!receipt || receipt.status !== 1) throw new Error(`${label} reverted: ${tx.hash}`);
        console.log(`${label}: ${tx.hash} gasUsed=${receipt.gasUsed}`);
        return receipt;
      } catch (e) {
        lastErr = e;
        if (attempt === 3 || !/nonce too low|replacement transaction underpriced|already known|transaction underpriced/i.test(String(e))) throw e;
        await new Promise((r) => setTimeout(r, 4000));
      }
    }
    throw lastErr;
  };

  const existing = process.env.ESCROW_SERVICE_ADDRESS;
  let address;
  let txHash = process.env.ESCROW_DEPLOY_TXHASH || null;
  let contract;
  if (existing) {
    if (!ethers.isAddress(existing)) {
      throw new Error(`ESCROW_SERVICE_ADDRESS is not a valid address: ${existing}`);
    }
    address = ethers.getAddress(existing);
    contract = await ethers.getContractAt("EscrowService", address, deployer);
    console.log(`EscrowService resume: attaching to ${address}`);
  } else {
    const Factory = await ethers.getContractFactory("EscrowService", deployer);
    const tx = await Factory.deploy(paymentToken, aiPowerRental, paymentProcessor);
    await tx.waitForDeployment();
    address = await tx.getAddress();
    txHash = tx.deploymentTransaction()?.hash || null;
    contract = await ethers.getContractAt("EscrowService", address, deployer);
    console.log(`EscrowService deployed: ${address} (${txHash})`);
  }

  // Authorisations while the deployer still owns — idempotent on resume.
  for (const call of calls) {
    if (await authorizationInPlace(call, contract)) {
      console.log(`EscrowService.${call.fn}(${call.args.join(", ")}): already in place — skipping`);
      continue;
    }
    await sendCall(
      `EscrowService.${call.fn}`,
      address,
      contract.interface.encodeFunctionData(call.fn, call.args)
    );
  }

  // Ownership handoff with read-back — a failed owner() read after retries
  // is fatal, never a silent skip (#3654 parity).
  let currentOwner;
  let ownerReadErr;
  for (let i = 0; i < 5 && currentOwner === undefined; i++) {
    try {
      currentOwner = await contract.owner();
    } catch (e) {
      ownerReadErr = e;
      await new Promise((r) => setTimeout(r, 3000));
    }
  }
  if (currentOwner === undefined) {
    throw new Error(`EscrowService: owner() read failed after retries: ${ownerReadErr}`);
  }
  if (currentOwner.toLowerCase() === deployer.address.toLowerCase()) {
    await sendCall(
      "EscrowService.transferOwnership",
      address,
      contract.interface.encodeFunctionData("transferOwnership", [owner])
    );
    let newOwner;
    for (let i = 0; i < 5 && newOwner === undefined; i++) {
      try {
        newOwner = await contract.owner();
      } catch {
        await new Promise((r) => setTimeout(r, 3000));
      }
    }
    if (!newOwner || newOwner.toLowerCase() !== owner.toLowerCase()) {
      throw new Error(`EscrowService: owner read-back is ${newOwner}, expected ${owner}`);
    }
    console.log(`EscrowService owner: ${newOwner}`);
  } else {
    console.log(`EscrowService: owner is ${currentOwner} — skipping authorisations/transferOwnership`);
  }

  const entry = {
    contract: "EscrowService",
    address,
    deployer: deployer.address,
    owner,
    network: "sepolia",
    chainId: SEPOLIA_CHAIN_ID.toString(),
    timestamp: new Date().toISOString(),
    txHash,
    gitCommit: gitCommit(),
    constructorArgs: {
      _paymentToken: paymentToken,
      _aiPowerRental: aiPowerRental,
      _paymentProcessor: paymentProcessor,
    },
    note:
      process.env.AITBC_DEPLOY_NOTE ||
      "#3516 single-contract redeploy: carries eba2a82f23 panel-size requiredVerifications fix; supersedes 0xB04b5f73c83EeF9D517B25bC8F84Ac3e43a43F73 (zero escrows, zero balance at redeploy). Roles per 1B canonical mapping.",
  };
  const arr = fs.existsSync(deployFile)
    ? JSON.parse(fs.readFileSync(deployFile, "utf8"))
    : [];
  const list = Array.isArray(arr) ? arr : [arr];
  list.push(entry);
  fs.writeFileSync(deployFile, JSON.stringify(list, null, 2) + "\n");
  console.log(`recorded -> ${deployFile}`);
  console.log("Deploy complete.");
}

main().catch((e) => {
  console.error(e);
  process.exit(1);
});
