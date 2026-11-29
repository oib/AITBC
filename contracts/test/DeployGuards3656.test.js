/**
 * #3656 pin — the dead phase4 deploy/verify scripts must stay deleted.
 * They referenced nonexistent functions and printed fake PASS output;
 * restoring either file fails this suite.
 */
import { expect } from "chai";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const contractsDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const script = (name) => path.join(contractsDir, "scripts", name);

describe("DeployGuards3656 phase4 dead scripts", function () {
  for (const name of ["deploy-phase4-modular-contracts.js", "verify-phase4-modular-contracts.js"]) {
    it(`${name} stays deleted`, function () {
      expect(fs.existsSync(script(name)), `${name} must not exist`).to.equal(false);
    });
  }

  it("the supported deploy path remains deploy-money-sepolia.js", function () {
    expect(fs.existsSync(script("deploy-money-sepolia.js"))).to.equal(true);
  });
});
