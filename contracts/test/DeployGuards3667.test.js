/**
 * #3667 pin — scripts/compile_contracts.sh used a nonexistent OpenZeppelin
 * include path, skipped via-ir/paris, and must stay deleted. The supported
 * build entry points remain hardhat compile and forge build.
 */
import { expect } from "chai";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const contractsDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");

describe("DeployGuards3667 compile script removal", function () {
  it("compile_contracts.sh stays deleted", function () {
    expect(
      fs.existsSync(path.join(contractsDir, "scripts", "compile_contracts.sh")),
      "compile_contracts.sh must not exist"
    ).to.equal(false);
  });

  it("hardhat compile remains the supported build entry point", function () {
    expect(fs.existsSync(path.join(contractsDir, "hardhat.config.js"))).to.equal(true);
    expect(fs.existsSync(path.join(contractsDir, "foundry.toml"))).to.equal(true);
  });
});
