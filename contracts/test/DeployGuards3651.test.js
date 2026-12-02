/**
 * #3651 pin — deploy-money-sepolia.js must (a) plan
 * removeAuthorizedVerifier(deployer) as the LAST ZKReceiptVerifier
 * post-deploy call, after every addAuthorizedVerifier, so the disposable
 * deployer key does not stay an equal admin forever; (b) treat an
 * already-removed deployer as in-place on resume; (c) read back that the
 * deployer is no longer an authorizedVerifier and fail loudly if not;
 * (d) stop recording an owner for the non-Ownable verifiers. Reverting
 * any of these removes the markers and fails the suite.
 *
 * Reads deploy-money-sepolia.js + deploy-money-sepolia-lib.js concatenated
 * (post-#3514 restructure — validator composition adaptation).
 */
import { expect } from "chai";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

// Validator composition note (#3514×#3651): #3514 split the deploy logic
// into deploy-money-sepolia-lib.js, so this pin reads script + lib
// concatenated — the assertions are file-location-blind markers, and the
// restructure must not be able to dodge them by moving code across the seam.
const here = path.dirname(fileURLToPath(import.meta.url));
const src = ["deploy-money-sepolia.js", "deploy-money-sepolia-lib.js"]
  .map((f) => fs.readFileSync(path.resolve(here, "..", "scripts", f), "utf8"))
  .join("\n");

describe("DeployGuards3651 ZK deployer admin removal", function () {
  it("plans removeAuthorizedVerifier(deployer) inside the ZKReceiptVerifier case", function () {
    expect(src).to.contain('fn: "removeAuthorizedVerifier"');
    expect(src).to.contain("env.deployerAddress");
    // The deployer address must be plumbed into env at construction.
    expect(src).to.contain("deployerAddress: deployer");
  });

  it("orders the removal after every addAuthorizedVerifier push", function () {
    const zkCase = src.indexOf('case "ZKReceiptVerifier":');
    const nextCase = src.indexOf('case "PaymentProcessor":');
    const lastAdd = src.indexOf("for (const a of env.zkAdmins)");
    const removal = src.indexOf('fn: "removeAuthorizedVerifier"');
    expect(zkCase, "ZKReceiptVerifier case missing").to.be.greaterThan(-1);
    expect(nextCase, "PaymentProcessor case missing").to.be.greaterThan(zkCase);
    expect(lastAdd, "zkAdmins addAuthorizedVerifier loop missing").to.be.greaterThan(zkCase);
    expect(removal, "removeAuthorizedVerifier call missing").to.be.greaterThan(lastAdd);
    expect(removal).to.be.lessThan(nextCase);
  });

  it("skips the removal when the deployer is a meant-to-stay admin", function () {
    expect(src).to.contain("zkDeployerKeepsAdmin");
    expect(src).to.contain("removeAuthorizedVerifier skipped");
  });

  it("authorizationInPlace covers removeAuthorizedVerifier", function () {
    expect(src).to.contain("ZKReceiptVerifier.removeAuthorizedVerifier");
    // In place = already NOT authorized; the await is required because the
    // mapping getter returns a promise (!promise is always false).
    expect(src).to.contain("return !(await c.authorizedVerifiers(arg))");
  });

  it("reads back that the deployer is no longer authorizedVerifier", function () {
    expect(src).to.contain("authorizedVerifiers(deployer.address)");
    expect(src).to.contain("deployer still authorizedVerifier after removeAuthorizedVerifier");
  });

  it("does not record an owner for non-Ownable contracts", function () {
    // The record entry must gate the owner key on step.ownable — the
    // hardcoded `owner,` line recorded the Safe as owner of
    // ZKReceiptVerifier/Groth16Verifier which have no owner().
    expect(src).to.contain("step.ownable ? { owner }");
  });
});
