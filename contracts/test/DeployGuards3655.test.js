/**
 * #3655 pin — deploy-mainnet.js must keep the deploy-guards discipline:
 * chainId-1 only, required OWNER_SAFE/PAYMENT_TOKEN, ownership transfer
 * with read-back, and a guarded record path. Reverting to the old script
 * (no chain check, mock token, deployments.json clobber) fails this suite.
 */
import { expect } from "chai";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const file = path.resolve(
  path.dirname(fileURLToPath(import.meta.url)),
  "..",
  "scripts",
  "deploy-mainnet.js"
);
const src = fs.readFileSync(file, "utf8");

describe("DeployGuards3655 mainnet deploy discipline", function () {
  it("refuses any chainId other than 1", function () {
    expect(src).to.contain("chainId-1 only");
    expect(src).to.contain("BigInt(network.chainId) !== BigInt(MAINNET_CHAIN_ID)");
  });

  it("requires OWNER_SAFE and PAYMENT_TOKEN from the environment", function () {
    expect(src).to.contain('requireEnvAddress("OWNER_SAFE")');
    expect(src).to.contain('requireEnvAddress("PAYMENT_TOKEN")');
  });

  it("transfers ownership with a read-back assertion", function () {
    expect(src).to.contain("transferOwnership");
    expect(src).to.contain("nowOwner = await probe.owner()");
  });

  it("writes to a guarded MAINNET_DEPLOY_RECORD path, not deployments.json", function () {
    expect(src).to.contain("MAINNET_DEPLOY_RECORD");
    expect(src).to.not.to.contain('writeFileSync("deployments.json"');
    expect(src).to.not.to.contain("MockToken.deploy");
  });
});
