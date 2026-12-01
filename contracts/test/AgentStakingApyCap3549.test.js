import { expect } from "chai";
import { network } from "hardhat";
const { ethers } = await network.getOrCreate();

// #3549 AUDIT-CT-STAKE-APY-GAPS-ADDTOSTAKE-CAP-BYPASS-1:
//  - unlisted lock periods (e.g. 31/45 days) staked at 0 APY
//  - addToStake grew a stake past maxStakeAmount and backdated accrual
//  - calculateRewards advertised never-paid stake rewards
describe("AgentStaking APY/cap bookkeeping (#3549)", function () {
  let staking, token;
  let owner, staker, agent;
  const LOCK = 30 * 24 * 60 * 60;
  const DAY = 24 * 60 * 60;
  let minStake, maxStake;

  beforeEach(async function () {
    [owner, staker, agent] = await ethers.getSigners();

    const AIToken = await ethers.getContractFactory("AIToken");
    token = await AIToken.deploy(ethers.parseEther("10000000"));
    await token.waitForDeployment();
    await token.transfer(staker.address, ethers.parseEther("2000000"));

    const AgentStaking = await ethers.getContractFactory("AgentStaking");
    staking = await AgentStaking.deploy(await token.getAddress(), ethers.ZeroAddress);
    await staking.waitForDeployment();

    await staking.addSupportedAgent(agent.address, 0);
    await staking.setStakeCooldown(0);
    await staking.setMaxStakesPerDay(100);
    await token.connect(staker).approve(await staking.getAddress(), ethers.MaxUint256);

    minStake = await staking.minStakeAmount();
    maxStake = await staking.maxStakeAmount();
  });

  async function stake(amount, lock = LOCK) {
    const tx = await staking.connect(staker).stakeOnAgent(agent.address, amount, lock, false);
    await tx.wait();
    return (await staking.stakeCounter()) - 1n;
  }

  async function warp(seconds) {
    await ethers.provider.send("evm_increaseTime", [seconds]);
    await ethers.provider.send("evm_mine");
  }

  it("rejects in-range lock periods with no APY multiplier", async function () {
    for (const days of [31n, 45n, 364n]) {
      await expect(
        staking.connect(staker).stakeOnAgent(agent.address, minStake, days * BigInt(DAY), false)
      ).to.be.revertedWith("Unsupported lock period");
    }
    // Listed tiers still work.
    for (const days of [30n, 90n, 180n, 365n]) {
      await staking.connect(staker).stakeOnAgent(agent.address, minStake, days * BigInt(DAY), false);
    }
  });

  it("addToStake cannot grow a stake past maxStakeAmount", async function () {
    const id = await stake(maxStake);
    // Increment alone is valid ([min,max]) but the total exceeds the cap.
    await expect(
      staking.connect(staker).addToStake(id, minStake)
    ).to.be.revertedWith("Invalid stake amount");

    // Boundary: total == maxStakeAmount is allowed.
    const id2 = await stake(maxStake - minStake);
    await staking.connect(staker).addToStake(id2, minStake);
    const s = await staking.getStake(id2);
    expect(s[2]).to.equal(maxStake);
  });

  it("addToStake checkpoints rewards on the old amount (no backdating)", async function () {
    const id = await stake(minStake); // 100 AIT
    await warp(10 * DAY);

    // Top up to 1000 AIT. Fixed code accrues the 10-day window on 100 AIT
    // and restarts the clock; unfixed code accrues it later on 1000 AIT.
    await staking.connect(staker).addToStake(id, ethers.parseEther("900"));
    await warp(DAY);

    const accrued = await staking.calculateAccruedRewards(id);
    const stakeInfo = await staking.getStake(id);
    const apy = stakeInfo[8]; // currentAPY in bp
    const yearlyOnNew = (ethers.parseEther("1000") * apy) / 10000n;
    // Bound covers the checkpointed accrual (~10d on 100 AIT ~= 1d on
    // 1000 AIT) plus the 1-day post-topup window with rounding margin.
    // Unfixed code accrues ~11 days on the full 1000 AIT instead.
    const bound = (yearlyOnNew * 3n * BigInt(DAY)) / (365n * BigInt(DAY));
    expect(accrued).to.be.lte(bound);
  });

  it("unpaid stake rewards view is renamed, not implied-claimable", async function () {
    expect(staking.calculateAccruedRewards).to.be.a("function");
    expect(staking.calculateRewards).to.be.undefined;
  });
});
