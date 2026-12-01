/**
 * #3657 pin — scripts/deploy_contracts.js called functions that do not
 * exist and must stay deleted; deploy-money-sepolia.js covers the set.
 */
import { expect } from "chai";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const contractsDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const script = (name) => path.join(contractsDir, "scripts", name);

describe("DeployGuards3657 deploy_contracts.js removal", function () {
  it("deploy_contracts.js stays deleted", function () {
    expect(fs.existsSync(script("deploy_contracts.js")), "deploy_contracts.js must not exist").to.equal(false);
  });

  it("deploy-money-sepolia.js remains the supported deploy path", function () {
    expect(fs.existsSync(script("deploy-money-sepolia.js"))).to.equal(true);
  });
});
