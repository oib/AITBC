/**
 * #3668 pin — hardhat.config.js must wire the verify plugin, a mainnet
 * network that takes accounts only from DEPLOYER_KEY_FILE (never
 * PRIVATE_KEY), and .env.example must list only variables the code
 * actually reads. Reverting the drift fixes fails this suite.
 */
import { expect } from "chai";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const contractsDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const read = (p) => fs.readFileSync(path.join(contractsDir, p), "utf8");

const config = read("hardhat.config.js");
const envExample = read(".env.example");

describe("DeployGuards3668 config/env drift", function () {
  it("hardhat.config.js wires hardhat-verify and a key-file-only mainnet network", function () {
    expect(config).to.contain("hardhat-verify");
    expect(config).to.contain("verify:");
    expect(config).to.contain("etherscan");
    expect(config).to.contain("mainnet:");
    expect(config).to.contain("chainId: 1");
    expect(config).to.contain("DEPLOYER_KEY_FILE");
    expect(config).to.contain("readDeployerKeyFile");
    // Mainnet must never source accounts from PRIVATE_KEY (comments may
    // mention it; the accounts expression must not use it).
    const mainnetBlock = config.slice(config.indexOf("mainnet:"));
    expect(mainnetBlock).to.contain("accounts: process.env.DEPLOYER_KEY_FILE");
    expect(mainnetBlock).to.not.to.contain("[PRIVATE_KEY]");
    expect(mainnetBlock).to.not.to.contain("PRIVATE_KEY !==");
  });

  it("deployer-key-file.js exists with the mode/format guards", function () {
    const mod = path.join(contractsDir, "scripts", "deployer-key-file.js");
    expect(fs.existsSync(mod)).to.equal(true);
    const src = fs.readFileSync(mod, "utf8");
    expect(src).to.contain("assertKeyFileMode");
    expect(src).to.contain("0o077");
  });

  it(".env.example lists DEPLOYER_KEY_FILE and drops dead URL vars", function () {
    expect(envExample).to.contain("DEPLOYER_KEY_FILE");
    for (const dead of ["SEPOLIA_URL=", "GOERLI_URL=", "MAINNET_URL="]) {
      expect(envExample, `dead var ${dead}`).to.not.to.contain(dead);
    }
  });
});
