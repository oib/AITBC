// #3546: three metrics drifts in AgentStaking. stakerCount was capped at 1
// (set on first stake, cleared at zero totalStaked) instead of counting
// distinct stakers; _updateAgentMetrics recomputed the tier on every stake
// flow, overwriting the owner-assigned initial tier with BRONZE so the first
// staker kept the initial-tier APY while later stakers got BRONZE; and
// tierScore stored the bucket floor instead of the computed score.

import { expect } from "chai";
import { network } from "hardhat";
const { ethers } = await network.getOrCreate();

const DAY = 24 * 60 * 60;
const LOCK = 30 * DAY;
const TIER = { BRONZE: 0, SILVER: 1, GOLD: 2, PLATINUM: 3, DIAMOND: 4 };

describe("AgentStaking metrics drift (#3546)", function () {
  let token, staking, owner, agent, stakerA, stakerB, oracle;
  const STAKE = ethers.parseEther("1000");

  beforeEach(async function () {
    [owner, agent, stakerA, stakerB, oracle] = await ethers.getSigners();

    const Token = await ethers.getContractFactory("AIToken");
    token = await Token.deploy(ethers.parseEther("10000000"));
    await token.waitForDeployment();

    const Staking = await ethers.getContractFactory("AgentStaking");
    staking = await Staking.deploy(await token.getAddress(), owner.address);
    await staking.waitForDeployment();

    for (const s of [stakerA, stakerB]) {
      await token.transfer(s.address, ethers.parseEther("1000000"));
      await token.connect(s).approve(await staking.getAddress(), ethers.parseEther("1000000"));
    }

    await staking.setStakeCooldown(0);
    await staking.setMaxStakesPerDay(100);
    await staking.setMaxStakesPerUser(500);
  });

  it("counts distinct stakers and decrements when one fully exits", async function () {
    await staking.addSupportedAgent(agent.address, TIER.BRONZE);
    await staking.connect(stakerA).stakeOnAgent(agent.address, STAKE, LOCK, false);
    await staking.connect(stakerA).stakeOnAgent(agent.address, STAKE, LOCK, false);

    let m = await staking.getAgentMetrics(agent.address);
    expect(m.stakerCount).to.equal(1); // same staker twice is still one

    await staking.connect(stakerB).stakeOnAgent(agent.address, STAKE, LOCK, false);
    m = await staking.getAgentMetrics(agent.address);
    expect(m.stakerCount).to.equal(2); // unfixed capped this at 1

    // stakerB rides out lock + unbonding and completes the exit.
    await ethers.provider.send("evm_increaseTime", [LOCK + 1]);
    await ethers.provider.send("evm_mine");
    await staking.connect(stakerB).unbondStake(2); // stake ids: A=0, A=1, B=2
    await ethers.provider.send("evm_increaseTime", [8 * DAY]);
    await ethers.provider.send("evm_mine");
    await staking.connect(stakerB).completeUnbonding(2);

    m = await staking.getAgentMetrics(agent.address);
    expect(m.stakerCount).to.equal(1);
  });

  it("keeps the owner-assigned tier across stake flows for every staker", async function () {
    await staking.addSupportedAgent(agent.address, TIER.GOLD);

    await staking.connect(stakerA).stakeOnAgent(agent.address, STAKE, LOCK, false);
    await staking.connect(stakerB).stakeOnAgent(agent.address, STAKE, LOCK, false);

    const m = await staking.getAgentMetrics(agent.address);
    expect(m.currentTier).to.equal(TIER.GOLD); // unfixed recomputed to BRONZE

    const stakeB = await staking.getStake(1);
    expect(stakeB.agentTier).to.equal(TIER.GOLD); // unfixed: BRONZE for later stakers
  });

  it("stores the computed score in tierScore, not the bucket floor", async function () {
    await staking.addSupportedAgent(agent.address, TIER.BRONZE);
    await staking.connect(stakerA).stakeOnAgent(agent.address, STAKE, LOCK, false);
    await staking.addOracle(oracle.address);

    // accuracy 80, success -> score = 80*0.5 + 100*0.5 = 90 -> PLATINUM.
    // Unfixed left tierScore at the BRONZE floor (60) written by the stake flow.
    await staking.connect(oracle).updateAgentPerformance(agent.address, 80, true);

    const m = await staking.getAgentMetrics(agent.address);
    expect(m.currentTier).to.equal(TIER.PLATINUM);
    expect(m.tierScore).to.equal(90);
  });
});
