// #3544: an UNBONDING stake was skipped by every slash path while keeping its
// pool shares, so a staker past its lock could front-run a report with
// unbondStake and escape the slash at full value. Slash paths now reduce the
// amount and keep the UNBONDING status, so completeUnbonding pays the
// reduced remainder on the normal schedule.

import { expect } from "chai";
import { network } from "hardhat";
const { ethers } = await network.getOrCreate();

const DAY = 24 * 60 * 60;

describe("AgentStaking unbonding slash escape (#3544)", function () {
  let token, staking, owner, agent, staker, oracle;
  const STAKE = ethers.parseEther("1000");
  const LOCK = 30 * DAY;
  const SLASH_PCT = 10n; // defaultSlashingPercentage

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

  async function warp(seconds) {
    await ethers.provider.send("evm_increaseTime", [seconds]);
    await ethers.provider.send("evm_mine");
  }

  // Stake, ride out the lock, and unbond -- the front-run the issue describes.
  async function unbondedStake() {
    await staking.connect(staker).stakeOnAgent(agent.address, STAKE, LOCK, false);
    await warp(LOCK + 1);
    await staking.connect(staker).unbondStake(0);
    return staking.stakes(0);
  }

  it("slashes an UNBONDING stake on the batch path and pays the reduced remainder", async function () {
    const before = await unbondedStake();
    expect(before.status).to.equal(1); // UNBONDING

    // Make the agent slashable: low accuracy on record.
    await staking.connect(oracle).updateAgentPerformance(agent.address, 30, false);
    await staking.checkAndSlashAgent(agent.address);

    const mid = await staking.stakes(0);
    expect(mid.status).to.equal(1); // still UNBONDING -- exit path unchanged
    expect(mid.amount).to.equal(STAKE - (STAKE * SLASH_PCT) / 100n);

    // completeUnbonding pays stake.amount -- the reduced figure, not 100%.
    await warp(8 * DAY);
    const stakerBefore = await token.balanceOf(staker.address);
    await staking.connect(staker).completeUnbonding(0);
    expect((await token.balanceOf(staker.address)) - stakerBefore).to.equal(
      STAKE - (STAKE * SLASH_PCT) / 100n,
    );
  });

  it("slashes an UNBONDING stake via reportMaliciousAgent", async function () {
    await unbondedStake();
    await staking.connect(oracle).updateAgentPerformance(agent.address, 30, false);

    await staking.connect(oracle).reportMaliciousAgent(agent.address, "bad output");

    const mid = await staking.stakes(0);
    expect(mid.status).to.equal(1);
    expect(mid.amount).to.equal(STAKE - (STAKE * SLASH_PCT) / 100n);
  });

  it("slashes an UNBONDING stake via manual slashStake", async function () {
    await unbondedStake();

    await staking.slashStake(0, 25, "manual");

    const mid = await staking.stakes(0);
    expect(mid.status).to.equal(1);
    expect(mid.amount).to.equal(STAKE - (STAKE * 25n) / 100n);
  });

  it("still refuses to slash a COMPLETED stake", async function () {
    await staking.connect(staker).stakeOnAgent(agent.address, STAKE, LOCK, false);
    await warp(LOCK + 1);
    await staking.connect(staker).unbondStake(0);
    await warp(8 * DAY);
    await staking.connect(staker).completeUnbonding(0);

    await expect(staking.slashStake(0, 10, "too late")).to.be.revertedWithCustomError(
      staking,
      "StakeNotSlashable",
    );
  });
});
