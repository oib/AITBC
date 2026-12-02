// #3543: reportMaliciousAgent paid the 5% reporter bounty to msg.sender -- an
// authorized oracle, the same role that writes averageAccuracy. One oracle
// could push an agent below the accuracy floor, report it, and collect a
// share of every staker's slash. The reporter share now goes to the owner.

import { expect } from "chai";
import { network } from "hardhat";
const { ethers } = await network.getOrCreate();

describe("AgentStaking oracle self-bounty (#3543)", function () {
  let token, staking, owner, agent, staker, oracle, otherOracle;
  const STAKE = ethers.parseEther("1000");
  const LOCK = 30 * 24 * 60 * 60;
  const SLASH_PCT = 10n; // defaultSlashingPercentage

  beforeEach(async function () {
    [owner, agent, staker, oracle, otherOracle] = await ethers.getSigners();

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
    await staking.addOracle(otherOracle.address);
  });

  async function slashableAgent(accuracy = 30) {
    for (let i = 0; i < 3; i++) {
      await staking.connect(staker).stakeOnAgent(agent.address, STAKE, LOCK, false);
    }
    await staking.connect(oracle).updateAgentPerformance(agent.address, accuracy, false);
  }

  const slashedTotal = () => (STAKE * SLASH_PCT) / 100n * 3n;
  const bounty = async () =>
    (slashedTotal() * (await staking.slashReporterReward())) / 10000n;

  it("pays the reporting oracle nothing and the owner the full slashed total", async function () {
    await slashableAgent();
    const oracleBefore = await token.balanceOf(oracle.address);
    const ownerBefore = await token.balanceOf(owner.address);

    await staking.connect(oracle).reportMaliciousAgent(agent.address, "bad output");

    expect(await token.balanceOf(oracle.address)).to.equal(oracleBefore);
    // #3532: at report time the owner gets only the redirected reward
    // advance; the confiscated shares sit in per-stake escrow.
    expect((await token.balanceOf(owner.address)) - ownerBefore).to.equal(await bounty());

    // Once the appeal window closes the owner collects each stake's
    // escrowed proceeds -- the reward advance is recovered via
    // slashRewardDebt, so owner total across report + collects still
    // equals the full slashed total.
    await ethers.provider.send("evm_increaseTime", [Number(await staking.appealWindow()) + 1]);
    for (let i = 0; i < 3; i++) {
      const stakeId = await staking.agentStakes(agent.address, i);
      await staking.collectSlashProceeds(stakeId);
    }
    expect((await token.balanceOf(owner.address)) - ownerBefore).to.equal(slashedTotal());
  });

  it("does not pay a second oracle the bounty either", async function () {
    // The redirect is to owner(), not to "any oracle except the writer" -- a
    // different authorized oracle reporting the same agent must not profit.
    await slashableAgent();
    const otherBefore = await token.balanceOf(otherOracle.address);

    await staking.connect(otherOracle).reportMaliciousAgent(agent.address, "bad output");

    expect(await token.balanceOf(otherOracle.address)).to.equal(otherBefore);
  });

  it("keeps the redirected bounty observable in the event", async function () {
    await slashableAgent();

    await expect(
      staking.connect(oracle).reportMaliciousAgent(agent.address, "bad output"),
    )
      .to.emit(staking, "MaliciousAgentReported")
      .withArgs(agent.address, oracle.address, await bounty());
  });

  it("moves nothing when the report slashes nothing", async function () {
    // Agent above the accuracy floor: the report is a no-op, nobody is paid.
    for (let i = 0; i < 1; i++) {
      await staking.connect(staker).stakeOnAgent(agent.address, STAKE, LOCK, false);
    }
    await staking.connect(oracle).updateAgentPerformance(agent.address, 90, true);
    const oracleBefore = await token.balanceOf(oracle.address);
    const ownerBefore = await token.balanceOf(owner.address);

    await staking.connect(oracle).reportMaliciousAgent(agent.address, "looks fine");

    expect(await token.balanceOf(oracle.address)).to.equal(oracleBefore);
    expect(await token.balanceOf(owner.address)).to.equal(ownerBefore);
  });
});
