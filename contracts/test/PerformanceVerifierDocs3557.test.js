/**
 * #3557 pin — the two orphaned NatSpec blocks in PerformanceVerifier.sol
 * must sit on the functions they document: the provider-history block on
 * getProviderHistory (not getPerformanceMetrics) and the unpause block on
 * unpause() (not _rewardProvider).
 */
import { expect } from "chai";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const file = path.resolve(
  path.dirname(fileURLToPath(import.meta.url)),
  "..",
  "contracts",
  "PerformanceVerifier.sol"
);
const src = fs.readFileSync(file, "utf8");

function docBlockFor(fnName) {
  const idx = src.indexOf(`function ${fnName}(`);
  expect(idx, `${fnName} not found`).to.be.greaterThan(-1);
  const before = src.slice(0, idx);
  const docIdx = before.lastIndexOf("/**");
  expect(docIdx, `${fnName} has no doc block`).to.be.greaterThan(-1);
  // The doc block must be the nearest comment: its close must precede
  // the function and no other comment may sit between them.
  const closeIdx = src.indexOf("*/", docIdx);
  expect(closeIdx, `${fnName} doc block unterminated`).to.be.greaterThan(-1);
  expect(closeIdx, `${fnName} has a comment between doc and function`).to.be.lessThan(idx);
  return src.slice(docIdx, idx);
}

describe("PerformanceVerifier3557 doc placement", function () {
  it("provider-history doc sits on getProviderHistory", function () {
    const doc = docBlockFor("getProviderHistory");
    expect(doc).to.contain("Gets performance history for a provider");
  });

  it("unpause doc sits on unpause()", function () {
    const doc = docBlockFor("unpause");
    expect(doc).to.contain("Unpause function");
  });

  it("orphaned blocks are gone from their old homes", function () {
    const metricsDoc = docBlockFor("getPerformanceMetrics");
    expect(metricsDoc).to.not.contain("performance history for a provider");
    const rewardDocRegion = src.slice(
      src.indexOf("function _rewardProvider"),
      src.indexOf("function _penalizeProvider")
    );
    expect(rewardDocRegion).to.not.contain("Unpause function");
  });
});
