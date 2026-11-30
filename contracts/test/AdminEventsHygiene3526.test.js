/**
 * #3526 pin — every admin/state-changing function named by the audit emits
 * an event. Covers cancelRental, which the forge pin does not exercise.
 */
import { expect } from "chai";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const dir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const read = (f) => fs.readFileSync(path.join(dir, f), "utf8");

function fnBody(src, signature) {
  const idx = src.indexOf(signature);
  expect(idx, `${signature} not found`).to.be.greaterThan(-1);
  const next = src.indexOf("\n    function ", idx + signature.length);
  return src.slice(idx, next === -1 ? undefined : next);
}

describe("AdminEvents3526 event coverage", function () {
  it("AIPowerRental.cancelRental emits RentalCancelled", function () {
    const body = fnBody(read("contracts/AIPowerRental.sol"), "function cancelRental(");
    expect(body).to.contain("emit RentalCancelled(");
  });

  it("EscrowService admin setters all emit", function () {
    const src = read("contracts/EscrowService.sol");
    const cases = [
      ["function authorizeOracle(", "OracleAuthorized"],
      ["function revokeOracle(", "OracleRevoked"], // pre-existing
      ["function setOracleVerificationThreshold(", "OracleVerificationThresholdUpdated"],
      ["function setOracleVerificationDelay(", "OracleVerificationDelayUpdated"],
      ["function assignMultipleOracles(", "OraclesAssigned"],
      ["function setEmergencyReleaseVotingThreshold(", "EmergencyReleaseVotingThresholdUpdated"],
      ["function setEmergencyReleaseQuorum(", "EmergencyReleaseQuorumUpdated"],
      ["function setEmergencyReleaseTimelock(", "EmergencyReleaseTimelockUpdated"],
      ["function authorizeArbiter(", "ArbiterAuthorized"],
      ["function revokeArbiter(", "ArbiterRevoked"],
      ["function setEnergyPricing(", "EnergyPricingUpdated"],
    ];
    for (const [sig, event] of cases) {
      expect(fnBody(src, sig), sig).to.contain(`emit ${event}(`);
    }
  });

  it("PaymentProcessor admin functions all emit", function () {
    const src = read("contracts/PaymentProcessor.sol");
    const cases = [
      ["function authorizePayee(", "PayeeAuthorized"],
      ["function revokePayee(", "PayeeRevoked"],
      ["function authorizePayer(", "PayerAuthorized"],
      ["function revokePayer(", "PayerRevoked"],
      ["function authorizeReleaseVerifier(", "ReleaseVerifierAuthorized"],
      ["function revokeReleaseVerifier(", "ReleaseVerifierRevoked"],
      ["function updatePlatformFee(", "PlatformFeeUpdated"],
    ];
    for (const [sig, event] of cases) {
      expect(fnBody(src, sig), sig).to.contain(`emit ${event}(`);
    }
  });

  it("AIPowerRental admin functions all emit", function () {
    const src = read("contracts/AIPowerRental.sol");
    const cases = [
      ["function cancelRental(", "RentalCancelled"],
      ["function setEnergyPricing(", "EnergyPricingUpdated"],
      ["function setFeeRecipient(", "FeeRecipientUpdated"],
      ["function updatePlatformFee(", "PlatformFeeUpdated"],
      ["function updateSLAPenaltyBps(", "SLAPenaltyUpdated"],
      ["function updatePerformanceSubmissionWindow(", "PerformanceSubmissionWindowUpdated"],
      ["function setRequireProtectedRentals(", "RequireProtectedRentalsUpdated"],
    ];
    for (const [sig, event] of cases) {
      expect(fnBody(src, sig), sig).to.contain(`emit ${event}(`);
    }
  });
});
