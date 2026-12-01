// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../../contracts/BountyIntegration.sol";
import "../../contracts/AIToken.sol";
import "../../contracts/AgentBounty.sol";
import "../../contracts/AgentStaking.sol";
import "../../contracts/PerformanceVerifier.sol";
import "../../contracts/AIPowerRental.sol";
import "../../contracts/ZKReceiptVerifier.sol";
import "../../contracts/Groth16Verifier.sol";

contract BountyIntegrationFuzzTest is Test {
    // Mirror declarations for expectEmit topic matching (#3646).
    event IntegratorAuthorized(address indexed integrator);
    event IntegratorRevoked(address indexed integrator);

    BountyIntegration public integration;
    AIToken public paymentToken;
    address public owner;
    address public integrator;
    address public stranger;

    function setUp() public {
        owner = address(this);
        integrator = address(0x1);
        stranger = address(0x2);

        paymentToken = new AIToken(0);
        // Stand-ins: the external contract calls are exercised through the
        // failure paths (they revert on undeployed addresses, which
        // _processMapping catches and records as FAILED).
        integration = new BountyIntegration(
            address(0xA1),
            address(0xA2),
            address(0xA3),
            address(paymentToken)
        );
        integration.authorizeIntegrator(integrator);
    }

    function testFuzz_AuthorizeIntegratorOnlyOwner(address caller, address target) public {
        vm.assume(caller != owner);
        vm.assume(target != address(0));

        vm.prank(caller);
        vm.expectRevert("Ownable: caller is not the owner");
        integration.authorizeIntegrator(target);
    }

    function testFuzz_AuthorizeIntegratorRejectsZero() public {
        vm.expectRevert("Invalid integrator address");
        integration.authorizeIntegrator(address(0));
    }

    function testFuzz_AuthorizeIntegratorRejectsDuplicate() public {
        vm.expectRevert("Already authorized");
        integration.authorizeIntegrator(integrator);
    }

    // ---------- #3646 pins: constructor zero-checks, integrator events ----------

    /// The four wired contracts are immutable — a zero address must fail
    /// at construction, not brick every downstream call.
    function test_ConstructorRejectsZeroAddresses() public {
        address good = address(0xA1);
        vm.expectRevert("agent bounty cannot be zero address");
        new BountyIntegration(address(0), good, good, good);
        vm.expectRevert("agent staking cannot be zero address");
        new BountyIntegration(good, address(0), good, good);
        vm.expectRevert("performance verifier cannot be zero address");
        new BountyIntegration(good, good, address(0), good);
        vm.expectRevert("payment token cannot be zero address");
        new BountyIntegration(good, good, good, address(0));
    }

    function test_IntegatorAuthEmitsEvents() public {
        address target = address(0x77);

        vm.expectEmit(true, true, true, true);
        emit IntegratorAuthorized(target);
        integration.authorizeIntegrator(target);

        vm.expectEmit(true, true, true, true);
        emit IntegratorRevoked(target);
        integration.revokeIntegrator(target);
    }

    function testFuzz_RevokeIntegrator(address target) public {
        vm.assume(target != address(0) && target != integrator);

        integration.authorizeIntegrator(target);
        assertTrue(integration.isAuthorizedIntegrator(target));

        integration.revokeIntegrator(target);
        assertFalse(integration.isAuthorizedIntegrator(target));
    }

    function testFuzz_RevokeIntegratorRejectsUnknown(address target) public {
        vm.assume(target != integrator);

        vm.expectRevert("Not authorized");
        integration.revokeIntegrator(target);
    }

    function testFuzz_MapPerformanceToBountyOnlyIntegrator(address caller, bytes32 hash) public {
        vm.assume(caller != integrator);
        vm.assume(hash != bytes32(0));

        vm.prank(caller);
        vm.expectRevert("Not authorized integrator");
        integration.mapPerformanceToBounty(hash, 1, 1);
    }

    function testFuzz_MapPerformanceToBountyRejectsZeroHash() public {
        vm.prank(integrator);
        vm.expectRevert("Invalid performance hash");
        integration.mapPerformanceToBounty(bytes32(0), 1, 1);
    }

    function testFuzz_MapPerformanceToBountyCreatesAndFailsProcessing(bytes32 hash, uint256 bountyId, uint256 subId)
        public
    {
        vm.assume(hash != bytes32(0));

        vm.prank(integrator);
        uint256 mappingId = integration.mapPerformanceToBounty(hash, bountyId, subId);

        assertEq(mappingId, 0);
        assertTrue(integration.performanceHashMapped(hash));
        assertEq(integration.performanceHashToMapping(hash), mappingId);

        // The stand-in bounty contract has no code, so processing lands in FAILED
        // via _processMapping's catch path.
        (bytes32 perfHash, , , BountyIntegration.IntegrationStatus status, , , string memory err) =
            integration.getPerformanceMapping(mappingId);
        assertEq(perfHash, hash);
        assertEq(uint256(status), uint256(BountyIntegration.IntegrationStatus.FAILED));
        assertTrue(bytes(err).length > 0);

        // Failed mappings are removed from the pending list.
        assertEq(integration.getPendingMappings().length, 0);
        // But the hash stays recorded (#3646: the redundant
        // performanceHashes array was removed; the mapped flag remains).
        assertTrue(integration.performanceHashMapped(hash));
    }

    function testFuzz_DuplicateHashRejected(uint256 bountyId, uint256 subId) public {
        bytes32 hash = keccak256("dup");

        vm.startPrank(integrator);
        integration.mapPerformanceToBounty(hash, bountyId, subId);
        vm.expectRevert("Performance already mapped");
        integration.mapPerformanceToBounty(hash, bountyId, subId);
        vm.stopPrank();
    }

    function testFuzz_ProcessMappingRejectsInvalidId(uint256 mappingId) public {
        vm.assume(mappingId >= integration.integrationCounter());

        vm.prank(integrator);
        vm.expectRevert("Mapping does not exist");
        integration.processMapping(mappingId);
    }

    function testFuzz_ProcessBatchRejectsOversized() public {
        uint256[] memory ids = new uint256[](51);
        vm.prank(integrator);
        vm.expectRevert("Batch too large");
        integration.processBatchMappings(ids);
    }

    function testFuzz_ProcessBatchSkipsUnknownIds(uint8 n) public {
        n = uint8(bound(n, 1, 50));

        uint256[] memory ids = new uint256[](n);
        for (uint256 i = 0; i < n; i++) {
            // #3636: ids that were never mapped are skipped, not counted
            // as failures — and batch ids no longer consume mapping ids.
            ids[i] = integration.integrationCounter() + i;
        }

        vm.prank(integrator);
        integration.processBatchMappings(ids);

        (BountyIntegration.IntegrationStatus st, , , uint256 successCount, uint256 failureCount) =
            integration.getBatchRequest(0);
        assertEq(successCount, 0);
        assertEq(failureCount, 0);
        assertEq(uint256(st), uint256(BountyIntegration.IntegrationStatus.COMPLETED));
        // The batch consumed batchCounter, not integrationCounter.
        assertEq(integration.integrationCounter(), 0);
        assertEq(integration.batchCounter(), 1);
    }

    function testFuzz_UpdateConfiguration(uint256 threshold, uint256 batchLimit) public {
        threshold = bound(threshold, 0, 100);
        batchLimit = bound(batchLimit, 0, 100);

        integration.updateConfiguration(threshold, batchLimit);
        assertEq(integration.autoVerificationThreshold(), threshold);
        assertEq(integration.batchProcessingLimit(), batchLimit);
    }

    function testFuzz_UpdateConfigurationRejectsHighThreshold(uint256 threshold) public {
        vm.assume(threshold > 100);

        vm.expectRevert("Invalid threshold");
        integration.updateConfiguration(threshold, 50);
    }

    function testFuzz_HandlePerformanceVerifiedNoMappingIsNoop(uint256 verificationId, bytes32 hash) public {
        vm.prank(integrator);
        // No mapping for this hash: the call must not revert and must not touch state.
        integration.handlePerformanceVerified(verificationId, hash);
    }

    function testFuzz_GetIntegrationStatsEmpty() public {
        (uint256 total, uint256 pending, uint256 completed, uint256 failed, ) = integration.getIntegrationStats();
        assertEq(total, 0);
        assertEq(pending, 0);
        assertEq(completed, 0);
        assertEq(failed, 0);
    }

    function testFuzz_GetAuthorizedIntegratorsContainsSeeded() public {
        address[] memory list = integration.getAuthorizedIntegrators();
        assertEq(list.length, 1);
        assertEq(list[0], integrator);
    }

    // ---------- Happy path: real AgentBounty + AgentStaking fixtures ----------

    address public constant SUBMITTER = address(0x5B);
    address public constant CREATOR = address(0xC1);

    function _realFixture()
        internal
        returns (
            AIToken token,
            AgentBounty bounty,
            AgentStaking staking,
            BountyIntegration integ,
            AIPowerRental rentalOut,
            PerformanceVerifier pvOut
        )
    {
        token = new AIToken(0);
        // Real verifier chain: handlePerformanceVerified reads the ATTESTED
        // record (#3621), so the fixture needs a live PerformanceVerifier
        // backed by a real AIPowerRental (agreement lookups only — no
        // rental lifecycle is exercised).
        ZKReceiptVerifier zkv = new ZKReceiptVerifier();
        Groth16Verifier g16 = new Groth16Verifier();
        AIPowerRental rental = new AIPowerRental(address(token), address(zkv), address(g16));
        PerformanceVerifier pv = new PerformanceVerifier(address(zkv), address(g16), address(rental));
        bounty = new AgentBounty(address(token), address(pv));
        staking = new AgentStaking(address(token), address(pv));
        integ = new BountyIntegration(
            address(bounty),
            address(staking),
            address(pv),
            address(token)
        );
        rentalOut = rental;
        pvOut = pv;

        bounty.authorizeCreator(CREATOR);
        // BountyIntegration settles submissions through verifySubmission,
        // which #1099 restricted to authorized verifiers.
        bounty.authorizeVerifier(address(integ));
        // updateAgentPerformance requires oracle auth + a supported agent
        staking.addOracle(address(integ));
        staking.addSupportedAgent(SUBMITTER, AgentStaking.PerformanceTier.BRONZE);
        integ.authorizeIntegrator(integrator);
    }

    function _mapRealBounty(
        AIToken token,
        AgentBounty bounty,
        BountyIntegration integ,
        bytes32 perfHash,
        uint256 accuracy
    ) internal returns (uint256 bountyId, uint256 submissionId, uint256 mappingId) {
        uint256 reward = 200 * 10 ** 18; // above the BRONZE minimum of 100e18

        // Foundry starts at timestamp 1, but AIToken.mint requires
        // timestamp >= lastMintTime(0) + 1 day — even the first mint needs
        // the clock past the cooldown. Warping once here also satisfies
        // AgentStaking's 1h performanceUpdateDelay for the first update.
        vm.warp(1 days + 1);
        // _completeBounty pays from the contract's own balance — it is never
        // escrowed at createBounty time, only the creator's balance is checked.
        // createBounty escrows reward + 0.5% creation fee via transferFrom —
        // the creator needs the balance and an approval for the pull.
        token.mint(address(this), reward * 2);
        token.transfer(CREATOR, reward * 2);
        vm.prank(CREATOR);
        token.approve(address(bounty), reward * 2);

        vm.prank(CREATOR);
        bountyId = bounty.createBounty(
            "t", "d", reward, AgentBounty.BountyTier.BRONZE,
            keccak256("criteria"), 80, block.timestamp + 1 days, 5, false
        );

        vm.prank(SUBMITTER);
        submissionId = bounty.submitBountySolution(bountyId, "", perfHash, accuracy, 1200);

        vm.prank(integrator);
        mappingId = integ.mapPerformanceToBounty(perfHash, bountyId, submissionId);
    }

    function test_ProcessMappingCompletesHappyPath() public {
        (AIToken token, AgentBounty bounty, AgentStaking staking, BountyIntegration integ, AIPowerRental rental, PerformanceVerifier pv) =
            _realFixture();
        bytes32 perfHash = keccak256("perf-1");

        (uint256 bountyId, uint256 submissionId, uint256 mappingId) =
            _mapRealBounty(token, bounty, integ, perfHash, 95);

        // mapPerformanceToBounty already ran the verification inline —
        // #3625 holds the payout for the challenge period, so claim it
        // explicitly before asserting the transfer. 2% success + 1%
        // platform fee => 97%.
        uint256 reward = 200 * 10 ** 18;
        vm.warp(block.timestamp + bounty.challengePeriod());
        bounty.claimBountyPayout(bountyId, submissionId);
        assertEq(token.balanceOf(SUBMITTER), reward - (reward * 300) / 10000);

        vm.prank(integrator);
        integ.processMapping(mappingId);

        (,,, BountyIntegration.IntegrationStatus status,,,) = integ.getPerformanceMapping(mappingId);
        assertEq(uint256(status), uint256(BountyIntegration.IntegrationStatus.COMPLETED));

        (,,,,,, AgentBounty.SubmissionStatus subStatus, address verifierAddr) =
            bounty.getSubmission(submissionId);
        assertEq(uint256(subStatus), uint256(AgentBounty.SubmissionStatus.VERIFIED));
        assertEq(verifierAddr, address(integ));

        (,,,,, AgentBounty.BountyStatus bStatus,,,,,,,) = bounty.getBounty(bountyId);
        assertEq(uint256(bStatus), uint256(AgentBounty.BountyStatus.COMPLETED));

        // staking side observed the performance update
        assertGt(staking.lastPerformanceUpdateTime(SUBMITTER), 0);
    }

    function test_ProcessMappingBelowThresholdSkipsAutoVerify() public {
        (AIToken token, AgentBounty bounty, AgentStaking staking, BountyIntegration integ, AIPowerRental rental, PerformanceVerifier pv) =
            _realFixture();
        bytes32 perfHash = keccak256("perf-2");

        // accuracy >= minAccuracy (80) but < autoVerificationThreshold (90):
        // the mapping completes without verification or staking update.
        (, uint256 submissionId, uint256 mappingId) =
            _mapRealBounty(token, bounty, integ, perfHash, 85);


        vm.prank(integrator);
        integ.processMapping(mappingId);

        (,,, BountyIntegration.IntegrationStatus status,,,) = integ.getPerformanceMapping(mappingId);
        assertEq(uint256(status), uint256(BountyIntegration.IntegrationStatus.COMPLETED));

        (,,,,,, AgentBounty.SubmissionStatus subStatus,) = bounty.getSubmission(submissionId);
        assertEq(uint256(subStatus), uint256(AgentBounty.SubmissionStatus.PENDING));
        assertEq(staking.lastPerformanceUpdateTime(SUBMITTER), 0);
    }

    function testFuzz_ProcessMappingAccuracyBoundaries(uint256 accuracy) public {
        accuracy = bound(accuracy, 80, 100);
        (AIToken token, AgentBounty bounty, AgentStaking staking, BountyIntegration integ, AIPowerRental rental, PerformanceVerifier pv) =
            _realFixture();
        bytes32 perfHash = keccak256(abi.encodePacked("perf", accuracy));

        (, uint256 submissionId, uint256 mappingId) =
            _mapRealBounty(token, bounty, integ, perfHash, accuracy);


        vm.prank(integrator);
        integ.processMapping(mappingId);

        (,,, BountyIntegration.IntegrationStatus status,,,) = integ.getPerformanceMapping(mappingId);
        assertEq(uint256(status), uint256(BountyIntegration.IntegrationStatus.COMPLETED));

        (,,,,,, AgentBounty.SubmissionStatus subStatus,) = bounty.getSubmission(submissionId);
        bool shouldVerify = accuracy >= 90;
        assertEq(
            uint256(subStatus),
            shouldVerify ? uint256(AgentBounty.SubmissionStatus.VERIFIED) : uint256(AgentBounty.SubmissionStatus.PENDING)
        );
    }

    function test_HandlePerformanceVerifiedHappyPath() public {
        (AIToken token, AgentBounty bounty, AgentStaking staking, BountyIntegration integ, AIPowerRental rental, PerformanceVerifier pv) =
            _realFixture();
        bytes32 perfHash = keccak256("perf-3");

        // Map at 85 (< autoVerificationThreshold 90): the inline processing
        // leaves the submission PENDING and skips the staking update, so
        // handlePerformanceVerified is the call that completes them — and the
        // first updateAgentPerformance call, so the 1h rate limit is not hit.
        (uint256 bountyId, uint256 submissionId,) = _mapRealBounty(token, bounty, integ, perfHash, 85);

        // #3621: accuracy is attested, not caller-supplied — build a real
        // Verified PerformanceVerifier record (provider == SUBMITTER so the
        // provider binding holds) at accuracy 95.
        rental.authorizeProvider(SUBMITTER);
        rental.authorizeConsumer(address(this));
        vm.prank(address(this));
        uint256 agreementId = rental.createRental(SUBMITTER, address(this), 3600, 1 ether, "GPU", 1);
        pv.authorizeOracle(address(0x0E), 100);
        vm.prank(SUBMITTER); // #3556: only the agreement provider or an oracle may submit
        uint256 verificationId = pv.submitPerformance(
            agreementId, 500, 95, 99, 1, 1, 1, 1, "", ""
        );
        vm.prank(address(0x0E));
        pv.verifyPerformance(verificationId, true, "ok");

        vm.prank(integrator);
        integ.handlePerformanceVerified(verificationId, perfHash);

        assertGt(staking.lastPerformanceUpdateTime(SUBMITTER), 0);

        (,,,,,, AgentBounty.SubmissionStatus subStatus,) = bounty.getSubmission(submissionId);
        assertEq(uint256(subStatus), uint256(AgentBounty.SubmissionStatus.VERIFIED));
    }

    /// #3636: processBatchMappings must not re-run settled mappings or
    /// consume mapping ids for batch records.
    function test_BatchSkipsSettledAndUnknownMappings() public {
        (AIToken token, AgentBounty bounty,, BountyIntegration integ,,) = _realFixture();
        bytes32 perfHash = keccak256("perf-batch-3636");

        // Inline processing settles the mapping COMPLETED at map time.
        (, , uint256 mappingId) = _mapRealBounty(token, bounty, integ, perfHash, 95);
        uint256 mappingsBefore = integ.integrationCounter();

        uint256[] memory ids = new uint256[](3);
        ids[0] = mappingId;          // COMPLETED — must be skipped
        ids[1] = mappingId + 999;    // never existed — must be skipped
        ids[2] = mappingsBefore;     // one past the end — must be skipped

        vm.prank(integrator);
        integ.processBatchMappings(ids);

        // The settled mapping was NOT overwritten to FAILED and nothing
        // was counted as processed.
        (,,, BountyIntegration.IntegrationStatus st,,,) = integ.getPerformanceMapping(mappingId);
        assertEq(uint256(st), uint256(BountyIntegration.IntegrationStatus.COMPLETED));

        (BountyIntegration.IntegrationStatus batchSt, , , uint256 successCount, uint256 failureCount) =
            integ.getBatchRequest(0);
        assertEq(uint256(batchSt), uint256(BountyIntegration.IntegrationStatus.COMPLETED));
        assertEq(successCount, 0);
        assertEq(failureCount, 0);

        // Batch ids come from batchCounter: integrationCounter (the
        // mapping id space) is untouched, pendingMappings stays empty.
        assertEq(integ.integrationCounter(), mappingsBefore);
        assertEq(integ.batchCounter(), 1);
        assertEq(integ.getPendingMappings().length, 0);
    }

    // ---------- #3634 pins: reward leg deleted, completion-gated event ----------

    function _unmappedSubmission(AIToken token, AgentBounty bounty, uint256 accuracy)
        internal
        returns (uint256 bountyId, uint256 submissionId)
    {
        uint256 reward = 200 * 10 ** 18;
        vm.warp(1 days + 1);
        token.mint(address(this), reward * 2);
        token.transfer(CREATOR, reward * 2);
        vm.prank(CREATOR);
        token.approve(address(bounty), reward * 2);
        vm.prank(CREATOR);
        bountyId = bounty.createBounty(
            "t", "d", reward, AgentBounty.BountyTier.BRONZE,
            keccak256("criteria"), 80, block.timestamp + 1 days, 5, false
        );
        vm.prank(SUBMITTER);
        submissionId = bounty.submitBountySolution(bountyId, "", keccak256("perf-3634"), accuracy, 1200);
    }

    function _autoCompletedEmitted() internal returns (bool) {
        bytes32 topic = keccak256("BountyAutoCompleted(uint256,uint256,address,uint256)");
        Vm.Log[] memory logs = vm.getRecordedLogs();
        for (uint256 i = 0; i < logs.length; i++) {
            if (logs[i].topics.length > 0 && logs[i].topics[0] == topic) {
                return true;
            }
        }
        return false;
    }

    function _attestedSubmitterPerformance(AIPowerRental rental, PerformanceVerifier pv, uint256 accuracy)
        internal
        returns (uint256 verificationId)
    {
        // #3621 integration: autoVerifyBountySubmission accepts only an
        // attested verification id. Build a Verified record whose provider
        // is the bounty submitter.
        rental.authorizeProvider(SUBMITTER);
        rental.authorizeConsumer(address(this));
        uint256 agreementId = rental.createRental(SUBMITTER, address(this), 3600, 1 ether, "GPU", 1);
        pv.authorizeOracle(address(0x0E), 100);
        vm.prank(SUBMITTER); // #3556: only the agreement provider or an oracle may submit
        verificationId = pv.submitPerformance(agreementId, 500, accuracy, 99, 1, 1, 1, 1, "", "");
        vm.prank(address(0x0E));
        pv.verifyPerformance(verificationId, true, "ok");
    }

    /// Stored accuracy 70 < minAccuracy 80: verifySubmission marks the
    /// submission VERIFIED but _completeBounty does not run — the bounty
    /// stays ACTIVE and BountyAutoCompleted must not fire.
    function test_AutoVerifyNoCompletedEventOnNonCompletion() public {
        (AIToken token, AgentBounty bounty,, BountyIntegration integ, AIPowerRental rental, PerformanceVerifier pv) = _realFixture();
        (uint256 bountyId, uint256 submissionId) = _unmappedSubmission(token, bounty, 70);
        uint256 verificationId = _attestedSubmitterPerformance(rental, pv, 95);

        vm.recordLogs();
        vm.prank(integrator);
        integ.autoVerifyBountySubmission(bountyId, submissionId, verificationId);

        (,,,,, AgentBounty.BountyStatus st,,,,,,,) = bounty.getBounty(bountyId);
        assertEq(uint256(st), uint256(AgentBounty.BountyStatus.ACTIVE));
        assertFalse(_autoCompletedEmitted());
    }

    /// Stored accuracy 95 >= minAccuracy: verification arms the payout
    /// (#3625 challenge period — bounty VERIFIED, not yet COMPLETED) and
    /// the event fires.
    function test_AutoVerifyCompletedEventOnRealCompletion() public {
        (AIToken token, AgentBounty bounty,, BountyIntegration integ, AIPowerRental rental, PerformanceVerifier pv) = _realFixture();
        (uint256 bountyId, uint256 submissionId) = _unmappedSubmission(token, bounty, 95);
        uint256 verificationId = _attestedSubmitterPerformance(rental, pv, 95);

        vm.recordLogs();
        vm.prank(integrator);
        integ.autoVerifyBountySubmission(bountyId, submissionId, verificationId);

        (,,,,, AgentBounty.BountyStatus st,,,,,,,) = bounty.getBounty(bountyId);
        assertEq(uint256(st), uint256(AgentBounty.BountyStatus.VERIFIED));
        assertGt(bounty.payoutChallengeDeadline(submissionId), 0);
        assertTrue(_autoCompletedEmitted());
    }

    // ---------- #3635 pins: staking revert must not fail verification ----------

    /// AgentStaking.updateAgentPerformance reverts for an unsupported
    /// agent — pre-fix that rolled back verifySubmission and terminally
    /// FAILed the mapping. Post-fix the staking leg is best-effort.
    function test_StakingRevertKeepsMappingCompleted() public {
        (AIToken token, AgentBounty bounty,, BountyIntegration integ,,) = _realFixture();
        address unsupported = address(0x77); // never addSupportedAgent'd

        uint256 reward = 200 * 10 ** 18;
        vm.warp(1 days + 1);
        token.mint(address(this), reward * 2);
        token.transfer(CREATOR, reward * 2);
        vm.prank(CREATOR);
        token.approve(address(bounty), reward * 2);
        vm.prank(CREATOR);
        uint256 bountyId = bounty.createBounty(
            "t", "d", reward, AgentBounty.BountyTier.BRONZE,
            keccak256("criteria"), 80, block.timestamp + 1 days, 5, false
        );
        vm.prank(unsupported);
        uint256 submissionId = bounty.submitBountySolution(bountyId, "", keccak256("perf-unsup"), 95, 1200);
        vm.prank(integrator);
        uint256 mappingId = integ.mapPerformanceToBounty(keccak256("perf-unsup"), bountyId, submissionId);

        (,,, BountyIntegration.IntegrationStatus st,,,) = integ.getPerformanceMapping(mappingId);
        assertEq(uint256(st), uint256(BountyIntegration.IntegrationStatus.COMPLETED));
        (,,,,,, AgentBounty.SubmissionStatus subSt,) = bounty.getSubmission(submissionId);
        assertEq(uint256(subSt), uint256(AgentBounty.SubmissionStatus.VERIFIED));
    }

    /// Same decoupling on the handlePerformanceVerified path: the staking
    /// update runs before _autoVerifyBounty, so its revert used to
    /// prevent the verification entirely. #3621: accuracy is attested via
    /// a real PerformanceVerifier record whose provider is the submitter.
    function test_HandlePerformanceVerifiedSurvivesStakingRevert() public {
        (AIToken token, AgentBounty bounty,, BountyIntegration integ, AIPowerRental rental, PerformanceVerifier pv) =
            _realFixture();
        address unsupported = address(0x77); // never addSupportedAgent'd
        bytes32 perfHash = keccak256("perf-hpv-unsup");

        uint256 reward = 200 * 10 ** 18;
        vm.warp(1 days + 1);
        token.mint(address(this), reward * 2);
        token.transfer(CREATOR, reward * 2);
        vm.prank(CREATOR);
        token.approve(address(bounty), reward * 2);
        vm.prank(CREATOR);
        uint256 bountyId = bounty.createBounty(
            "t", "d", reward, AgentBounty.BountyTier.BRONZE,
            keccak256("criteria"), 80, block.timestamp + 1 days, 5, false
        );
        vm.prank(unsupported);
        uint256 submissionId = bounty.submitBountySolution(bountyId, "", perfHash, 85, 1200);
        vm.prank(integrator);
        integ.mapPerformanceToBounty(perfHash, bountyId, submissionId);

        // Attested record at accuracy 95 (>= autoVerificationThreshold):
        // provider must be the submitter, so the rental names `unsupported`.
        rental.authorizeProvider(unsupported);
        rental.authorizeConsumer(address(this));
        vm.prank(address(this));
        uint256 agreementId = rental.createRental(unsupported, address(this), 3600, 1 ether, "GPU", 1);
        pv.authorizeOracle(address(0x0E), 100);
        vm.prank(unsupported); // #3556: only the agreement provider or an oracle may submit
        uint256 verificationId = pv.submitPerformance(
            agreementId, 500, 95, 99, 1, 1, 1, 1, "", ""
        );
        vm.prank(address(0x0E));
        pv.verifyPerformance(verificationId, true, "ok");

        vm.prank(integrator);
        integ.handlePerformanceVerified(verificationId, perfHash);

        (,,,,,, AgentBounty.SubmissionStatus subSt,) = bounty.getSubmission(submissionId);
        assertEq(uint256(subSt), uint256(AgentBounty.SubmissionStatus.VERIFIED));
    }
}
