/**
 * #3664 pin — rehearsal/safe-exec.js must refuse a REHEARSAL_OWNER_CALL
 * override that has no read-back mapping BEFORE any key is read, and must
 * read back via the per-call getter instead of hardcoded feeRecipient().
 * Reverting fails this suite.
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
  "safe-exec.js"
);
const src = fs.readFileSync(file, "utf8");

describe("DeployGuards3664 safe-exec read-back map", function () {
  it("defines a per-call READBACKS map and refuses unmapped overrides early", function () {
    expect(src).to.contain("READBACKS");
    expect(src).to.contain("has no read-back mapping");
    expect(src).to.contain("refusing before signing");
    // The refusal must happen before key material is touched: the throw
    // sits at module top level, ahead of the signer setup.
    const throwAt = src.indexOf("has no read-back mapping");
    const keyAt = src.search(/readDeployerKey|privateKey|PRIVATE_KEY/);
    expect(throwAt).to.be.greaterThan(-1);
    expect(keyAt === -1 || throwAt < keyAt, "read-back refusal must precede key reads").to.equal(true);
  });

  it("reads back through the mapped getter, not hardcoded feeRecipient()", function () {
    expect(src).to.contain("ro[readback.getter]()");
    expect(src).to.not.to.contain("ro.feeRecipient()");
  });
});
