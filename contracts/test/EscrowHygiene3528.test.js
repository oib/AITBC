/**
 * #3528 pin — dead deps stay removed, tautologies stay removed, and the
 * IEnergyPricing doc no longer claims to be view-only.
 */
import { expect } from "chai";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const dir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const read = (f) => fs.readFileSync(path.join(dir, f), "utf8");

describe("EscrowHygiene3528 dead deps + tautologies", function () {
  it("dead state vars stay removed", function () {
    const escrow = read("contracts/EscrowService.sol");
    const processor = read("contracts/PaymentProcessor.sol");
    const rental = read("contracts/AIPowerRental.sol");
    expect(escrow).to.not.contain("AIPowerRental public aiPowerRental");
    expect(escrow).to.not.contain("PaymentProcessor public paymentProcessor");
    expect(escrow).to.not.contain('import "./AIPowerRental.sol"');
    expect(escrow).to.not.contain('import "./PaymentProcessor.sol"');
    expect(processor).to.not.contain("AIPowerRental public aiPowerRental");
    expect(processor).to.not.contain('import "./AIPowerRental.sol"');
    expect(rental).to.not.contain("Groth16Verifier public groth16Verifier");
    expect(rental).to.not.contain('import "./Groth16Verifier.sol"');
  });

  it("tautological checks stay removed", function () {
    const escrow = read("contracts/EscrowService.sol");
    const rental = read("contracts/AIPowerRental.sol");
    expect(escrow).to.not.contain('require(newDelay >= 0, "Delay cannot be negative")');
    expect(escrow).to.not.contain('"Release amount below energy floor"');
    expect(rental).to.not.contain('"Price below pinned energy floor"');
    expect(rental).to.not.contain('"Buyer cap exceeded at funding"');
  });

  it("IEnergyPricing is not documented as view-only", function () {
    const iface = read("contracts/IEnergyPricing.sol");
    expect(iface).to.not.contain("View interface for the energy-cost floor");
    expect(iface).to.contain("read views plus the publisher/admin mutators");
  });
});
