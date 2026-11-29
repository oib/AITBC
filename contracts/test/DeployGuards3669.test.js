/**
 * #3669 pin — the stale hardhat-network records (deployments.json,
 * deployments-aitbc-cascade.json) must stay deleted, and the live Sepolia
 * DynamicPricing deployment must be recorded with its real address,
 * deployer/owner, and chainId. Reverting fails this suite.
 */
import { expect } from "chai";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const contractsDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");

describe("DeployGuards3669 deployment records", function () {
  for (const name of ["deployments.json", "deployments-aitbc-cascade.json"]) {
    it(`${name} stays deleted (stale hardhat-network record)`, function () {
      expect(fs.existsSync(path.join(contractsDir, name)), `${name} must not exist`).to.equal(false);
    });
  }

  it("deployments-energy-pricing-sepolia.json records the live contract", function () {
    const file = path.join(contractsDir, "deployments-energy-pricing-sepolia.json");
    expect(fs.existsSync(file)).to.equal(true);
    const rows = JSON.parse(fs.readFileSync(file, "utf8"));
    const entry = Array.isArray(rows) ? rows.find((r) => r.contract === "DynamicPricing") : rows;
    expect(entry).to.exist;
    expect(entry.address).to.equal("0xCC80D7A81dA5231d09292708fA28AB97Dbe9AcEa");
    expect(entry.deployer).to.equal("0x09362894C18f7CbCdb85b124ef4c8F63DEC09B32");
    expect(entry.chainId).to.equal("11155111");
    expect(entry.network).to.equal("sepolia");
  });
});
