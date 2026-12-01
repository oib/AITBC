/**
 * #3660 pin — deployments-bridge-sepolia.json must record that the old
 * bridge's "unrecoverable deployer" claim was wrong, that the key was
 * recovered, and that the contract was paused on-chain. Reverting the
 * record correction fails this suite.
 */
import { expect } from "chai";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const file = path.resolve(
  path.dirname(fileURLToPath(import.meta.url)),
  "..",
  "deployments-bridge-sepolia.json"
);
const rows = JSON.parse(fs.readFileSync(file, "utf8"));
const oldBridge = Array.isArray(rows) ? rows[0] : rows.contracts?.CrossChainBridge || rows[0];

describe("DeployGuards3660 bridge record correction", function () {
  it("old bridge entry stays deprecated with the corrected reason", function () {
    expect(oldBridge.deprecated).to.equal(true);
    expect(oldBridge.deprecated_reason).to.contain("unrecoverable");
    expect(oldBridge.deprecated_reason).to.contain("was wrong");
    expect(oldBridge.deprecated_reason).to.not.to.match(/^owner\(\) is the deployer key .* declared unrecoverable/);
  });

  it("records the on-chain pause transaction", function () {
    expect(oldBridge.paused_at).to.equal("2026-11-29");
    expect(oldBridge.pause_tx).to.match(/^0x[0-9a-f]{64}$/);
  });
});
