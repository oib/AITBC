/**
 * #3584 pin — MockVerifier (an always-true verifyPerformance stub) must not
 * live in the production source tree. It moved to contracts/test/mocks/ so
 * forge's src ("contracts") and the deploy artifact set exclude it; hardhat
 * still compiles it via the extra `sources` entry so mocha tests can deploy
 * it by name. Re-adding a Mock*.sol directly under contracts/contracts/
 * fails the directory scan.
 */
import { expect } from "chai";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const contractsDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const prodDir = path.join(contractsDir, "contracts");
const mockPath = path.join(contractsDir, "test", "mocks", "MockVerifier.sol");

function* walk(dir) {
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) yield* walk(full);
    else if (entry.name.endsWith(".sol")) yield full;
  }
}

describe("DeployGuards3584 MockVerifier placement", function () {
  it("no Mock*-named contract lives in the production source tree", function () {
    const offenders = [...walk(prodDir)]
      .filter((f) => /Mock.*\.sol$/.test(path.basename(f)))
      .map((f) => path.relative(contractsDir, f));
    expect(offenders, `mock contracts in production tree: ${offenders.join(", ")}`).to.deep.equal([]);
  });

  it("MockVerifier.sol lives under test/mocks and still declares the stub", function () {
    expect(fs.existsSync(path.join(prodDir, "MockVerifier.sol")), "old prod-tree path must be gone").to.equal(false);
    const src = fs.readFileSync(mockPath, "utf8");
    expect(src).to.contain("contract MockVerifier");
    expect(src).to.contain("return true");
  });

  it("hardhat sources still compile test/mocks for the mocha suite", function () {
    const configSrc = fs.readFileSync(path.join(contractsDir, "hardhat.config.js"), "utf8");
    expect(configSrc).to.contain('"./test/mocks"');
  });
});
