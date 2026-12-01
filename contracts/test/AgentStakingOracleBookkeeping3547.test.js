import { expect } from "chai";
import { network } from "hardhat";
const { ethers } = await network.getOrCreate();

// #3547 AUDIT-CT-STAKE-ORACLE-BOOKKEEPING-DRIFT-1: oracle bookkeeping drift.
// Unfixed: auto-removal leaves oracleCount/oracleList stale and emits no
// OracleRemoved; removeOracle never swap-pops oracleList so re-adding
// duplicates the address; rotateOracle leaves oracleList stale; and
// removeOracle+addOracle bypasses oracleRotationPeriod.
describe("AgentStaking oracle bookkeeping (#3547)", function () {
  let staking, token;
  let owner, o1, o2, o3;

  beforeEach(async function () {
    [owner, o1, o2, o3] = await ethers.getSigners();

    const AIToken = await ethers.getContractFactory("AIToken");
    token = await AIToken.deploy(ethers.parseEther("1000000"));
    await token.waitForDeployment();

    const AgentStaking = await ethers.getContractFactory("AgentStaking");
    staking = await AgentStaking.deploy(await token.getAddress(), ethers.ZeroAddress);
    await staking.waitForDeployment();

    await staking.addOracle(o1.address);
  });

  async function oracleListEntries() {
    const count = Number(await staking.oracleCount());
    const entries = [];
    for (let i = 0; i < count + 2; i++) {
      try {
        entries.push(await staking.oracleList(i));
      } catch {
        break;
      }
    }
    return entries;
  }

  it("auto-removal keeps count/list in sync and emits OracleRemoved", async function () {
    await staking.addOracle(o2.address);
    expect(await staking.oracleCount()).to.equal(2);

    // 10 owner-filed disputes with zero successes -> reputation 0 < 50.
    for (let i = 0; i < 10; i++) {
      await staking.reportDisputedOracle(o2.address, `disp-${i}`);
    }

    expect(await staking.authorizedOracles(o2.address)).to.be.false;
    expect(await staking.oracleCount()).to.equal(1);
    const list = await oracleListEntries();
    expect(list).to.deep.equal([o1.address]);
    // removeOracle must still see a consistent state: o2 already gone,
    // o1 still removable with correct bookkeeping.
    await expect(staking.removeOracle(o1.address)).to.emit(staking, "OracleRemoved");
    expect(await staking.oracleCount()).to.equal(0);
  });

  it("removeOracle swap-pops oracleList; re-add after cooldown has no duplicate", async function () {
    await staking.addOracle(o2.address);
    await staking.removeOracle(o2.address);

    expect(await staking.oracleCount()).to.equal(1);
    expect(await oracleListEntries()).to.deep.equal([o1.address]);

    // Re-add is a membership change: blocked inside the rotation period,
    // allowed after it — and must not duplicate the list entry.
    await expect(staking.addOracle(o2.address)).to.be.revertedWithCustomError(staking, "RotationTooSoon");
    await ethers.provider.send("evm_increaseTime", [31 * 24 * 60 * 60]);
    await ethers.provider.send("evm_mine");
    await staking.addOracle(o2.address);

    expect(await staking.oracleCount()).to.equal(2);
    const list = await oracleListEntries();
    expect(list.length).to.equal(2);
    expect(new Set(list.map((a) => a.toLowerCase())).size).to.equal(2);
    expect(list).to.include(o2.address);
  });

  it("removeOracle+addOracle cannot bypass the rotation period", async function () {
    await staking.addOracle(o2.address);
    await staking.removeOracle(o1.address); // stamps lastOracleRotation

    await expect(staking.addOracle(o3.address)).to.be.revertedWithCustomError(staking, "RotationTooSoon");
    await expect(
      staking.rotateOracle(o2.address, o3.address)
    ).to.be.revertedWithCustomError(staking, "RotationTooSoon");

    await ethers.provider.send("evm_increaseTime", [31 * 24 * 60 * 60]);
    await ethers.provider.send("evm_mine");
    await staking.addOracle(o3.address);
    expect(await staking.authorizedOracles(o3.address)).to.be.true;
  });

  it("rotateOracle keeps oracleList/oracleCount in sync", async function () {
    await staking.addOracle(o2.address);
    // Fresh deploy: lastOracleRotation == 0 so the first rotate passes.
    await expect(staking.rotateOracle(o1.address, o3.address)).to.emit(staking, "OracleRotated");

    expect(await staking.authorizedOracles(o1.address)).to.be.false;
    expect(await staking.authorizedOracles(o3.address)).to.be.true;
    expect(await staking.oracleCount()).to.equal(2);
    const list = await oracleListEntries();
    expect(list.length).to.equal(2);
    expect(list).to.not.include(o1.address);
    expect(list).to.include(o3.address);
    expect(list).to.include(o2.address);
  });

  it("bootstrap adds are unaffected before any membership change", async function () {
    // lastOracleRotation == 0 -> adds always allowed on a fresh set.
    await staking.addOracle(o2.address);
    await staking.addOracle(o3.address);
    expect(await staking.oracleCount()).to.equal(3);
    const list = await oracleListEntries();
    expect(new Set(list.map((a) => a.toLowerCase())).size).to.equal(3);
  });
});
