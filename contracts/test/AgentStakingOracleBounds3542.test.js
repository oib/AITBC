import { expect } from "chai";
import { network } from "hardhat";
const { ethers } = await network.getOrCreate();

// #3542 AUDIT-CT-STAKE-ACCURACY-UNBOUNDED-PINS-DIAMOND-1: oracle accuracy
// was never range-checked (percent scale, but a basis-point value like 9500
// pins averageAccuracy -- and the tier -- for hundreds of updates), and the
// EIP-712 path's signer == msg.sender check made the signature redundant.
// Unfixed: accuracy 9500 is accepted on both paths, and a non-oracle caller
// cannot relay an oracle-signed update.

async function signPerformanceUpdate(
  oracleSigner, staking, agentWallet, accuracy, successful, timestamp, nonce
) {
  const domain = {
    name: "AgentStaking",
    version: "1",
    chainId: (await ethers.provider.getNetwork()).chainId,
    verifyingContract: await staking.getAddress(),
  };
  const types = {
    PerformanceUpdate: [
      { name: "agentWallet", type: "address" },
      { name: "accuracy", type: "uint256" },
      { name: "successful", type: "bool" },
      { name: "timestamp", type: "uint256" },
      { name: "nonce", type: "uint256" },
    ],
  };
  return oracleSigner.signTypedData(domain, types, {
    agentWallet, accuracy, successful, timestamp, nonce,
  });
}

describe("AgentStaking oracle accuracy bounds + relayer path (#3542)", function () {
  let token, staking;
  let owner, oracle, relayer, agentWallet;

  beforeEach(async function () {
    [owner, oracle, relayer, agentWallet] = await ethers.getSigners();

    const AIToken = await ethers.getContractFactory("AIToken");
    token = await AIToken.deploy(ethers.parseEther("1000000"));
    await token.waitForDeployment();

    const AgentStaking = await ethers.getContractFactory("AgentStaking");
    staking = await AgentStaking.deploy(await token.getAddress(), owner.address);
    await staking.waitForDeployment();

    await staking.addSupportedAgent(agentWallet.address, 0);
    await staking.addOracle(oracle.address);
    await staking.setPerformanceUpdateDelay(0);
  });

  it("rejects accuracy above 100 on the direct oracle path", async function () {
    await expect(
      staking.connect(oracle).updateAgentPerformance(agentWallet.address, 101, true)
    ).to.be.revertedWith("Accuracy out of range");
    // The basis-point-scale poison value from the finding.
    await expect(
      staking.connect(oracle).updateAgentPerformance(agentWallet.address, 9500, true)
    ).to.be.revertedWith("Accuracy out of range");
    // Boundary still works.
    await staking.connect(oracle).updateAgentPerformance(agentWallet.address, 100, true);
    const metrics = await staking.getAgentMetrics(agentWallet.address);
    expect(metrics[3]).to.equal(100); // averageAccuracy
  });

  it("rejects accuracy above 100 on the signature path too", async function () {
    const nonce = await staking.oracleNonces(oracle.address);
    const block = await ethers.provider.getBlock("latest");
    const signature = await signPerformanceUpdate(
      oracle, staking, agentWallet.address, 9500, true, block.timestamp, nonce
    );
    await expect(
      staking.connect(oracle).updateAgentPerformanceWithSignature(
        agentWallet.address, 9500, true, block.timestamp, nonce, signature
      )
    ).to.be.revertedWith("Accuracy out of range");
    // The failed call must not consume the oracle's nonce.
    expect(await staking.oracleNonces(oracle.address)).to.equal(nonce);
  });

  it("lets a non-oracle relayer submit an oracle-signed update", async function () {
    const nonce = await staking.oracleNonces(oracle.address);
    const block = await ethers.provider.getBlock("latest");
    const signature = await signPerformanceUpdate(
      oracle, staking, agentWallet.address, 88, true, block.timestamp, nonce
    );

    // relayer is not an oracle; unfixed this reverts "Not authorized oracle".
    await expect(
      staking.connect(relayer).updateAgentPerformanceWithSignature(
        agentWallet.address, 88, true, block.timestamp, nonce, signature
      )
    ).to.emit(staking, "PerformanceUpdateWithSignature")
      .withArgs(oracle.address, agentWallet.address);

    const metrics = await staking.getAgentMetrics(agentWallet.address);
    expect(metrics[4]).to.equal(1); // totalSubmissions
    expect(metrics[5]).to.equal(1); // successfulSubmissions
    expect(await staking.oracleNonces(oracle.address)).to.equal(nonce + 1n);
  });

  it("rejects a relayed payload the signer did not authorize", async function () {
    const nonce = await staking.oracleNonces(oracle.address);
    const block = await ethers.provider.getBlock("latest");
    // relayer signs the payload itself -- recovers to a non-oracle.
    const signature = await signPerformanceUpdate(
      relayer, staking, agentWallet.address, 88, true, block.timestamp, nonce
    );
    await expect(
      staking.connect(relayer).updateAgentPerformanceWithSignature(
        agentWallet.address, 88, true, block.timestamp, nonce, signature
      )
    ).to.be.revertedWith("Signer not authorized oracle");
    expect(await staking.oracleNonces(oracle.address)).to.equal(nonce);
  });
});
