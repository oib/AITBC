/**
 * #3559 pin — depositTokens pulled tokens into the contract without
 * creating or funding any pool, so it must stay deleted.
 */
import { expect } from "chai";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const file = path.resolve(
  path.dirname(fileURLToPath(import.meta.url)),
  "..",
  "contracts",
  "RewardDistributor.sol"
);
const src = fs.readFileSync(file, "utf8");

describe("RewardDistributor3559 dead deposit surface", function () {
  it("depositTokens stays removed", function () {
    expect(src).to.not.contain("function depositTokens");
    expect(src).to.not.contain("TokensDeposited");
  });
});
