import { describe, it } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { resolveRpc, resolveRecord, readDeployerKey, assertRecordMatchesChain, liveBridgeAddresses, assertRehearsalBridgeTarget } from "./guards.js";

describe("resolveRpc", () => {
  it("allows http/https on exact loopback hostnames", () => {
    for (const u of ["http://127.0.0.1:8545", "http://localhost:8545", "https://localhost", "http://[::1]:8545"]) {
      assert.equal(resolveRpc({ RPC_URL: u }), u);
    }
  });
  it("refuses lookalike hosts that fooled the old unanchored regex", () => {
    for (const u of ["http://127.0.0.1.evil.example", "http://localhost.evil.example", "http://localhost@evil.example"]) {
      assert.throws(() => resolveRpc({ RPC_URL: u }), /refusing|invalid/);
    }
  });
  it("refuses non-loopback and non-http(s)", () => {
    for (const u of ["https://sepolia.infura.io/v3/x", "ftp://127.0.0.1", "http://127.0.0.1:8545@evil.example", "http://user:pw@127.0.0.1:8545", "http://user:pw@localhost:8545"]) {
      assert.throws(() => resolveRpc({ RPC_URL: u }), /refusing|invalid/);
    }
  });
});

describe("readDeployerKey", () => {
  it("refuses a key file readable by group/other, accepts stricter owner-only modes", () => {
    const f = path.join(fs.mkdtempSync(path.join(os.tmpdir(), "k")), "k");
    fs.writeFileSync(f, "a".repeat(64));
    // #3666: same rule as lib.js assertKeyFileMode — group/other bits refuse,
    // owner-only modes like 0400 are fine (the old === 0600 check refused them).
    for (const mode of [0o644, 0o640, 0o604, 0o620]) {
      fs.chmodSync(f, mode);
      assert.throws(() => readDeployerKey(f), /0600/);
    }
    for (const mode of [0o600, 0o400]) {
      fs.chmodSync(f, mode);
      assert.equal(readDeployerKey(f), `0x${"a".repeat(64)}`);
    }
  });
});

describe("resolveRecord", () => {
  it("refuses paths inside contracts/ or named deployments.json", () => {
    const here = path.resolve(import.meta.dirname, "../..");
    assert.throws(() => resolveRecord({ DEPLOY_RECORD: `${here}/x.json` }), /inside contracts/);
    assert.throws(() => resolveRecord({ DEPLOY_RECORD: "/tmp/deployments.json" }), /named like/);
    assert.equal(resolveRecord({ DEPLOY_RECORD: "/tmp/r.json" }), "/tmp/r.json");
  });
});

// #3650 — rehearsal scripts must refuse a bridge the deployment ledger lists
// as live (the live Sepolia CrossChainBridge is Safe-owned; roundtrip would
// unpause it, rewrite token config, add validators and sweep its whole
// token balance) unless REHEARSAL_BRIDGE_ALLOWLIST names the address.
describe("liveBridgeAddresses / assertRehearsalBridgeTarget", () => {
  const LIVE = "0x29D59bb1Ceb83A894Cc5a41dd99eb80f28A38ed9";
  const REHEARSAL = "0xb78c000000000000000000000000000000000000";

  function deploymentsFile(rows) {
    const f = path.join(fs.mkdtempSync(path.join(os.tmpdir(), "dep-")), "d.json");
    fs.writeFileSync(f, JSON.stringify(rows));
    return f;
  }

  it("lists only non-deprecated CrossChainBridge rows, lowercased", () => {
    const f = deploymentsFile([
      { contract: "CrossChainBridge", address: LIVE },
      { contract: "CrossChainBridge", address: "0xOLD", deprecated: true },
      { contract: "Other", address: "0xNOTBRIDGE" },
    ]);
    assert.deepEqual(liveBridgeAddresses(f), [LIVE.toLowerCase()]);
  });

  it("refuses the real live bridge from the checked-in ledger", () => {
    // The shipped deployments-bridge-sepolia.json must classify the live
    // Sepolia bridge as live — this pin dies if the ledger drifts.
    assert.ok(liveBridgeAddresses().includes(LIVE.toLowerCase()));
    assert.throws(() => assertRehearsalBridgeTarget(LIVE, {}), /LIVE CrossChainBridge/);
  });

  it("passes a non-live (rehearsal) bridge", () => {
    assert.doesNotThrow(() => assertRehearsalBridgeTarget(REHEARSAL, {}));
  });

  it("refuses a live bridge without the allow-list, allows it when named", () => {
    const live = [LIVE];
    assert.throws(() => assertRehearsalBridgeTarget(LIVE, {}, live), /LIVE CrossChainBridge/);
    assert.throws(
      () => assertRehearsalBridgeTarget(LIVE, { REHEARSAL_BRIDGE_ALLOWLIST: "0xOTHER" }, live),
      /LIVE CrossChainBridge/,
    );
    assert.doesNotThrow(() =>
      assertRehearsalBridgeTarget(LIVE, { REHEARSAL_BRIDGE_ALLOWLIST: `0xpad, ${LIVE}` }, live),
    );
  });
});

describe("assertRecordMatchesChain (#3666)", () => {
  const code = async () => "0x6000";
  const empty = async () => "0x";

  it("passes when chain id matches and every recorded address has code", async () => {
    const record = { network: 31337, deployed: { A: { address: "0xA" }, B: { address: "0xB" } } };
    await assertRecordMatchesChain(record, 31337, code);
  });

  it("refuses a resume across a different chain id", async () => {
    const record = { network: 31337, deployed: { A: { address: "0xA" } } };
    await assert.rejects(() => assertRecordMatchesChain(record, 1, code), /refusing to resume across chains/);
  });

  it("refuses when a recorded address has no code (empty chain after restart)", async () => {
    const record = { network: 31337, deployed: { A: { address: "0xA" }, B: { address: "0xB" } } };
    const getCode = async (a) => (a === "0xB" ? "0x" : "0x6000");
    await assert.rejects(() => assertRecordMatchesChain(record, 31337, getCode), /B at 0xB has no code/);
  });

  it("tolerates undefined bytecode the same as empty", async () => {
    const record = { network: 31337, deployed: { A: { address: "0xA" } } };
    await assert.rejects(() => assertRecordMatchesChain(record, 31337, async () => undefined), /no code/);
  });
});
