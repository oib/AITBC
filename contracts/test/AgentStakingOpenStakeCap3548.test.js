import { expect } from "chai";
import { network } from "hardhat";
const { ethers } = await network.getOrCreate();

// #3548 AUDIT-CT-STAKE-LIFETIME-STAKE-CAP-LOCKOUT-1: userStakeCount was a
// lifetime counter, so maxStakesPerUser locked an address out forever even
// with zero open stakes. It is now an open-stake count released in
// _settleStakeExit (both exit paths).
describe("AgentStaking open-stake cap (#3548)", function () {
  let staking, token;
  let owner, staker, agent;
  const LOCK = 30 * 24 * 60 * 60; // listed APY tier (#3549 compat)
  const AMOUNT = ethers.parseEther("100");

  beforeEach(async function () {
    [owner, staker, agent] = await ethers.getSigners();

    const AIToken = await ethers.getContractFactory("AIToken");
    token = await AIToken.deploy(ethers.parseEther("10000000"));
    await token.waitForDeployment();
    await token.transfer(staker.address, ethers.parseEther("100000"));

    const AgentStaking = await ethers.getContractFactory("AgentStaking");
    staking = await AgentStaking.deploy(await token.getAddress(), ethers.ZeroAddress);
    await staking.waitForDeployment();

    await staking.addSupportedAgent(agent.address, 0);
    await staking.setMaxStakesPerUser(2);
    await staking.setMaxStakesPerDay(100);
    await staking.setStakeCooldown(0);
    await token.connect(staker).approve(await staking.getAddress(), ethers.MaxUint256);
  });

  async function stake(amount = AMOUNT) {
    const tx = await staking.connect(staker).stakeOnAgent(agent.address, amount, LOCK, false);
    await tx.wait();
    return (await staking.stakeCounter()) - 1n;
  }

  async function warp(seconds) {
    await ethers.provider.send("evm_increaseTime", [seconds]);
    await ethers.provider.send("evm_mine");
  }

  it("completed unbond releases the open-stake slot", async function () {
    const id1 = await stake();
    const id2 = await stake();
    expect(await staking.userStakeCount(staker.address)).to.equal(2);

    // Cap reached while both stakes are open.
    await expect(stake()).to.be.revertedWithCustomError(staking, "MaxStakesPerUserExceeded");

    // Fully exit stake 1: lock end -> unbond -> unbondingPeriod -> complete.
    await warp(LOCK + 1);
    await staking.connect(staker).unbondStake(id1);
    await warp(7 * 24 * 60 * 60 + 1);
    await staking.connect(staker).completeUnbonding(id1);

    expect(await staking.userStakeCount(staker.address)).to.equal(1);

    // The freed slot accepts a new stake; a second settle cannot
    // double-decrement (status-gated).
    await stake();
    await expect(staking.connect(staker).completeUnbonding(id1)).to.be.revertedWithCustomError(staking, "StakeNotUnbonding");
    expect(await staking.userStakeCount(staker.address)).to.equal(2);
  });

  it("slashed-stake withdrawal releases the open-stake slot", async function () {
    await staking.setMaxStakesPerUser(1);
    const id1 = await stake();
    expect(await staking.userStakeCount(staker.address)).to.equal(1);
    await expect(stake()).to.be.revertedWithCustomError(staking, "MaxStakesPerUserExceeded");

    await staking.slashStake(id1, 10, "manual");
    await warp(7 * 24 * 60 * 60 + 1);
    await staking.connect(staker).withdrawSlashedStake(id1);

    expect(await staking.userStakeCount(staker.address)).to.equal(0);
    await stake(); // cap=1 slot free again
    expect(await staking.userStakeCount(staker.address)).to.equal(1);
  });

  it("open stakes still count against the cap until settled", async function () {
    await staking.setMaxStakesPerUser(1);
    const id1 = await stake();
    await warp(LOCK + 1);
    await staking.connect(staker).unbondStake(id1);
    // UNBONDING is still open: the slot stays consumed.
    await expect(stake()).to.be.revertedWithCustomError(staking, "MaxStakesPerUserExceeded");
    expect(await staking.userStakeCount(staker.address)).to.equal(1);
  });
});
