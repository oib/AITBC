/**
 * #3654 pin — deploy-money-sepolia.js must (a) treat an owner() read
 * failure as fatal after retries instead of "not the deployer", and
 * (b) skip already-in-place authorizations on resume instead of sending
 * non-idempotent addOracle/addSupportedAgent calls that revert.
 * Reverting the fix removes these markers and fails the suite.
 */
import { expect } from "chai";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const file = path.resolve(
  path.dirname(fileURLToPath(import.meta.url)),
  "..",
  "scripts",
  "deploy-money-sepolia.js"
);
const src = fs.readFileSync(file, "utf8");

describe("DeployGuards3654 money deploy resume guards", function () {
  it("owner() read failure is fatal after retries, not 'not the deployer'", function () {
    expect(src).to.contain("owner() read failed after retries");
    // The old catch-and-null path must be gone.
    expect(src).to.not.contain("currentOwner = null");
  });

  it("post-deploy authorizations check on-chain state before sending", function () {
    expect(src).to.contain("authorizationInPlace");
    expect(src).to.contain("runPostDeployCalls");
    expect(src).to.contain("already in place");
    // Per-call state reads for the non-idempotent authorizations.
    for (const marker of [
      "authorizedOracles(arg)",
      "authorizedArbiters(arg)",
      "agentMetrics(arg)",
      "authorizedVerifiers(arg)",
      "authorizedPayees(arg)",
      "authorizedPayers(arg)",
      "releaseVerifiers(arg)",
    ]) {
      expect(src, `missing state read ${marker}`).to.contain(marker);
    }
  });
});
