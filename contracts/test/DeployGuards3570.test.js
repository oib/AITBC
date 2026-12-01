/**
 * #3570 pin — deploy-money-sepolia.js must hand ZKReceiptVerifier fully to
 * the Safe: addAuthorizedVerifier(owner + zkAdmins), then
 * removeAuthorizedVerifier(deployer) and setAdmin(owner), guarded on resume
 * by an admin() read (the deployer can no longer call them once admin moves).
 * The deployment record must not claim an "owner" for non-Ownable contracts,
 * and the contract must not carry the dead constants/modifier the audit
 * flagged. Reverting any of these fails the suite.
 */
import { expect } from "chai";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const read = (p) => fs.readFileSync(path.resolve(here, "..", p), "utf8");

const script = read("scripts/deploy-money-sepolia.js");
// #3514 moved the pure plan/post-deploy builders into deploy-money-sepolia-lib.js;
// source-grep pins for postDeployCalls must read the lib, exec-flow pins stay on script.
const lib = read("scripts/deploy-money-sepolia-lib.js");
const contract = read("contracts/ZKReceiptVerifier.sol");
const record = JSON.parse(read("deployments-money-sepolia.json"));

describe("#3570 ZKReceiptVerifier admin handover", function () {
  it("postDeployCalls strips the deployer and setAdmin(owner) for ZKReceiptVerifier", function () {
    const iAdd = lib.indexOf('case "ZKReceiptVerifier"');
    const iRemove = lib.indexOf('removeAuthorizedVerifier", args: [deployerAddress]', iAdd);
    const iSetAdmin = lib.indexOf('setAdmin", args: [env.owner]', iAdd);
    expect(iAdd, "ZKReceiptVerifier postDeployCalls case").to.be.greaterThan(-1);
    expect(iRemove, "removeAuthorizedVerifier(deployer)").to.be.greaterThan(iAdd);
    expect(iSetAdmin, "setAdmin(owner)").to.be.greaterThan(iRemove);
  });

  it("resume guard reads admin() and skips once admin left the deployer", function () {
    expect(script).to.contain("await c.admin()");
    expect(script).to.contain("admin() read failed after retries");
    expect(script).to.contain("skipping authorisations/setAdmin");
  });

  it("deployment record omits owner for non-Ownable contracts", function () {
    expect(script).to.contain("step.ownable ? { owner }");
    for (const entry of record) {
      if (["ZKReceiptVerifier", "Groth16Verifier"].includes(entry.contract)) {
        expect(entry, `${entry.contract} record`).to.not.have.property("owner");
      }
    }
  });

  it("contract has single-admin gating, events, and no dead code", function () {
    expect(contract).to.contain("address public admin");
    expect(contract).to.contain("modifier onlyAdmin()");
    expect(contract).to.contain("function setAdmin(");
    for (const ev of [
      "AdminUpdated",
      "AuthorizedVerifierAdded",
      "AuthorizedVerifierRemoved",
      "SettlementContractUpdated",
    ]) {
      expect(contract, ev).to.contain(`event ${ev}`);
    }
    for (const dead of [
      "CIRCUIT_VERSION",
      "MIN_SETTLEMENT_AMOUNT",
      "MAX_TIMESTAMP_DRIFT",
      "onlySettlementContract",
    ]) {
      expect(contract, dead).to.not.contain(dead);
    }
  });
});
