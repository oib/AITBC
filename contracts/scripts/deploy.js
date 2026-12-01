import { network as hardhatNetwork } from "hardhat";
import hre from "hardhat";
import { verifyContract } from "@nomicfoundation/hardhat-verify/verify";
const connection = await hardhatNetwork.getOrCreate();
const { ethers } = connection;
// Deploy ZKReceiptVerifier.
//
// deploy-testnet.sh invoked `hardhat run scripts/deploy.js` while this file did not
// exist -- the script printed its own source as a "template" in the fallback branch
// instead (SC-11). Extracted here so the documented path actually runs.
//
// ethers v6 + Hardhat 3 (#3659): addresses come from getAddress(), receipts
// from deploymentTransaction().wait() (no confirmation-count argument), and
// verification goes through the hardhat-verify plugin's verifyContract API —
// there is no `verify:verify` task and no `hre.run` in HH3.

async function main() {
  const Verifier = await ethers.getContractFactory("ZKReceiptVerifier");
  const verifier = await Verifier.deploy();
  await verifier.waitForDeployment();
  const address = await verifier.getAddress();
  console.log("ZKReceiptVerifier deployed to:", address);

  // Verify on Etherscan for real networks. `network` comes from hre rather than an
  // implicit global, which is what made the original template fail under `hardhat run`.
  if (connection.networkName !== "localhost" && connection.networkName !== "hardhat") {
    const deployTx = verifier.deploymentTransaction();
    if (deployTx) await deployTx.wait();
    try {
      await verifyContract({ address, constructorArgs: [] }, hre);
    } catch (e) {
      console.warn("on-chain verification failed — verify manually with:");
      console.warn(`  npx hardhat verify --network ${connection.networkName} ${address}`);
      throw e;
    }
  }
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
