/**
 * #3661 pin — deploy-agent-wallet-sepolia.js must record the live chain
 * values (network.name, real chainId, git rev-parse) instead of hardcoded
 * sepolia/11155111/1ff11a641, and must refuse to append to the live
 * Sepolia record from any other chain. Reverting fails this suite.
 */
import { expect } from "chai";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const file = path.resolve(
  path.dirname(fileURLToPath(import.meta.url)),
  "..",
  "scripts",
  "deploy-agent-wallet-sepolia.js"
);
const src = fs.readFileSync(file, "utf8");

describe("DeployGuards3661 agent-wallet record honesty", function () {
  it("guards the live Sepolia record to chainId 11155111", function () {
    expect(src).to.contain("isLiveRecord");
    expect(src).to.contain('chainId !== "11155111"');
    expect(src).to.contain("refusing to append to the live Sepolia AgentWallet record");
  });

  it("records live network/chainId/git values, not hardcoded ones", function () {
    expect(src).to.contain("git rev-parse");
    expect(src).to.contain("network: network.name");
    expect(src).to.contain("chainId,");
    // The hardcoded record values must be gone.
    expect(src).to.not.to.contain('network: "sepolia"');
    expect(src).to.not.to.contain('chainId: "11155111"');
    expect(src).to.not.to.contain('|| "1ff11a641"');
  });
});
