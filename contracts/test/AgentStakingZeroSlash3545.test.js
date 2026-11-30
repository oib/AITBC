// #3545: two zero-percent holes. slashStake accepted 0%, flipping a stake to
// SLASHED while taking nothing -- the staker then exited via
// withdrawSlashedStake after 7 days, bypassing the lock and exit penalty.
// And setSlashingConditions stored 0%, which the readers' ">0 ? custom :
// default" fallback silently turned into the 10% default, so disabling
// slashing was impossible. 0 is now a real configuration (sentinel
// type(uint256).max in storage) and manual slashes require a nonzero pct.

import { expect } from "chai";
import { network } from "hardhat";
const { ethers } = await network.getOrCreate();

const DAY = 24 * 60 * 60;

describe("AgentStaking zero-percent slash (#3545)", function () {
  let token, staking, owner, agent, staker, oracle;
  const STAKE = ethers.parseEther("1000");
  const LOCK = 30 * DAY;

  beforeEach(async function () {
    [owner, agent, staker, oracle] = await ethers.getSigners();

    const Token = await ethers.getContractFactory("AIToken");
    token = await Token.deploy(ethers.parseEther("10000000"));
    await token.waitForDeployment();

    const Staking = await ethers.getContractFactory("AgentStaking");
    staking = await Staking.deploy(await token.getAddress(), owner.address);
    await staking.waitForDeployment();

    await token.transfer(staker.address, ethers.parseEther("1000000"));
    await token.connect(staker).approve(await staking.getAddress(), ethers.parseEther("1000000"));

    await staking.setStakeCooldown(0);
    await staking.setMaxStakesPerDay(100);
    await staking.setMaxStakesPerUser(500);

    await staking.addSupportedAgent(agent.address, 0);
    await staking.addOracle(oracle.address);
  });

  async function stakeOne() {
    await staking.connect(staker).stakeOnAgent(agent.address, STAKE, LOCK, false);
    return staking.stakes(0);
  }

  it("rejects a 0% manual slash instead of flipping the stake to SLASHED", async function () {
    await stakeOne();

    await expect(staking.slashStake(0, 0, "free exit")).to.be.revertedWith(
      "Invalid percentage",
    );

    const stake = await staking.stakes(0);
    expect(stake.status).to.equal(0); // still ACTIVE -- no free SLASHED exit
    expect(stake.amount).to.equal(STAKE);
  });

  it("honours a configured 0% on the checkAndSlashAgent path (no slash at all)", async function () {
    await stakeOne();
    // Owner disables slashing for this agent: minAccuracy 50 would trigger on
    // the 30% record below, but the 0% percentage must win over the 10%
    // default -- unfixed code slashed 10% here.
    await staking.setSlashingConditions(agent.address, 50, 5, 0);
    await staking.connect(oracle).updateAgentPerformance(agent.address, 30, false);

    const ownerBefore = await token.balanceOf(owner.address);
    await staking.checkAndSlashAgent(agent.address);

    const stake = await staking.stakes(0);
    expect(stake.status).to.equal(0); // ACTIVE -- disabled means disabled
    expect(stake.amount).to.equal(STAKE);
    expect(await token.balanceOf(owner.address)).to.equal(ownerBefore);
  });

  it("honours a configured 0% on the reportMaliciousAgent path", async function () {
    await stakeOne();
    await staking.setSlashingConditions(agent.address, 50, 5, 0);
    await staking.connect(oracle).updateAgentPerformance(agent.address, 30, false);

    const oracleBefore = await token.balanceOf(oracle.address);
    await staking.connect(oracle).reportMaliciousAgent(agent.address, "bad output");

    const stake = await staking.stakes(0);
    expect(stake.status).to.equal(0);
    expect(stake.amount).to.equal(STAKE);
    expect(await token.balanceOf(oracle.address)).to.equal(oracleBefore);
  });

  it("still slashes at a configured nonzero percentage", async function () {
    await stakeOne();
    await staking.setSlashingConditions(agent.address, 50, 5, 25);
    await staking.connect(oracle).updateAgentPerformance(agent.address, 30, false);

    await staking.checkAndSlashAgent(agent.address);

    const stake = await staking.stakes(0);
    expect(stake.status).to.equal(3); // SLASHED
    expect(stake.amount).to.equal(STAKE - (STAKE * 25n) / 100n);
  });

  it("still applies the 10% default when no conditions are configured", async function () {
    await stakeOne();
    await staking.connect(oracle).updateAgentPerformance(agent.address, 30, false);

    await staking.checkAndSlashAgent(agent.address);

    const stake = await staking.stakes(0);
    expect(stake.status).to.equal(3);
    expect(stake.amount).to.equal(STAKE - (STAKE * 10n) / 100n);
  });
});
