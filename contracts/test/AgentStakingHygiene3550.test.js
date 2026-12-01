import { expect } from "chai";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";
import { network } from "hardhat";
const { ethers } = await network.getOrCreate();

// #3550 AUDIT-CT-STAKE-DEAD-STATE-EVENTS-NATSPEC-1: dead state/events/docs.
// Unfixed: performanceVerifier/rewardDistributionInterval/appealCooldown
// getters exist, autoCompound=true is silently accepted, unbondStake emits
// nothing, StakeUnbonded fires at completion, and the _slashAllStakesForAgent
// NatSpec sits above _settleStakeExit.
describe("AgentStaking dead state/events/docs (#3550)", function () {
  let staking, token, verifier;
  let owner, staker, agent;
  const LOCK = 30 * 24 * 60 * 60;

  beforeEach(async function () {
    [owner, staker, agent] = await ethers.getSigners();

    const AIToken = await ethers.getContractFactory("AIToken");
    token = await AIToken.deploy(ethers.parseEther("1000000"));
    await token.waitForDeployment();
    await token.transfer(staker.address, ethers.parseEther("100000"));

    const MockVerifier = await ethers.getContractFactory("MockVerifier");
    verifier = await MockVerifier.deploy();
    await verifier.waitForDeployment();

    const AgentStaking = await ethers.getContractFactory("AgentStaking");
    staking = await AgentStaking.deploy(
      await token.getAddress(),
      await verifier.getAddress()
    );
    await staking.waitForDeployment();

    await staking.addSupportedAgent(agent.address, 0);
    await staking.setStakeCooldown(0);
    await token.connect(staker).approve(await staking.getAddress(), ethers.MaxUint256);
  });

  it("dead state getters are gone (constructor arg kept for compat)", async function () {
    expect(staking.performanceVerifier).to.be.undefined;
    expect(staking.rewardDistributionInterval).to.be.undefined;
    expect(staking.appealCooldown).to.be.undefined;
  });

  it("autoCompound=true is rejected instead of silently ignored", async function () {
    await expect(
      staking.connect(staker).stakeOnAgent(agent.address, ethers.parseEther("100"), LOCK, true)
    ).to.be.revertedWith("Auto-compound not supported");
    // false still works.
    await staking.connect(staker).stakeOnAgent(agent.address, ethers.parseEther("100"), LOCK, false);
  });

  it("unbondStake emits UnbondingStarted; completion emits no StakeUnbonded", async function () {
    const tx = await staking.connect(staker).stakeOnAgent(
      agent.address, ethers.parseEther("100"), LOCK, false
    );
    await tx.wait();
    const stakeId = (await staking.stakeCounter()) - 1n;

    await ethers.provider.send("evm_increaseTime", [LOCK + 1]);
    await ethers.provider.send("evm_mine");

    const unbondTx = await staking.connect(staker).unbondStake(stakeId);
    const unbondReceipt = await unbondTx.wait();
    const started = unbondReceipt.logs.filter(
      (l) => l.fragment && l.fragment.name === "UnbondingStarted"
    );
    expect(started.length).to.equal(1);
    expect(started[0].args[0]).to.equal(stakeId);

    // The misleading event is gone from the ABI entirely.
    const eventNames = staking.interface.fragments
      .filter((f) => f.type === "event")
      .map((f) => f.name);
    expect(eventNames).to.include("UnbondingStarted");
    expect(eventNames).to.not.include("StakeUnbonded");

    await ethers.provider.send("evm_increaseTime", [8 * 24 * 60 * 60]);
    await ethers.provider.send("evm_mine");
    const doneTx = await staking.connect(staker).completeUnbonding(stakeId);
    const doneReceipt = await doneTx.wait();
    const completed = doneReceipt.logs.filter(
      (l) => l.fragment && l.fragment.name === "StakeCompleted"
    );
    expect(completed.length).to.equal(1);
  });

  it("_slashAllStakesForAgent NatSpec sits above its own function", async function () {
    const here = dirname(fileURLToPath(import.meta.url));
    const src = readFileSync(join(here, "../contracts/AgentStaking.sol"), "utf8");
    const docEnd = src.indexOf("@return slashedTotal");
    const fn = src.indexOf("function _slashAllStakesForAgent(");
    const settle = src.indexOf("function _settleStakeExit(");
    expect(docEnd).to.be.greaterThan(-1);
    expect(fn).to.be.greaterThan(docEnd);
    // The doc block must not be stranded above _settleStakeExit.
    const between = src.slice(docEnd, fn);
    expect(between).to.not.include("function _settleStakeExit(");
    expect(settle).to.be.greaterThan(-1);
  });
});
