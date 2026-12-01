/**
 * Deploy the AgentDAO governance stack on Sepolia (#3586) — the fix for
 * AUDIT-CT-GOV-LIVE-AGENTDAO-CANNOT-GOVERN-1: the live Sepolia AgentDAO at
 * 0xcdbF63DbB7DAeB6A574360890f612c9123ac738C cannot govern because the
 * deployed AITBCGovernanceToken predates the IVotes surface (clock,
 * CLOCK_MODE, getVotes, getPastVotes, getPastTotalSupply) that the OZ
 * Governor stack requires. This script deploys a FRESH stack — new token
 * (with IVotes), new TimelockController, new AgentDAO — and appends the
 * entries to contracts/deployments-agentdao-sepolia.json. The old #1464
 * stack is deprecated, not upgraded (the token is not a proxy).
 *
 *   DEPLOYER_KEY_FILE=/path/to/disposable.key \
 *   BRIDGE_REQUIRE_CHAIN_ID=11155111 \
 *   ETH_RPC_URL=https://ethereum-sepolia-rpc.publicnode.com \
 *     npx hardhat run scripts/deploy-agentdao-sepolia.js --network sepolia
 *     (dry run — plan only)
 *     ... --live        (deploy + record)
 *
 * Governance contracts live in the contracts/governance Foundry subproject
 * and are NOT compiled by hardhat — this script reads the forge artifacts
 * under governance/out/ and rebuilds them first so the deployed bytecode
 * always matches the tree (a stale artifact would redeploy the non-IVotes
 * token and reproduce the bug).
 *
 * Deploy order:
 *   AITBCGovernanceToken -> TimelockController -> AgentDAO
 *
 * Post-deploy (deployer holds DEFAULT_ADMIN_ROLE until the renounces):
 *   timelock.grantRole(PROPOSER_ROLE,   agentDAO)
 *   timelock.grantRole(CANCELLER_ROLE,  agentDAO)
 *   timelock.grantRole(DEFAULT_ADMIN_ROLE, safe)   # Safe = timelock admin
 *   timelock.renounceRole(DEFAULT_ADMIN_ROLE, deployer)
 *   timelock.renounceRole(PROPOSER_ROLE,  deployer)
 *   timelock.renounceRole(CANCELLER_ROLE, deployer)
 * AgentDAO's Ownable owner is the timelock (set in its constructor), so
 * governance parameter/signer changes only happen through a passed
 * proposal; the Safe keeps DEFAULT_ADMIN_ROLE purely as the emergency
 * escape hatch (it can grant itself PROPOSER_ROLE and schedule a fix if
 * the DAO ever bricks).
 *
 * Env vars:
 *   DEPLOYER_KEY_FILE          - 0600 deployer key file (live path). When
 *                                unset the network account (PRIVATE_KEY)
 *                                is used — local rehearsal only.
 *   BRIDGE_REQUIRE_CHAIN_ID    - required with DEPLOYER_KEY_FILE; must be
 *                                11155111.
 *   TIMELOCK_MIN_DELAY         - TimelockController minDelay seconds
 *                                (default 86400 = 1 day, matches #1464).
 *   SAFE_ADDRESS / OWNER_ADDRESS - post-deploy timelock admin target;
 *                                default the 2-of-3 Safe
 *                                0xdd32618fa14eeeC4731882C958Ac80b194EA5aC7.
 *   AGENTDAO_DEPLOY_RECORD     - override record path (default
 *                                contracts/deployments-agentdao-sepolia.json).
 *   AGENTDAO_DEPLOY_LIVE=1     - env equivalent of --live (hardhat run task
 *                                rejects unknown flags on some versions).
 *   AITBC_DEPLOY_COMMIT        - gitCommit stamped on entries (default
 *                                `git rev-parse --short=9 HEAD`).
 *   AITBC_DEPLOY_NOTE          - note stamped on entries.
 *   AGENTDAO_SKIP_FORGE_BUILD  - "1" to skip the forge build step (only for
 *                                offline rehearsal against prebuilt out/).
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

const connection = await hardhatNetwork.getOrCreate();
const { ethers } = connection;

const SEPOLIA_CHAIN_ID = 11155111;
// Ruling comment 29652 item 8 — the 2-of-3 Safe that owns the money/bridge
// Sepolia deployments; becomes this stack's timelock admin.
const DEFAULT_SAFE = "0xdd32618fa14eeeC4731882C958Ac80b194EA5aC7";
const DEFAULT_TIMELOCK_MIN_DELAY = 86400n; // 1 day, matches the #1464 stack
const ISSUE_TAG = "#3586";
const MIN_LIVE_BALANCE = ethers.parseEther("0.02");

function requireAddress(name, fallback) {
  const value = process.env[name] || fallback;
  if (!value || !ethers.isAddress(value)) {
    throw new Error(`${name} must be a valid address (got ${JSON.stringify(value)})`);
  }
  return ethers.getAddress(value);
}

/**
 * Record path: default contracts/deployments-agentdao-sepolia.json — the
 * SAME file the #1464 stack was recorded into, so the redeploy history
 * stays in one place. AGENTDAO_DEPLOY_RECORD overrides for rehearsal.
 */
function resolveAgentDaoRecord(env, contractsDir) {
  const record = env.AGENTDAO_DEPLOY_RECORD;
  if (!record) return `${contractsDir}/deployments-agentdao-sepolia.json`;
  const resolved = path.resolve(record);
  if (path.dirname(resolved) === path.resolve(contractsDir)) {
    throw new Error(`refusing a record path inside contracts/ next to the real records: ${resolved}`);
  }
  return resolved;
}

function gitCommit(contractsDir) {
  if (process.env.AITBC_DEPLOY_COMMIT) return process.env.AITBC_DEPLOY_COMMIT;
  try {
    return execSync("git rev-parse --short=9 HEAD", { cwd: contractsDir, encoding: "utf8" }).trim();
  } catch {
    return "unknown";
  }
}

/**
 * Rebuild the governance Foundry subproject so governance/out/ matches the
 * tree. A stale artifact would deploy the pre-IVotes token and silently
 * reproduce AUDIT-CT-GOV-LIVE-AGENTDAO-CANNOT-GOVERN-1, so this is not
 * optional for a live run.
 */
function forgeBuild(governanceDir) {
  if (process.env.AGENTDAO_SKIP_FORGE_BUILD === "1") {
    console.log("AGENTDAO_SKIP_FORGE_BUILD=1 — using existing governance/out artifacts");
    return;
  }
  const forge = process.env.FORGE_BIN || "forge";
  try {
    execSync(`${forge} build`, { cwd: governanceDir, stdio: "inherit" });
  } catch (e) {
    throw new Error(
      `forge build failed in ${governanceDir} — refusing to deploy possibly-stale artifacts: ${e.message}`
    );
  }
}

// EIP-170: max runtime (deployed) code size. AgentDAO is a monolith that
// has grown across the 35xx audit fixes — as of #3586 its runtime is
// ~25.4KB at the committed via_ir/200-runs build, ALREADY over this limit
// (a pre-existing condition, not introduced by #3586). A live run must
// refuse before broadcasting rather than deploy token+timelock and then
// revert on AgentDAO.
const EIP170_MAX_RUNTIME = 24576;

/** Load a forge artifact (abi + creation bytecode + runtime size) for a governance contract. */
function loadForgeArtifact(governanceDir, contractName) {
  // Forge writes out/<SourceFile>.sol/<Contract>.json; the contract name and
  // the file basename match for all three contracts we deploy.
  const file = path.join(governanceDir, "out", `${contractName}.sol`, `${contractName}.json`);
  if (!fs.existsSync(file)) {
    throw new Error(`forge artifact missing: ${file} — run \`forge build\` in contracts/governance`);
  }
  const artifact = JSON.parse(fs.readFileSync(file, "utf8"));
  const bytecode = artifact.bytecode && artifact.bytecode.object;
  const deployedBytecode = artifact.deployedBytecode && artifact.deployedBytecode.object;
  if (!Array.isArray(artifact.abi) || !bytecode || !bytecode.startsWith("0x")) {
    throw new Error(`forge artifact ${file} has no usable abi/bytecode`);
  }
  const runtimeBytes = deployedBytecode && deployedBytecode.startsWith("0x")
    ? (deployedBytecode.length - 2) / 2
    : null;
  return { abi: artifact.abi, bytecode, runtimeBytes };
}

function buildPlan() {
  // args use "@name" placeholders resolved against already-deployed contracts.
  return [
    {
      name: "AITBCGovernanceToken",
      args: [],
      argNames: [],
      recordFields: {},
    },
    {
      name: "TimelockController",
      // minDelay, proposers, executors, admin — resolved at run time.
      args: ["@minDelay", "@proposers", "@executors", "@admin"],
      argNames: ["minDelay", "proposers", "executors", "admin"],
      recordFields: {},
    },
    {
      name: "AgentDAO",
      args: ["@AITBCGovernanceToken", "@TimelockController"],
      argNames: ["governanceToken", "timelock"],
      recordFields: {},
    },
  ];
}

async function main() {
  const live = process.argv.includes("--live") || process.env.AGENTDAO_DEPLOY_LIVE === "1";
  const contractsDir = `${import.meta.dirname}/..`;
  const governanceDir = path.join(contractsDir, "governance");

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

  const deployFile = resolveAgentDaoRecord(process.env, contractsDir);
  const safe = requireAddress("SAFE_ADDRESS", process.env.OWNER_ADDRESS || DEFAULT_SAFE);
  const minDelayRaw = process.env.TIMELOCK_MIN_DELAY;
  if (minDelayRaw !== undefined && minDelayRaw !== "" && !/^\d+$/.test(minDelayRaw)) {
    throw new Error(`TIMELOCK_MIN_DELAY must be a non-negative integer — got ${JSON.stringify(minDelayRaw)}`);
  }
  const minDelay = BigInt(minDelayRaw || DEFAULT_TIMELOCK_MIN_DELAY.toString());
  if (minDelay <= 0n) throw new Error("TIMELOCK_MIN_DELAY must be > 0");

  // Resolve deployer (never printed secrets; address only).
  const keyFile = process.env.DEPLOYER_KEY_FILE;
  let deployer = null;
  if (keyFile) {
    deployer = new ethers.Wallet(readDeployerKeyFile(keyFile), ethers.provider);
  } else {
    [deployer] = await ethers.getSigners();
  }

  const plan = buildPlan();

  // Load any existing record. RESUME ONLY COUNTS #3586 ENTRIES: the file
  // already holds the deprecated #1464 stack under the same contract names,
  // and treating those as "already deployed" would redeploy nothing and
  // leave the broken stack in place.
  const deployed = {};
  if (fs.existsSync(deployFile)) {
    const prior = JSON.parse(fs.readFileSync(deployFile, "utf8"));
    const arr = Array.isArray(prior) ? prior : [prior];
    for (const e of arr) {
      if (e && e.contract && e.address && e.issue === ISSUE_TAG) {
        deployed[e.contract] = e.address; // last #3586 entry wins
      }
    }
  }

  // Special constructor args that are not contract addresses.
  const specialArgs = {
    "@minDelay": minDelay,
    "@proposers": deployer ? [deployer.address] : [],
    "@executors": [ethers.ZeroAddress], // open executor — anyone may execute
    "@admin": deployer ? deployer.address : ethers.ZeroAddress,
  };

  function resolveArgs(step) {
    return step.args.map((a) => {
      if (typeof a === "string" && a.startsWith("@")) {
        if (specialArgs[a] !== undefined) return specialArgs[a];
        const dep = deployed[a.slice(1)];
        if (!dep) throw new Error(`${step.name}: dependency ${a} not deployed yet`);
        return dep;
      }
      return a;
    });
  }

  const displayArgs = (s) =>
    s.args.map((a) => {
      if (typeof a === "string" && a.startsWith("@")) {
        if (specialArgs[a] !== undefined) {
          const v = specialArgs[a];
          return Array.isArray(v) ? `[${v.join(", ")}]` : v.toString();
        }
        return deployed[a.slice(1)] || `<${a.slice(1)}>`;
      }
      return a;
    });

  console.log(`\n=== AITBC AgentDAO governance-stack deploy (#3586) (${live ? "LIVE" : "DRY RUN"}) ===`);
  console.log(`Network:      ${network.name} (chainId: ${network.chainId})`);
  console.log(`Deployer:     ${deployer ? deployer.address : "(none — would use network account)"}`);
  console.log(`Timelock admin (Safe): ${safe}`);
  console.log(`Timelock minDelay:    ${minDelay}s`);
  console.log(`Record:       ${deployFile}`);
  if (deployer) {
    try {
      const bal = await ethers.provider.getBalance(deployer.address);
      console.log(`Balance:      ${ethers.formatEther(bal)} ETH`);
      if (live && bal < MIN_LIVE_BALANCE) {
        throw new Error(`insufficient balance for 3-contract deploy (need >= ${ethers.formatEther(MIN_LIVE_BALANCE)} ETH)`);
      }
    } catch (e) {
      if (live) throw e;
      console.log(`Balance:      (unavailable offline)`);
    }
  }

  console.log("\nDeploy order:");
  for (const s of plan) {
    const done = deployed[s.name] ? ` [resumed: ${deployed[s.name]}]` : "";
    console.log(`  ${s.name}${done}`);
    const dArgs = displayArgs(s);
    if (dArgs.length) {
      console.log(`    args: ${s.argNames.map((n, i) => `${n}=${dArgs[i]}`).join(", ")}`);
    }
  }
  console.log("\nPost-deploy (deployer is timelock DEFAULT_ADMIN until renounces):");
  console.log(`  timelock.grantRole(PROPOSER_ROLE,        ${"<AgentDAO>"})`);
  console.log(`  timelock.grantRole(CANCELLER_ROLE,       ${"<AgentDAO>"})`);
  console.log(`  timelock.grantRole(DEFAULT_ADMIN_ROLE,   ${safe})`);
  console.log(`  timelock.renounceRole(DEFAULT_ADMIN_ROLE, deployer)`);
  console.log(`  timelock.renounceRole(PROPOSER_ROLE,      deployer)`);
  console.log(`  timelock.renounceRole(CANCELLER_ROLE,     deployer)`);
  console.log("  (AgentDAO Ownable owner = timelock, set in its constructor)");

  if (!live) {
    console.log("\nDRY RUN — nothing broadcast, no record written. Re-run with --live after operator GO.");
    return;
  }
  if (!deployer) throw new Error("no deployer account (set DEPLOYER_KEY_FILE or PRIVATE_KEY)");

  // --- live: rebuild artifacts so bytecode == tree ------------------------
  forgeBuild(governanceDir);
  const artifacts = {};
  for (const s of plan) artifacts[s.name] = loadForgeArtifact(governanceDir, s.name);

  // EIP-170 fail-fast: refuse before any broadcast if a runtime is over the
  // limit — a partial deploy (token+timelock live, AgentDAO reverted) is
  // worse than no deploy.
  for (const s of plan) {
    const rb = artifacts[s.name].runtimeBytes;
    if (rb !== null && rb > EIP170_MAX_RUNTIME) {
      throw new Error(
        `${s.name} runtime is ${rb} bytes > EIP-170 limit ${EIP170_MAX_RUNTIME} — ` +
          `it cannot deploy to Sepolia. AgentDAO's size is a pre-existing ` +
          `condition from the 35xx audit fixes; resolve it (contract split / ` +
          `size diet / size-optimized build under the limit) before --live.`
      );
    }
    console.log(`${s.name}: runtime ${rb ?? "?"} bytes (limit ${EIP170_MAX_RUNTIME})`);
  }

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

  const appendRecord = (entry) => {
    const arr = fs.existsSync(deployFile)
      ? JSON.parse(fs.readFileSync(deployFile, "utf8"))
      : [];
    const list = Array.isArray(arr) ? arr : [arr];
    list.push(entry);
    fs.writeFileSync(deployFile, JSON.stringify(list, null, 2) + "\n");
  };

  const contracts = {};
  for (const step of plan) {
    if (deployed[step.name]) {
      console.log(`${step.name}: already recorded at ${deployed[step.name]} — skipping deploy`);
      continue;
    }
    const args = resolveArgs(step);
    const { abi, bytecode } = artifacts[step.name];
    const factory = new ethers.ContractFactory(abi, bytecode, deployer);
    const tx = await factory.deploy(...args);
    await tx.waitForDeployment();
    const address = await tx.getAddress();
    const txHash = tx.deploymentTransaction()?.hash || null;
    deployed[step.name] = address;
    contracts[step.name] = new ethers.Contract(address, abi, deployer);

    const entry = {
      contract: step.name,
      address,
      deployer: deployer.address,
      network: network.name,
      chainId: network.chainId.toString(),
      timestamp: new Date().toISOString(),
      transactionHash: txHash,
      gitCommit: gitCommit(contractsDir),
      issue: ISSUE_TAG,
      ...(step.name === "TimelockController"
        ? {
            minDelaySeconds: minDelay.toString(),
            proposers: [deployer.address],
            executors: [ethers.ZeroAddress],
            admin: deployer.address,
          }
        : {}),
      ...(step.name === "AgentDAO"
        ? {
            governanceToken: deployed.AITBCGovernanceToken,
            timelock: deployed.TimelockController,
          }
        : {}),
      note:
        process.env.AITBC_DEPLOY_NOTE ||
        "#3586 AgentDAO cannot-govern fix: fresh stack with IVotes token (timestamp clock). Supersedes the #1464 stack.",
    };
    appendRecord(entry);
    console.log(`${step.name} deployed: ${address} (${txHash}) — recorded`);
  }

  // --- post-deploy: timelock role grants then deployer renounces ---------
  const timelockAddr = deployed.TimelockController;
  const daoAddr = deployed.AgentDAO;
  const tokenAddr = deployed.AITBCGovernanceToken;
  if (!timelockAddr || !daoAddr || !tokenAddr) {
    throw new Error("internal: not all three contracts have addresses");
  }
  const timelock = contracts.TimelockController ||
    new ethers.Contract(timelockAddr, artifacts.TimelockController.abi, deployer);

  // Role hashes are constants on the contract; read them once.
  const PROPOSER_ROLE = await timelock.PROPOSER_ROLE();
  const CANCELLER_ROLE = await timelock.CANCELLER_ROLE();
  const EXECUTOR_ROLE = await timelock.EXECUTOR_ROLE();
  const ADMIN_ROLE = await timelock.DEFAULT_ADMIN_ROLE();

  const grantOnce = async (label, roleHash, account) => {
    const has = await timelock.hasRole(roleHash, account);
    if (has) {
      console.log(`${label}: already held by ${account} — skipping`);
      return;
    }
    await sendCall(
      label,
      timelockAddr,
      timelock.interface.encodeFunctionData("grantRole", [roleHash, account])
    );
  };
  const renounceOnce = async (label, roleHash, account) => {
    const has = await timelock.hasRole(roleHash, account);
    if (!has) {
      console.log(`${label}: not held by ${account} — skipping`);
      return;
    }
    await sendCall(
      label,
      timelockAddr,
      timelock.interface.encodeFunctionData("renounceRole", [roleHash, account])
    );
  };

  // Executor stays open (address(0) granted in the constructor); verify it.
  const executorOpen = await timelock.hasRole(EXECUTOR_ROLE, ethers.ZeroAddress);
  if (!executorOpen) {
    throw new Error("TimelockController EXECUTOR_ROLE is not open to address(0) — deploy is misconfigured");
  }

  // Grants while deployer still holds DEFAULT_ADMIN_ROLE.
  await grantOnce("grantRole(PROPOSER_ROLE -> AgentDAO)", PROPOSER_ROLE, daoAddr);
  await grantOnce("grantRole(CANCELLER_ROLE -> AgentDAO)", CANCELLER_ROLE, daoAddr);
  await grantOnce("grantRole(DEFAULT_ADMIN_ROLE -> Safe)", ADMIN_ROLE, safe);

  // Renounce every deployer-held role — leaves DAO (propose/cancel) +
  // Safe (admin escape hatch) + open executor. Deployer ends with none.
  await renounceOnce("renounceRole(DEFAULT_ADMIN_ROLE, deployer)", ADMIN_ROLE, deployer.address);
  await renounceOnce("renounceRole(PROPOSER_ROLE, deployer)", PROPOSER_ROLE, deployer.address);
  await renounceOnce("renounceRole(CANCELLER_ROLE, deployer)", CANCELLER_ROLE, deployer.address);

  // Read-back verification (public RPCs can serve stale state — retry).
  const checkRole = async (label, roleHash, account, expectHeld) => {
    let held;
    for (let i = 0; i < 5; i++) {
      held = await timelock.hasRole(roleHash, account);
      if (held === expectHeld) break;
      await new Promise((r) => setTimeout(r, 3000));
    }
    if (held !== expectHeld) {
      throw new Error(`${label}: hasRole=${held}, expected ${expectHeld}`);
    }
    console.log(`${label}: verified hasRole=${held}`);
  };
  await checkRole("AgentDAO PROPOSER_ROLE", PROPOSER_ROLE, daoAddr, true);
  await checkRole("AgentDAO CANCELLER_ROLE", CANCELLER_ROLE, daoAddr, true);
  await checkRole("Safe DEFAULT_ADMIN_ROLE", ADMIN_ROLE, safe, true);
  await checkRole("deployer DEFAULT_ADMIN_ROLE", ADMIN_ROLE, deployer.address, false);
  await checkRole("deployer PROPOSER_ROLE", PROPOSER_ROLE, deployer.address, false);
  await checkRole("deployer CANCELLER_ROLE", CANCELLER_ROLE, deployer.address, false);

  // Sanity: the deployed token advertises the timestamp clock the Governor
  // needs — the whole point of #3586.
  const token = new ethers.Contract(tokenAddr, artifacts.AITBCGovernanceToken.abi, deployer);
  const clockMode = await token.CLOCK_MODE();
  if (!String(clockMode).includes("mode=timestamp")) {
    throw new Error(`deployed token CLOCK_MODE is ${clockMode}, expected timestamp — wrong artifact?`);
  }
  console.log(`Token CLOCK_MODE: ${clockMode} — IVotes surface present`);

  console.log(`\n=== Deploy complete — record: ${deployFile} ===`);
  console.log(
    "Next (operator): commit deployments-agentdao-sepolia.json, distribute AITBCGovernanceToken " +
      "supply from the deployer, point off-chain services at the NEW AgentDAO " +
      `(${daoAddr}), and deprecate the #1464 stack (${"0xcdbF63DbB7DAeB6A574360890f612c9123ac738C"}).`
  );
}

main()
  .then(() => process.exit(0))
  .catch((err) => {
    console.error(err);
    process.exit(1);
  });
