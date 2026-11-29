/**
 * #3653 pin — verify-deployment.js must parse every committed
 * deployments-*.json record shape and map record keys to artifact names.
 * Reverting the fix (passing record keys straight to getContractFactory,
 * or iterating a flat object expecting {name: address}) fails these tests.
 */
import { expect } from "chai";
import {
  artifactCandidatesFor,
  normalizeDeployments,
  RECORD_KEY_TO_ARTIFACT,
} from "../scripts/deployment-records.js";

const ADDR_A = "0x0000000000000000000000000000000000000001";
const ADDR_B = "0x0000000000000000000000000000000000000002";

describe("DeployGuards3653 deployment-record parsing", function () {
  it("parses array records by entry.contract/entry.address", function () {
    const raw = [
      { contract: "AgentMarketV2", address: ADDR_A, chainId: 11155111 },
      { contract: "AIToken", address: ADDR_B },
      { contract: "NoAddress" },
      { address: ADDR_A },
    ];
    expect(normalizeDeployments(raw)).to.deep.equal([
      { key: "AgentMarketV2", address: ADDR_A },
      { key: "AIToken", address: ADDR_B },
    ]);
  });

  it("parses flat {name: address} maps and skips non-address values", function () {
    const raw = { AIToken: ADDR_A, AgentMarketV2: ADDR_B, note: "not-an-address", nested: { x: 1 } };
    expect(normalizeDeployments(raw)).to.deep.equal([
      { key: "AIToken", address: ADDR_A },
      { key: "AgentMarketV2", address: ADDR_B },
    ]);
  });

  it("parses the retired {contracts: {name: address}} shape", function () {
    const raw = { network: "sepolia", contracts: { AIToken: ADDR_A, TreasuryManager: ADDR_B } };
    expect(normalizeDeployments(raw)).to.deep.equal([
      { key: "AIToken", address: ADDR_A },
      { key: "TreasuryManager", address: ADDR_B },
    ]);
  });

  it("returns [] for empty or non-object input", function () {
    expect(normalizeDeployments([])).to.deep.equal([]);
    expect(normalizeDeployments(null)).to.deep.equal([]);
    expect(normalizeDeployments("x")).to.deep.equal([]);
  });

  it("maps the AgentMarketV2 record key to the AgentMarketplaceV2 artifact", function () {
    expect(RECORD_KEY_TO_ARTIFACT.AgentMarketV2).to.equal("AgentMarketplaceV2");
    expect(artifactCandidatesFor("AgentMarketV2")).to.deep.equal([
      "AgentMarketplaceV2",
      "AgentMarketV2",
    ]);
    // Unknown keys try the key itself (deduped when no alias exists).
    expect(artifactCandidatesFor("AIToken")).to.deep.equal(["AIToken"]);
  });
});
