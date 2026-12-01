/**
 * #3659 pin — deploy.js must use the ethers v6 / Hardhat 3 APIs
 * (getAddress, deploymentTransaction().wait, hardhat-verify's
 * verifyContract) and deploy-testnet.sh must honour HARDHAT_NETWORK,
 * use npm (not the dead pnpm path), and check real paths. Reverting
 * either file fails this suite.
 */
import { expect } from "chai";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const contractsDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const deployJsRaw = fs.readFileSync(path.join(contractsDir, "scripts", "deploy.js"), "utf8");
const deploySh = fs.readFileSync(path.join(contractsDir, "scripts", "deploy-testnet.sh"), "utf8");

// Negative substring checks run against comment-stripped source: deploy.js
// legitimately *mentions* the dead HH2 task name in an explanatory comment,
// so a raw `verify:verify` ban false-positives on the fix itself.
const deployJs = deployJsRaw
  .replace(/\/\*[\s\S]*?\*\//g, "")
  .replace(/(^|[^:"'`])\/\/[^\n]*/g, "$1");

describe("DeployGuards3659 deploy.js + deploy-testnet.sh", function () {
  it("deploy.js uses HH3 verify API and ethers v6 receipt shape", function () {
    expect(deployJs).to.contain("verifyContract({ address, constructorArgs: [] }, hre)");
    expect(deployJs).to.contain("getAddress()");
    expect(deployJs).to.contain("deploymentTransaction()");
    // Dead HH2 surfaces must be gone (comments stripped — see above).
    expect(deployJs).to.not.contain("verify:verify");
    expect(deployJs).to.not.to.contain(".wait(5)");
  });

  it("deploy-testnet.sh honours HARDHAT_NETWORK and the npm toolchain", function () {
    expect(deploySh).to.contain("HARDHAT_NETWORK");
    expect(deploySh).to.contain("npx hardhat compile");
    expect(deploySh).to.contain("contracts/Groth16Verifier.sol");
    expect(deploySh).to.contain("npm install");
    expect(deploySh).to.not.to.contain("pnpm");
  });
});
