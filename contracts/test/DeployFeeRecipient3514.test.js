/**
 * #3514 pins — deploy-money-sepolia.js left AIPowerRental.feeRecipient at
 * the constructor default (the disposable deployer EOA) while ownership
 * went to the Safe, so every platform fee paid the discarded key. The
 * script now takes FEE_RECIPIENT (default OWNER_ADDRESS), refuses a
 * deployer match, calls setFeeRecipient while the deployer still owns the
 * contract, and reads feeRecipient() back after the handoff.
 */
import { expect } from "chai";
import { network } from "hardhat";
import fs from "node:fs";

const { ethers } = await network.getOrCreate();

import {
  assertFeeRecipientAllowed,
  postDeployCalls,
  verifyFeeRecipientReadBack,
} from "../scripts/deploy-money-sepolia-lib.js";

const deployScriptSrc = fs.readFileSync(
  new URL("../scripts/deploy-money-sepolia.js", import.meta.url),
  "utf8"
);

const SAFE = "0xdd32618fa14eeeC4731882C958Ac80b194EA5aC7";
const DEPLOYER = "0x1111111111111111111111111111111111111111";

function env(overrides = {}) {
  return {
    owner: SAFE,
    feeRecipient: SAFE,
    paymentPayees: [],
    paymentPayers: [],
    paymentReleaseVerifiers: [],
    escrowOracles: [],
    escrowArbiters: [],
    stakingOracles: [],
    stakingAgents: [],
    zkAdmins: [],
    ...overrides,
  };
}

describe("deploy-money-sepolia AIPowerRental feeRecipient (#3514)", function () {
  this.timeout(60000);

  it("emits setFeeRecipient for AIPowerRental before the ownership handoff", () => {
    const calls = postDeployCalls({ name: "AIPowerRental" }, env());
    expect(calls).to.deep.include({ fn: "setFeeRecipient", args: [SAFE] });
  });

  it("does not add a fee-recipient call to other contracts", () => {
    for (const name of ["PaymentProcessor", "EscrowService", "AgentStaking", "ZKReceiptVerifier"]) {
      const fns = postDeployCalls({ name }, env()).map((c) => c.fn);
      expect(fns).to.not.include("setFeeRecipient");
    }
  });

  it("honours an explicit FEE_RECIPIENT override", () => {
    const treasury = "0x2222222222222222222222222222222222222222";
    const calls = postDeployCalls({ name: "AIPowerRental" }, env({ feeRecipient: treasury }));
    expect(calls).to.deep.include({ fn: "setFeeRecipient", args: [treasury] });
  });

  it("refuses the deployer EOA as fee recipient", () => {
    expect(() => assertFeeRecipientAllowed(DEPLOYER, DEPLOYER)).to.throw(/deployer/);
    expect(() => assertFeeRecipientAllowed(SAFE, DEPLOYER)).to.not.throw();
  });

  it("read-back passes after setFeeRecipient + handoff and fails on the deployer default", async () => {
    const [deployer, safe] = await ethers.getSigners();

    const AIToken = await ethers.getContractFactory("AIToken");
    const token = await AIToken.deploy(ethers.parseUnits("1000", 18));
    await token.waitForDeployment();

    const MockVerifier = await ethers.getContractFactory("MockVerifier");
    const zkVerifier = await MockVerifier.deploy();
    await zkVerifier.waitForDeployment();
    const groth16Verifier = await MockVerifier.deploy();
    await groth16Verifier.waitForDeployment();

    const AIPowerRental = await ethers.getContractFactory("AIPowerRental");
    const rental = await AIPowerRental.deploy(
      await token.getAddress(),
      await zkVerifier.getAddress(),
      await groth16Verifier.getAddress()
    );
    await rental.waitForDeployment();

    // The bug state: constructor leaves feeRecipient on the deployer.
    expect(await rental.feeRecipient()).to.equal(deployer.address);

    // Script path: setFeeRecipient while deployer owns, then hand off.
    await rental.connect(deployer).setFeeRecipient(safe.address);
    await rental.connect(deployer).transferOwnership(safe.address);

    await verifyFeeRecipientReadBack(rental, safe.address);
    await expect(
      verifyFeeRecipientReadBack(rental, deployer.address)
    ).to.be.rejectedWith(/feeRecipient/);
  });

  it("deploy entrypoint runs main() unconditionally — no argv/import.meta.url guard", () => {
    // #3514 bounce regression: under `npx hardhat run` process.argv[1] is
    // the hardhat binary, so an invokedAsScript guard silently skips
    // main() and the deploy does nothing. Helpers live in
    // deploy-money-sepolia-lib.js so the entrypoint needs no guard.
    expect(deployScriptSrc).to.not.match(/invokedAsScript|pathToFileURL|import\.meta\.url/);
    expect(deployScriptSrc).to.match(/from "\.\/deploy-money-sepolia-lib\.js"/);
    expect(deployScriptSrc).to.match(/main\(\)\s*\.then\(\s*\(\)\s*=>\s*process\.exit\(0\)/);
  });
});
