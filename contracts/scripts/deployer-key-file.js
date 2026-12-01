/**
 * Deployer-key-file discipline, dependency-free so hardhat.config.js can
 * use it without pulling the rehearsal stack (viem, protocol-kit) into
 * every hardhat invocation.
 *
 * Key discipline: a deployer key is read from a mode-0600 file into memory
 * only. It is never printed, logged, exported to the environment, placed in
 * argv, or written anywhere else. Every guard that can be checked before a
 * key is loaded is checked first.
 */

import fs from "node:fs";

const KEY_RE = /^(0x)?[0-9a-fA-F]{64}$/;

/** A key file must be mode 0600 — any group or other bit refuses the read. */
export function assertKeyFileMode(file) {
  if (fs.statSync(file).mode & 0o077) {
    throw new Error(`${file} has group/other permission bits set — key files must be mode 0600`);
  }
}

/**
 * Read DEPLOYER_KEY_FILE into memory: mode 0600 required, content must be a
 * bare or 0x-prefixed 64-hex key. Validation happens BEFORE ethers.Wallet so
 * a malformed file cannot echo its content through an ethers error. Error
 * messages never carry file content.
 */
export function readDeployerKeyFile(keyFile) {
  assertKeyFileMode(keyFile);
  const raw = fs.readFileSync(keyFile, "utf8").trim();
  if (!KEY_RE.test(raw)) {
    throw new Error("DEPLOYER_KEY_FILE does not contain a single 64-hex secp256k1 key");
  }
  return raw.startsWith("0x") ? raw : `0x${raw}`;
}
