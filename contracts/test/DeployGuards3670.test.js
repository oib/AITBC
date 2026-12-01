/**
 * #3670 pin — contracts/.npmrc comments must describe what the settings
 * actually do: engine-strict enforces engines only (npm ci guards the
 * lockfile), and install scripts run automatically (there is no prompt).
 * Reverting the comment corrections fails this suite.
 */
import { expect } from "chai";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const file = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", ".npmrc");
const src = fs.readFileSync(file, "utf8");

describe("DeployGuards3670 .npmrc comment accuracy", function () {
  it("engine-strict comment no longer claims it guards the lockfile", function () {
    expect(src).to.contain("engine-strict only enforces");
    expect(src).to.not.to.contain("Do not tolerate a lockfile");
  });

  it("install-scripts comment no longer claims a review prompt exists", function () {
    expect(src).to.contain("runs them automatically");
    expect(src).to.not.to.contain("leave npm's prompt in place");
  });
});
