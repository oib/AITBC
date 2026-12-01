/**
 * #3586 pin — deploy-agentdao-sepolia.js must deploy the FRESH governance
 * stack (new IVotes token + timelock + AgentDAO), not the broken #1464
 * one. Pins the safety markers: forge-artifact loading + rebuild (a stale
 * artifact would redeploy the non-IVotes token and reproduce the bug),
 * the --live Sepolia gate, DEPLOYER_KEY_FILE chain pinning, resume that
 * ignores the deprecated #1464 record entries, the timelock role grants
 * to the DAO, the Safe admin grant, the deployer renounces, and the
 * post-deploy CLOCK_MODE verification. Reverting any of these fails here.
 */
import { expect } from "chai";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const file = path.resolve(
  path.dirname(fileURLToPath(import.meta.url)),
  "..",
  "scripts",
  "deploy-agentdao-sepolia.js"
);
const src = fs.readFileSync(file, "utf8");

describe("DeployGuards3586 agentdao sepolia deploy", function () {
  it("loads forge artifacts and rebuilds before deploying", function () {
    expect(src).to.contain("loadForgeArtifact");
    expect(src).to.contain("forgeBuild");
    expect(src).to.contain("governance/out");
    expect(src).to.contain("forge build");
    // Stale-artifact refusal must stay.
    expect(src).to.contain("refusing to deploy possibly-stale artifacts");
  });

  it("gates live deploys to Sepolia and pins the deployer key chain", function () {
    expect(src).to.contain("--live");
    expect(src).to.contain("AGENTDAO_DEPLOY_LIVE");
    expect(src).to.contain("--live is Sepolia-only");
    expect(src).to.contain("requireChainIdForKeyFile(process.env)");
    expect(src).to.contain("readDeployerKeyFile(keyFile)");
    expect(src).to.contain("BRIDGE_REQUIRE_CHAIN_ID");
  });

  it("resumes only from #3586 entries, never the deprecated #1464 stack", function () {
    expect(src).to.contain('ISSUE_TAG = "#3586"');
    expect(src).to.contain("e.issue === ISSUE_TAG");
    // The deprecated AgentDAO address must be named in the operator note.
    expect(src).to.contain("0xcdbF63DbB7DAeB6A574360890f612c9123ac738C");
  });

  it("grants DAO propose/cancel, Safe admin, then renounces the deployer", function () {
    expect(src).to.contain("grantRole(PROPOSER_ROLE -> AgentDAO)");
    expect(src).to.contain("grantRole(CANCELLER_ROLE -> AgentDAO)");
    expect(src).to.contain("grantRole(DEFAULT_ADMIN_ROLE -> Safe)");
    for (const role of ["DEFAULT_ADMIN_ROLE", "PROPOSER_ROLE", "CANCELLER_ROLE"]) {
      expect(src).to.contain(`renounceRole(${role}, deployer)`);
    }
    // Executor must stay open so queued ops can execute permissionlessly.
    expect(src).to.contain("EXECUTOR_ROLE is not open to address(0)");
  });

  it("fails fast on EIP-170 oversize before broadcasting", function () {
    expect(src).to.contain("EIP170_MAX_RUNTIME = 24576");
    expect(src).to.contain("runtimeBytes");
    expect(src).to.contain("cannot deploy to Sepolia");
    // The oversize refusal must run before the deploy loop, not after.
    expect(src.indexOf("cannot deploy to Sepolia")).to.be.below(
      src.indexOf("for (const step of plan)")
    );
  });

  it("verifies the deployed token advertises the timestamp clock", function () {
    expect(src).to.contain("CLOCK_MODE()");
    expect(src).to.contain("mode=timestamp");
    expect(src).to.contain("wrong artifact");
  });

  it("defaults the record to deployments-agentdao-sepolia.json", function () {
    expect(src).to.contain("deployments-agentdao-sepolia.json");
    expect(src).to.contain("AGENTDAO_DEPLOY_RECORD");
  });
});
