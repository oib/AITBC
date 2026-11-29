/**
 * #3658 pin — the orphaned verify-contracts.js / verify-memory-contracts.js
 * (ghost names, deleted producers, __dirname under ESM) must stay deleted;
 * scripts/verify-deployed.js is the replacement reading real array records.
 */
import { expect } from "chai";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const contractsDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const script = (name) => path.join(contractsDir, "scripts", name);

describe("DeployGuards3658 verify script replacement", function () {
  for (const name of ["verify-contracts.js", "verify-memory-contracts.js"]) {
    it(`${name} stays deleted`, function () {
      expect(fs.existsSync(script(name)), `${name} must not exist`).to.equal(false);
    });
  }

  it("verify-deployed.js exists and reads VERIFY_RECORD array records", function () {
    const file = script("verify-deployed.js");
    expect(fs.existsSync(file)).to.equal(true);
    const src = fs.readFileSync(file, "utf8");
    expect(src).to.contain("VERIFY_RECORD");
    expect(src).to.contain("verifyContract");
  });
});
