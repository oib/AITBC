import { expect } from "chai";
import { network } from "hardhat";
const { ethers } = await network.getOrCreate();

// EIP-712 domain for oracle performance signatures (#1472). Must match the
// EIP712("AgentStaking", "1") initializer in AgentStaking.sol.
async function signPerformanceUpdate(
  oracleSigner,
  staking,
  agentWallet,
  accuracy,
  successful,
  timestamp,
  nonce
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
    agentWallet,
    accuracy,
    successful,
    timestamp,
    nonce,
  });
}

describe("AgentStaking Security Tests", function () {
  let agentStaking;
  let paymentToken;
  let owner, oracle, staker, agentWallet, attacker;

  beforeEach(async function () {
    [owner, oracle, staker, agentWallet, attacker] = await ethers.getSigners();

    // Deploy mock AIToken
    const AIToken = await ethers.getContractFactory("AIToken");
    paymentToken = await AIToken.deploy(ethers.parseEther("1000000"));
    await paymentToken.waitForDeployment();

    // Transfer tokens to staker
    await paymentToken.transfer(staker.address, ethers.parseEther("10000"));
    await paymentToken.transfer(attacker.address, ethers.parseEther("10000"));

    // Deploy AgentStaking
    const AgentStaking = await ethers.getContractFactory("AgentStaking");
    agentStaking = await AgentStaking.deploy(
      await paymentToken.getAddress(),
      ethers.ZeroAddress // PerformanceVerifier (not needed for these tests)
    );
    await agentStaking.waitForDeployment();

    // Add supported agent
    await agentStaking.addSupportedAgent(
      agentWallet.address,
      2 // SILVER tier
    );

    // Add oracle
    await agentStaking.addOracle(oracle.address);
  });

  describe("SC-H-01: Slashing Mechanism", function () {
    beforeEach(async function () {
      // Stake tokens
      await paymentToken.connect(staker).approve(
        await agentStaking.getAddress(),
        ethers.parseEther("1000")
      );

      await agentStaking.connect(staker).stakeOnAgent(
        agentWallet.address,
        ethers.parseEther("1000"),
        30 * 24 * 60 * 60,
        false
      );
    });

    it("should allow owner to manually slash a stake", async function () {
      const stakeId = 0;
      const slashingPercentage = 10;

      await expect(
        agentStaking.slashStake(
          stakeId,
          slashingPercentage,
          "Manual slash for testing"
        )
      ).to.emit(agentStaking, "StakeSlashed");

      const stake = await agentStaking.stakes(stakeId);
      expect(stake.status).to.equal(3); // SLASHED
      expect(stake.amount).to.equal(ethers.parseEther("900")); // 1000 - 10%
    });

    it("should not allow non-owner to slash", async function () {
      const stakeId = 0;
      const slashingPercentage = 10;

      await expect(
        agentStaking.connect(attacker).slashStake(
          stakeId,
          slashingPercentage,
          "Unauthorized slash"
        )
      ).to.be.revertedWith("Ownable: caller is not the owner");
    });

    it("should slash an unbonding stake without changing its status", async function () {
      // #3544: UNBONDING stakes stay slashable -- a staker past its lock used
      // to escape every slash path by calling unbondStake first. The amount
      // is reduced but the status stays UNBONDING so completeUnbonding pays
      // the remainder on the normal schedule.
      const stakeId = 0;

      // Fast forward past lock period (30 days)
      await ethers.provider.send("evm_increaseTime", [30 * 24 * 60 * 60 + 1]);
      await ethers.provider.send("evm_mine");

      await agentStaking.connect(staker).unbondStake(stakeId);

      await agentStaking.slashStake(stakeId, 10, "Test");

      const stake = await agentStaking.stakes(stakeId);
      expect(stake.status).to.equal(1); // UNBONDING
      expect(stake.amount).to.equal(ethers.parseEther("900")); // 1000 - 10%
    });

    it("should not allow slashing completed stakes", async function () {
      const stakeId = 0;

      await ethers.provider.send("evm_increaseTime", [30 * 24 * 60 * 60 + 1]);
      await ethers.provider.send("evm_mine");
      await agentStaking.connect(staker).unbondStake(stakeId);
      await ethers.provider.send("evm_increaseTime", [7 * 24 * 60 * 60 + 1]);
      await ethers.provider.send("evm_mine");
      await agentStaking.connect(staker).completeUnbonding(stakeId);

      await expect(
        agentStaking.slashStake(
          stakeId,
          10,
          "Test"
        )
      ).to.be.revertedWithCustomError(agentStaking, "StakeNotSlashable");
    });

    it("should not allow invalid slashing percentage", async function () {
      const stakeId = 0;

      await expect(
        agentStaking.slashStake(
          stakeId,
          101, // > 100%
          "Test"
        )
      ).to.be.revertedWithCustomError(agentStaking, "InvalidPercentage");
    });

    it("should automatically slash agent based on low accuracy", async function () {
      // Set low accuracy metrics (as oracle)
      await agentStaking.connect(oracle).updateAgentPerformance(
        agentWallet.address,
        30, // 30% accuracy (below default 50%)
        false
      );

      await expect(
        agentStaking.checkAndSlashAgent(agentWallet.address)
      ).to.emit(agentStaking, "StakeSlashed");
    });

    it("should automatically slash agent based on missed jobs", async function () {
      // Set metrics with many missed jobs (as oracle) with delays
      await agentStaking.connect(oracle).updateAgentPerformance(
        agentWallet.address,
        70,
        false
      );
      await ethers.provider.send("evm_increaseTime", [60 * 60 + 1]);
      await ethers.provider.send("evm_mine");

      await agentStaking.connect(oracle).updateAgentPerformance(
        agentWallet.address,
        70,
        false
      );
      await ethers.provider.send("evm_increaseTime", [60 * 60 + 1]);
      await ethers.provider.send("evm_mine");

      await agentStaking.connect(oracle).updateAgentPerformance(
        agentWallet.address,
        70,
        false
      );
      await ethers.provider.send("evm_increaseTime", [60 * 60 + 1]);
      await ethers.provider.send("evm_mine");

      await agentStaking.connect(oracle).updateAgentPerformance(
        agentWallet.address,
        70,
        false
      );
      await ethers.provider.send("evm_increaseTime", [60 * 60 + 1]);
      await ethers.provider.send("evm_mine");

      await agentStaking.connect(oracle).updateAgentPerformance(
        agentWallet.address,
        70,
        false
      );
      await ethers.provider.send("evm_increaseTime", [60 * 60 + 1]);
      await ethers.provider.send("evm_mine");

      await agentStaking.connect(oracle).updateAgentPerformance(
        agentWallet.address,
        70,
        false
      );

      await expect(
        agentStaking.checkAndSlashAgent(agentWallet.address)
      ).to.emit(agentStaking, "StakeSlashed");
    });

    it("should allow filing an appeal for slashed stake", async function () {
      const stakeId = 0;

      // Slash the stake
      await agentStaking.slashStake(stakeId, 10, "Test");

      await expect(
        agentStaking.connect(staker).appealSlashing(
          stakeId,
          "Appeal reason"
        )
      ).to.emit(agentStaking, "SlashAppealFiled");
    });

    it("should not allow appeal from non-staker", async function () {
      const stakeId = 0;

      await agentStaking.slashStake(stakeId, 10, "Test");

      await expect(
        agentStaking.connect(attacker).appealSlashing(
          stakeId,
          "Appeal reason"
        )
      ).to.be.revertedWithCustomError(agentStaking, "NotStakeOwner");
    });

    it("should not allow appeal after window expires", async function () {
      const stakeId = 0;

      await agentStaking.slashStake(stakeId, 10, "Test");

      // Fast forward past appeal window (3 days) measured from the SLASH.
      await ethers.provider.send("evm_increaseTime", [3 * 24 * 60 * 60 + 1]);
      await ethers.provider.send("evm_mine");

      await expect(
        agentStaking.connect(staker).appealSlashing(
          stakeId,
          "Appeal reason"
        )
      ).to.be.revertedWithCustomError(agentStaking, "AppealWindowExpired");
    });

    it("should allow appeal on a stake older than the window at slash time", async function () {
      // #1461 regression: the window used to be measured from lastRewardTime
      // (stake creation), so any stake older than appealWindow could never be
      // appealed. It is now measured from slashedAt.
      const stakeId = 0;

      // Stake is 10 days old -- already past the 3-day appeal window -- but
      // still ACTIVE (30-day lock), so it can be slashed.
      await ethers.provider.send("evm_increaseTime", [10 * 24 * 60 * 60]);
      await ethers.provider.send("evm_mine");

      await agentStaking.slashStake(stakeId, 10, "Test");

      // Under the old code this reverted "Appeal window expired" because
      // block.timestamp - lastRewardTime was already ~10 days.
      await expect(
        agentStaking.connect(staker).appealSlashing(
          stakeId,
          "Appeal reason"
        )
      ).to.emit(agentStaking, "SlashAppealFiled");
    });

    it("should allow owner to approve appeal", async function () {
      const stakeId = 0;

      await agentStaking.slashStake(stakeId, 10, "Test");
      await agentStaking.connect(staker).appealSlashing(stakeId, "Appeal reason");

      await expect(
        agentStaking.resolveSlashAppeal(stakeId, true)
      ).to.emit(agentStaking, "SlashAppealApproved");

      // #3532 R1: approval refunds the escrowed share but does not
      // resurrect the position -- the stake stays SLASHED.
      const stake = await agentStaking.stakes(stakeId);
      expect(stake.status).to.equal(3); // SLASHED
    });

    it("should allow owner to reject appeal", async function () {
      const stakeId = 0;

      await agentStaking.slashStake(stakeId, 10, "Test");
      await agentStaking.connect(staker).appealSlashing(stakeId, "Appeal reason");

      await expect(
        agentStaking.resolveSlashAppeal(stakeId, false)
      ).to.emit(agentStaking, "SlashAppealRejected");
    });

    it("should allow reporting malicious agent; proceeds go to the owner", async function () {
      // Set low accuracy (as oracle)
      await agentStaking.connect(oracle).updateAgentPerformance(
        agentWallet.address,
        30,
        false
      );

      // #3543: only authorized oracles may report, but the slashed proceeds --
      // including the share that would have been the reporter bounty -- go to
      // the owner. The reporter is the same role that writes averageAccuracy,
      // so paying it the bounty let one oracle manufacture the report it
      // then collected on.
      const oracleBalanceBefore = await paymentToken.balanceOf(oracle.address);
      const ownerBalanceBefore = await paymentToken.balanceOf(owner.address);

      await expect(
        agentStaking.connect(oracle).reportMaliciousAgent(
          agentWallet.address,
          "Evidence of malicious behavior"
        )
      ).to.emit(agentStaking, "MaliciousAgentReported");

      expect(await paymentToken.balanceOf(oracle.address)).to.equal(oracleBalanceBefore);
      expect(await paymentToken.balanceOf(owner.address)).to.be.gt(ownerBalanceBefore);
    });

    it("should not allow a non-oracle to report a malicious agent", async function () {
      await agentStaking.connect(oracle).updateAgentPerformance(
        agentWallet.address,
        30,
        false
      );

      await expect(
        agentStaking.connect(attacker).reportMaliciousAgent(
          agentWallet.address,
          "Evidence of malicious behavior"
        )
      ).to.be.revertedWithCustomError(agentStaking, "NotAuthorizedOracle");
    });

    it("should not allow an oracle to report an agent with no submissions", async function () {
      // #1460: a freshly added agent has averageAccuracy 0 by initialization;
      // without performance data there is no evidence of malice to slash on.
      await expect(
        agentStaking.connect(oracle).reportMaliciousAgent(
          agentWallet.address,
          "Fresh agent, no data"
        )
      ).to.be.revertedWithCustomError(agentStaking, "NoPerformanceSubmissions");
    });

    it("should allow owner to set custom slashing conditions", async function () {
      await agentStaking.setSlashingConditions(
        agentWallet.address,
        60, // minAccuracy
        3, // maxMissedJobs
        15 // slashingPercentage
      );

      const conditions = await agentStaking.slashingConditions(agentWallet.address);
      expect(conditions.minAccuracyThreshold).to.equal(60);
      expect(conditions.maxMissedJobs).to.equal(3);
      expect(conditions.slashingPercentage).to.equal(15);
    });
  });

  describe("SC-H-02: Oracle Protection", function () {
    it("should allow owner to add oracle", async function () {
      const newOracle = attacker;

      await expect(
        agentStaking.addOracle(newOracle.address)
      ).to.emit(agentStaking, "OracleAdded");

      const isAuthorized = await agentStaking.authorizedOracles(newOracle.address);
      expect(isAuthorized).to.be.true;
    });

    it("should not allow adding duplicate oracle", async function () {
      await expect(
        agentStaking.addOracle(oracle.address)
      ).to.be.revertedWithCustomError(agentStaking, "OracleAlreadyAuthorized");
    });

    it("should allow owner to remove oracle", async function () {
      await expect(
        agentStaking.removeOracle(oracle.address)
      ).to.emit(agentStaking, "OracleRemoved");

      const isAuthorized = await agentStaking.authorizedOracles(oracle.address);
      expect(isAuthorized).to.be.false;
    });

    it("should not allow non-owner to add oracle", async function () {
      await expect(
        agentStaking.connect(attacker).addOracle(attacker.address)
      ).to.be.revertedWith("Ownable: caller is not the owner");
    });

    it("should not allow unauthorized oracle to update performance", async function () {
      await expect(
        agentStaking.connect(attacker).updateAgentPerformance(
          agentWallet.address,
          80,
          true
        )
      ).to.be.revertedWithCustomError(agentStaking, "NotAuthorizedOracle");
    });

    it("should allow authorized oracle to update performance with signature", async function () {
      const accuracy = 85;
      const successful = true;
      const nonce = await agentStaking.oracleNonces(oracle.address);
      const block = await ethers.provider.getBlock("latest");
      const timestamp = block.timestamp;

      const signature = await signPerformanceUpdate(
        oracle, agentStaking, agentWallet.address, accuracy, successful, timestamp, nonce
      );

      await expect(
        agentStaking.connect(oracle).updateAgentPerformanceWithSignature(
          agentWallet.address,
          accuracy,
          successful,
          timestamp,
          nonce,
          signature
        )
      ).to.emit(agentStaking, "PerformanceUpdateWithSignature");
    });

    it("should reject a replayed performance signature", async function () {
      const accuracy = 85;
      const successful = true;
      const nonce = await agentStaking.oracleNonces(oracle.address);
      const block = await ethers.provider.getBlock("latest");
      const timestamp = block.timestamp;

      const signature = await signPerformanceUpdate(
        oracle, agentStaking, agentWallet.address, accuracy, successful, timestamp, nonce
      );

      await agentStaking.connect(oracle).updateAgentPerformanceWithSignature(
        agentWallet.address, accuracy, successful, timestamp, nonce, signature
      );

      // Same signature, same nonce: the nonce was consumed by the first call.
      await expect(
        agentStaking.connect(oracle).updateAgentPerformanceWithSignature(
          agentWallet.address, accuracy, successful, timestamp, nonce, signature
        )
      ).to.be.revertedWithCustomError(agentStaking, "InvalidNonce");
    });

    it("should reject a signature minted for a different AgentStaking deployment", async function () {
      // #1472: the old digest had no chainid/verifyingContract, so a signature
      // captured on one deployment replayed on another. EIP-712 binds the
      // payload to address(this); a signature made for staking2 is invalid here.
      const AIToken = await ethers.getContractFactory("AIToken");
      const token2 = await AIToken.deploy(ethers.parseEther("1000000"));
      await token2.waitForDeployment();
      const AgentStaking2 = await ethers.getContractFactory("AgentStaking");
      const staking2 = await AgentStaking2.deploy(
        await token2.getAddress(),
        ethers.ZeroAddress
      );
      await staking2.waitForDeployment();
      await staking2.addSupportedAgent(agentWallet.address, 2);
      await staking2.addOracle(oracle.address);

      const accuracy = 85;
      const successful = true;
      const nonce = await agentStaking.oracleNonces(oracle.address);
      const block = await ethers.provider.getBlock("latest");
      const timestamp = block.timestamp;

      // Signature is valid for staking2's domain but submitted to staking1.
      // #3542: the recovered signer is not an authorized oracle here.
      const signature = await signPerformanceUpdate(
        oracle, staking2, agentWallet.address, accuracy, successful, timestamp, nonce
      );

      await expect(
        agentStaking.connect(oracle).updateAgentPerformanceWithSignature(
          agentWallet.address, accuracy, successful, timestamp, nonce, signature
        )
      ).to.be.revertedWith("Signer not authorized oracle");
    });

    it("should rate-limit signed performance updates like the oracle path", async function () {
      const accuracy = 85;
      const successful = true;
      const block = await ethers.provider.getBlock("latest");
      const timestamp = block.timestamp;

      let nonce = await agentStaking.oracleNonces(oracle.address);
      let signature = await signPerformanceUpdate(
        oracle, agentStaking, agentWallet.address, accuracy, successful, timestamp, nonce
      );
      await agentStaking.connect(oracle).updateAgentPerformanceWithSignature(
        agentWallet.address, accuracy, successful, timestamp, nonce, signature
      );

      // An immediate second signed update -- fresh nonce and signature -- must
      // hit the same performanceUpdateDelay throttle as updateAgentPerformance.
      nonce = await agentStaking.oracleNonces(oracle.address);
      signature = await signPerformanceUpdate(
        oracle, agentStaking, agentWallet.address, accuracy + 1, successful, timestamp, nonce
      );
      await expect(
        agentStaking.connect(oracle).updateAgentPerformanceWithSignature(
          agentWallet.address, accuracy + 1, successful, timestamp, nonce, signature
        )
      ).to.be.revertedWithCustomError(agentStaking, "UpdateTooFrequent");

      // The throttle is shared with the non-signature path.
      await expect(
        agentStaking.connect(oracle).updateAgentPerformance(
          agentWallet.address, accuracy + 2, successful
        )
      ).to.be.revertedWithCustomError(agentStaking, "UpdateTooFrequent");

      // After the delay, a signed update succeeds again.
      await ethers.provider.send("evm_increaseTime", [60 * 60 + 1]);
      await ethers.provider.send("evm_mine");
      const later = await ethers.provider.getBlock("latest");
      nonce = await agentStaking.oracleNonces(oracle.address);
      signature = await signPerformanceUpdate(
        oracle, agentStaking, agentWallet.address, accuracy + 2, successful, later.timestamp, nonce
      );
      await expect(
        agentStaking.connect(oracle).updateAgentPerformanceWithSignature(
          agentWallet.address, accuracy + 2, successful, later.timestamp, nonce, signature
        )
      ).to.emit(agentStaking, "PerformanceUpdateWithSignature");
    });

    it("should reject a signature timestamped in the future", async function () {
      const accuracy = 85;
      const successful = true;
      const nonce = await agentStaking.oracleNonces(oracle.address);
      const block = await ethers.provider.getBlock("latest");
      const timestamp = block.timestamp + 3600; // within expiry window but ahead of now

      const signature = await signPerformanceUpdate(
        oracle, agentStaking, agentWallet.address, accuracy, successful, timestamp, nonce
      );

      await expect(
        agentStaking.connect(oracle).updateAgentPerformanceWithSignature(
          agentWallet.address, accuracy, successful, timestamp, nonce, signature
        )
      ).to.be.revertedWithCustomError(agentStaking, "SignatureTimestampInFuture");
    });

    it("should reject expired signature", async function () {
      const accuracy = 85;
      const successful = true;
      const timestamp = Math.floor(Date.now() / 1000) - 2 * 60 * 60; // 2 hours ago
      const nonce = await agentStaking.oracleNonces(oracle.address);

      const signature = await signPerformanceUpdate(
        oracle, agentStaking, agentWallet.address, accuracy, successful, timestamp, nonce
      );

      await expect(
        agentStaking.connect(oracle).updateAgentPerformanceWithSignature(
          agentWallet.address,
          accuracy,
          successful,
          timestamp,
          nonce,
          signature
        )
      ).to.be.revertedWithCustomError(agentStaking, "SignatureExpired");
    });

    it("should reject invalid nonce", async function () {
      const accuracy = 85;
      const successful = true;
      const nonce = BigInt(await agentStaking.oracleNonces(oracle.address)) + 1n;

      const block = await ethers.provider.getBlock("latest");
      const timestamp = block.timestamp;

      const signature = await signPerformanceUpdate(
        oracle, agentStaking, agentWallet.address, accuracy, successful, timestamp, nonce
      );

      await expect(
        agentStaking.connect(oracle).updateAgentPerformanceWithSignature(
          agentWallet.address,
          accuracy,
          successful,
          timestamp,
          nonce,
          signature
        )
      ).to.be.revertedWithCustomError(agentStaking, "InvalidNonce");
    });

    it("should not consume the oracle nonce on a failed signature", async function () {
      // #1472: the nonce and rate-limit timestamp are only advanced after
      // the signature verifies. A bad signature must not burn the oracle's
      // nonce -- otherwise anyone could invalidate the oracle's next update
      // by submitting one malformed call first.
      const accuracy = 85;
      const successful = true;
      const nonce = await agentStaking.oracleNonces(oracle.address);
      const block = await ethers.provider.getBlock("latest");
      const timestamp = block.timestamp;

      // A signature that does not recover to the oracle (attacker signs the
      // same typed data).
      const badSignature = await signPerformanceUpdate(
        attacker, agentStaking, agentWallet.address, accuracy, successful, timestamp, nonce
      );

      await expect(
        agentStaking.connect(oracle).updateAgentPerformanceWithSignature(
          agentWallet.address, accuracy, successful, timestamp, nonce, badSignature
        )
      ).to.be.revertedWith("Signer not authorized oracle");

      // The nonce and the rate-limit clock are untouched by the failure.
      expect(await agentStaking.oracleNonces(oracle.address)).to.equal(nonce);
      expect(await agentStaking.lastPerformanceUpdateTime(agentWallet.address)).to.equal(0);

      // The oracle's real update with the SAME nonce still succeeds.
      const goodSignature = await signPerformanceUpdate(
        oracle, agentStaking, agentWallet.address, accuracy, successful, timestamp, nonce
      );
      await expect(
        agentStaking.connect(oracle).updateAgentPerformanceWithSignature(
          agentWallet.address, accuracy, successful, timestamp, nonce, goodSignature
        )
      ).to.emit(agentStaking, "PerformanceUpdateWithSignature");
      expect(await agentStaking.oracleNonces(oracle.address)).to.equal(nonce + 1n);
    });

    it("should enforce time delay for performance updates", async function () {
      // First update should succeed
      await agentStaking.connect(oracle).updateAgentPerformance(
        agentWallet.address,
        80,
        true
      );

      // Immediate second update should fail
      await expect(
        agentStaking.connect(oracle).updateAgentPerformance(
          agentWallet.address,
          85,
          true
        )
      ).to.be.revertedWithCustomError(agentStaking, "UpdateTooFrequent");

      // Fast forward past delay (1 hour)
      await ethers.provider.send("evm_increaseTime", [60 * 60 + 1]);
      await ethers.provider.send("evm_mine");

      // Update after delay should succeed
      await expect(
        agentStaking.connect(oracle).updateAgentPerformance(
          agentWallet.address,
          85,
          true
        )
      ).to.not.revert(ethers);
    });

    it("should allow oracle rotation after period", async function () {
      const newOracle = attacker;

      // First call should succeed (no rotation period set initially)
      await expect(
        agentStaking.rotateOracle(oracle.address, newOracle.address)
      ).to.emit(agentStaking, "OracleRotated");
    });

    it("should update oracle reputation on successful updates", async function () {
      await agentStaking.connect(oracle).updateAgentPerformance(
        agentWallet.address,
        80,
        true
      );

      const reputation = await agentStaking.oracleReputations(oracle.address);
      expect(reputation.totalUpdates).to.equal(1);
      expect(reputation.successfulUpdates).to.equal(1);
      expect(reputation.reputationScore).to.equal(100);
    });

    it("should allow owner to report disputed oracle", async function () {
      await expect(
        agentStaking.reportDisputedOracle(oracle.address, "Evidence")
      ).to.not.revert(ethers);

      const reputation = await agentStaking.oracleReputations(oracle.address);
      expect(reputation.disputedUpdates).to.equal(1);
    });

    it("should allow owner to set performance update delay", async function () {
      const newDelay = 2 * 60 * 60; // 2 hours

      await agentStaking.setPerformanceUpdateDelay(newDelay);

      const delay = await agentStaking.performanceUpdateDelay();
      expect(delay).to.equal(newDelay);
    });

    it("should allow owner to set oracle rotation period", async function () {
      const newPeriod = 60 * 24 * 60 * 60; // 60 days

      await agentStaking.setOracleRotationPeriod(newPeriod);

      const period = await agentStaking.oracleRotationPeriod();
      expect(period).to.equal(newPeriod);
    });
  });

  // Merge-regression pin (#1457 + #1461 + #1472 in one lifecycle): a stake
  // that goes SLASHED -> withdrawSlashedStake -> COMPLETED must not wedge the
  // agent — a fresh stake on the same agent, followed by an EIP-712
  // oracle-signed performance update, must still verify (domain binds
  // chainid + this deployment, untouched by stake lifecycle) and the metrics
  // the update writes must reflect only the live stake.
  describe("slash-exit then EIP-712 oracle update (merged #1457/#1472)", function () {
    it("signed performance update works after slash, withdraw, and re-stake", async function () {
      // Stake -> slash -> wait out unbonding -> withdrawSlashedStake.
      await paymentToken.connect(staker).approve(
        await agentStaking.getAddress(),
        ethers.MaxUint256
      );
      await agentStaking.connect(staker).stakeOnAgent(
        agentWallet.address,
        ethers.parseEther("1000"),
        30 * 24 * 60 * 60,
        false
      );
      await agentStaking.slashStake(0, 10, "merged-pin slash");

      const unbonding = await agentStaking.unbondingPeriod();
      await ethers.provider.send("evm_increaseTime", [Number(unbonding) + 1]);
      await ethers.provider.send("evm_mine");
      await agentStaking.connect(staker).withdrawSlashedStake(0);

      // The agent can be staked again — the completed stake did not poison
      // agentActiveStakes or the metrics accounting.
      await agentStaking.connect(staker).stakeOnAgent(
        agentWallet.address,
        ethers.parseEther("500"),
        30 * 24 * 60 * 60,
        false
      );

      // EIP-712 signed update still verifies post-lifecycle: fresh nonce,
      // fresh signature, same domain.
      const accuracy = 90;
      const successful = true;
      const nonce = await agentStaking.oracleNonces(oracle.address);
      const block = await ethers.provider.getBlock("latest");
      const timestamp = block.timestamp;
      const signature = await signPerformanceUpdate(
        oracle, agentStaking, agentWallet.address, accuracy, successful, timestamp, nonce
      );
      await expect(
        agentStaking.connect(oracle).updateAgentPerformanceWithSignature(
          agentWallet.address, accuracy, successful, timestamp, nonce, signature
        )
      ).to.emit(agentStaking, "PerformanceUpdateWithSignature");
      expect(await agentStaking.oracleNonces(oracle.address)).to.equal(nonce + 1n);

      // Metrics reflect exactly one recorded submission — the slashed and
      // withdrawn stake contributed nothing here. getAgentMetrics returns a
      // tuple: [4]=totalSubmissions, [5]=successfulSubmissions.
      const metrics = await agentStaking.getAgentMetrics(agentWallet.address);
      expect(metrics[4]).to.equal(1);
      expect(metrics[5]).to.equal(1);
    });

    it("approved appeal refunds without reactivating and a signed update still verifies", async function () {
      // Slash -> appeal inside the slashedAt-anchored window (#1461) ->
      // approved appeal refunds the share but the stake stays SLASHED
      // (#3532 R1: restitution, not resurrection) -> EIP-712 update path
      // unaffected.
      await paymentToken.connect(staker).approve(
        await agentStaking.getAddress(),
        ethers.parseEther("1000")
      );
      await agentStaking.connect(staker).stakeOnAgent(
        agentWallet.address,
        ethers.parseEther("1000"),
        30 * 24 * 60 * 60,
        false
      );
      await agentStaking.slashStake(0, 10, "appeal-pin slash");

      await agentStaking.connect(staker).appealSlashing(0, "merged-pin appeal");
      await agentStaking.resolveSlashAppeal(0, true);

      const stake = await agentStaking.stakes(0);
      expect(stake.status).to.equal(3); // SLASHED -- R1: no resurrection

      // performanceUpdateDelay may already be consumed by earlier tests in
      // this file? No — each `it` gets a fresh deployment via beforeEach.
      // But the appeal itself does not touch lastPerformanceUpdateTime, so
      // the signed update below is the first performance write.
      const accuracy = 88;
      const successful = true;
      const nonce = await agentStaking.oracleNonces(oracle.address);
      const block = await ethers.provider.getBlock("latest");
      const timestamp = block.timestamp;
      const signature = await signPerformanceUpdate(
        oracle, agentStaking, agentWallet.address, accuracy, successful, timestamp, nonce
      );
      await expect(
        agentStaking.connect(oracle).updateAgentPerformanceWithSignature(
          agentWallet.address, accuracy, successful, timestamp, nonce, signature
        )
      ).to.emit(agentStaking, "PerformanceUpdateWithSignature");
    });
  });
});
