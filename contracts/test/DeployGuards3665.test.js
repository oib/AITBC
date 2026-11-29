/**
 * #3665 pin — rehearsal/smoke-1118.js checks must be real assertions, not
 * vacuous ones: snapshot timing warped before proposal creation, an actual
 * hasVoted read, a claims-length delta, and the stranger-blocked check must
 * match the specific snapshot revert — not any error. Reverting fails.
 */
import { expect } from "chai";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const file = path.resolve(
  path.dirname(fileURLToPath(import.meta.url)),
  "..",
  "scripts",
  "rehearsal",
  "smoke-1118.js"
);
const src = fs.readFileSync(file, "utf8");

describe("DeployGuards3665 smoke-1118 real assertions", function () {
  it("warps time before proposal creation so snapshot power is deterministic", function () {
    const warp = src.indexOf('evm_increaseTime');
    const create = src.indexOf('"createProposal"');
    expect(warp).to.be.greaterThan(-1);
    expect(create).to.be.greaterThan(-1);
    expect(warp).to.be.lessThan(create);
  });

  it("asserts an actual vote snapshot outcome via hasVoted", function () {
    expect(src).to.contain('"hasVoted"');
    expect(src).to.contain("relayVoted");
  });

  it("asserts the reward claim count actually grew", function () {
    expect(src).to.contain("claimsBefore");
    expect(src).to.contain("claims.length > claimsBefore");
    expect(src).to.not.to.contain("claims.length >= 0");
  });

  it("stranger-blocked only counts the snapshot-power revert", function () {
    expect(src).to.contain("/No voting power/");
    expect(src).to.not.to.contain("catch { strangerBlocked = true; }");
  });
});
