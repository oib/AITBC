/**
 * #3671 pin — contracts/package.json `overrides` must only name packages
 * present in the resolved package-lock.json tree. The five dead overrides
 * (uuid, tmp, nanoid, underscore, cookie) matched nothing in the lock
 * file, so they pinned nothing; re-adding any override for an absent
 * package fails this test.
 */
import { expect } from "chai";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const contractsDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const pkg = JSON.parse(fs.readFileSync(path.join(contractsDir, "package.json"), "utf8"));
const lock = JSON.parse(fs.readFileSync(path.join(contractsDir, "package-lock.json"), "utf8"));

// Lockfile v3 `packages` keys are install paths like "node_modules/ws".
const installed = new Set(
  Object.keys(lock.packages || {}).map((p) => p.replace(/^.*node_modules\//, "")),
);

// Top-level override keys are package names; nested objects inside an
// override (e.g. "@safe-global/safe-contracts": {"ethers": "$ethers"})
// are sub-path rules, not package names.
const overrideNames = Object.keys(pkg.overrides || {});

describe("DeployGuards3671 npm overrides", function () {
  it("every override names a package present in the resolved lock tree", function () {
    const dead = overrideNames.filter((name) => !installed.has(name));
    expect(dead, `overrides for packages absent from package-lock.json: ${dead.join(", ")}`).to.deep.equal([]);
  });

  it("the five dead overrides stay removed", function () {
    for (const name of ["uuid", "tmp", "nanoid", "underscore", "cookie"]) {
      expect(pkg.overrides, `${name} override is dead weight`).to.not.have.property(name);
    }
  });
});
