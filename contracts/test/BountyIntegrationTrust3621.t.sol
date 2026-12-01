// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/BountyIntegration.sol";
import "../contracts/AIToken.sol";
import "../contracts/AgentBounty.sol";
import "../contracts/AgentStaking.sol";
import "../contracts/PerformanceVerifier.sol";
import "../contracts/AIPowerRental.sol";
import "../contracts/ZKReceiptVerifier.sol";
import "../contracts/Groth16Verifier.sol";

/**
 * Pins issue #3621:
 *  - autoVerifyBountySubmission/handlePerformanceVerified paid bounties on
 *    CALLER-SUPPLIED accuracy, and an integrator that was itself the
 *    submitter could verify and be paid for its own submission — bypassing
 *    AgentBounty's self-verify ban because msg.sender on-chain is the
 *    BountyIntegration contract, not the integrator.
 *  - Both paths now read accuracy/responseTime/provider from an ATTESTED
 *    PerformanceVerifier record (status must be Verified, provider must be
 *    the submission's submitter), and every verify path rejects integrators
 *    that are the submitter or the creator.
 */
contract BountyIntegrationTrust3621Test is Test {
    AIToken token;
    AgentBounty bounty;
    AgentStaking staking;
    BountyIntegration integ;
    AIPowerRental rental;
    PerformanceVerifier pv;

    address owner = address(this);
    address integrator = address(0x1);
    address creator = address(0xC1);
    address submitter = address(0x5B);
    address otherProvider = address(0x6E);
    address oracle = address(0x0E);
    address verifier = address(0xE1);

    uint256 constant REWARD = 200 * 10 ** 18;

    function setUp() public {
        vm.warp(1 days + 1); // AIToken mint cooldown
        token = new AIToken(0);
        ZKReceiptVerifier zkv = new ZKReceiptVerifier();
        Groth16Verifier g16 = new Groth16Verifier();
        rental = new AIPowerRental(address(token), address(zkv), address(g16));
        pv = new PerformanceVerifier(address(zkv), address(g16), address(rental));
        bounty = new AgentBounty(address(token), address(pv));
        staking = new AgentStaking(address(token), address(pv));
        integ = new BountyIntegration(address(bounty), address(staking), address(pv), address(token));

        bounty.authorizeCreator(creator);
        bounty.authorizeVerifier(address(integ));
        staking.addOracle(address(integ));
        staking.addSupportedAgent(submitter, AgentStaking.PerformanceTier.BRONZE);
        integ.authorizeIntegrator(integrator);

        // Attested-performance fixture plumbing (once).
        rental.authorizeProvider(submitter);
        rental.authorizeProvider(otherProvider);
        rental.authorizeConsumer(owner);
        pv.authorizeOracle(oracle, 100);

        token.mint(owner, REWARD * 4);
        token.transfer(creator, REWARD * 4);
        vm.prank(creator);
        token.approve(address(bounty), type(uint256).max);
    }

    function _createBountyAndSubmit(uint256 storedAccuracy) internal returns (uint256 bountyId, uint256 submissionId) {
        vm.prank(creator);
        bountyId = bounty.createBounty(
            "t", "d", REWARD, AgentBounty.BountyTier.BRONZE,
            keccak256("criteria"), 80, block.timestamp + 1 days, 5, false
        );
        vm.prank(submitter);
        submissionId = bounty.submitBountySolution(bountyId, "", keccak256("perf"), storedAccuracy, 500);
    }

    /// Creates a rental agreement for ``provider`` and returns its id.
    function _agreement(address provider) internal returns (uint256) {
        return rental.createRental(provider, owner, 3600, 1 ether, "GPU", 1);
    }

    /// Submits performance and oracle-verifies it. ``verifyNow=false`` leaves
    /// the record Pending (usable for the not-yet-attested pin).
    function _attested(uint256 agreementId, uint256 accuracy, bool verifyNow) internal returns (uint256 verificationId) {
        vm.prank(oracle); // #3556: only the agreement provider or an authorized oracle may submit
        verificationId = pv.submitPerformance(agreementId, 500, accuracy, 99, 1, 1, 1, 1, "", "");
        if (verifyNow) {
            vm.prank(oracle);
            pv.verifyPerformance(verificationId, true, "ok");
        }
    }

    function testAutoVerifyPaysOnAttestedAccuracy() public {
        (uint256 bountyId, uint256 submissionId) = _createBountyAndSubmit(85);
        uint256 agreementId = _agreement(submitter);
        uint256 verificationId = _attested(agreementId, 95, true);

        vm.prank(integrator);
        integ.autoVerifyBountySubmission(bountyId, submissionId, verificationId);

        (,,,,,, AgentBounty.SubmissionStatus st,) = bounty.getSubmission(submissionId);
        assertEq(uint256(st), uint256(AgentBounty.SubmissionStatus.VERIFIED));
        // #3625 integration: verification arms the challenge-period payout;
        // it does not pay inline. Once claimed, the attested path pays.
        assertEq(token.balanceOf(submitter), 0);
        vm.warp(bounty.payoutChallengeDeadline(submissionId));
        bounty.claimBountyPayout(bountyId, submissionId);
        assertGt(token.balanceOf(submitter), 0);
    }

    function testAutoVerifyBelowAttestedThresholdSkips() public {
        (uint256 bountyId, uint256 submissionId) = _createBountyAndSubmit(95);
        uint256 agreementId = _agreement(submitter);
        uint256 verificationId = _attested(agreementId, 50, true); // < 90 threshold

        vm.prank(integrator);
        integ.autoVerifyBountySubmission(bountyId, submissionId, verificationId);

        (,,,,,, AgentBounty.SubmissionStatus st,) = bounty.getSubmission(submissionId);
        assertEq(uint256(st), uint256(AgentBounty.SubmissionStatus.PENDING));
    }

    function testAutoVerifyRejectsUnverifiedRecord() public {
        (uint256 bountyId, uint256 submissionId) = _createBountyAndSubmit(95);
        uint256 agreementId = _agreement(submitter);
        uint256 verificationId = _attested(agreementId, 95, false); // still Pending

        vm.prank(integrator);
        vm.expectRevert("Performance not verified");
        integ.autoVerifyBountySubmission(bountyId, submissionId, verificationId);
    }

    function testAutoVerifyRejectsSubmitterIntegrator() public {
        // The headline bypass: integrator == submitter must not verify its
        // own submission even with a valid attested record.
        (uint256 bountyId, uint256 submissionId) = _createBountyAndSubmit(95);
        uint256 agreementId = _agreement(submitter);
        uint256 verificationId = _attested(agreementId, 95, true);
        integ.authorizeIntegrator(submitter);

        vm.prank(submitter);
        vm.expectRevert("Integrator cannot verify own submission");
        integ.autoVerifyBountySubmission(bountyId, submissionId, verificationId);
    }

    function testAutoVerifyRejectsCreatorIntegrator() public {
        (uint256 bountyId, uint256 submissionId) = _createBountyAndSubmit(95);
        uint256 agreementId = _agreement(submitter);
        uint256 verificationId = _attested(agreementId, 95, true);
        integ.authorizeIntegrator(creator);

        vm.prank(creator);
        vm.expectRevert("Integrator cannot verify own submission");
        integ.autoVerifyBountySubmission(bountyId, submissionId, verificationId);
    }

    function testAutoVerifyRejectsForeignProviderPerformance() public {
        // Attested accuracy belongs to otherProvider, not the submitter —
        // it must not pay this submission.
        (uint256 bountyId, uint256 submissionId) = _createBountyAndSubmit(95);
        uint256 agreementId = _agreement(otherProvider);
        uint256 verificationId = _attested(agreementId, 95, true);

        vm.prank(integrator);
        vm.expectRevert("Attested performance not from submitter");
        integ.autoVerifyBountySubmission(bountyId, submissionId, verificationId);
    }

    function testHandlePerformanceVerifiedRejectsSubmitterIntegrator() public {
        (uint256 bountyId, uint256 submissionId) = _createBountyAndSubmit(85);
        bytes32 perfHash = _submissionHash(submissionId);

        uint256 agreementId = _agreement(submitter);
        uint256 verificationId = _attested(agreementId, 95, true);

        vm.prank(integrator);
        integ.mapPerformanceToBounty(perfHash, bountyId, submissionId);

        integ.authorizeIntegrator(submitter);
        vm.prank(submitter);
        vm.expectRevert("Integrator cannot verify own submission");
        integ.handlePerformanceVerified(verificationId, perfHash);
    }

    function testProcessMappingFailsForParticipantIntegrator() public {
        // Same guard on the batch/mapping path: the integrator that IS the
        // submitter cannot drive its own submission to VERIFIED — the
        // mapping lands FAILED instead.
        (uint256 bountyId, uint256 submissionId) = _createBountyAndSubmit(95);
        bytes32 perfHash = _submissionHash(submissionId);

        integ.authorizeIntegrator(submitter);
        vm.prank(submitter);
        uint256 mappingId = integ.mapPerformanceToBounty(perfHash, bountyId, submissionId);

        (,,, BountyIntegration.IntegrationStatus status,,,) = integ.getPerformanceMapping(mappingId);
        assertEq(uint256(status), uint256(BountyIntegration.IntegrationStatus.FAILED));

        (,,,,,, AgentBounty.SubmissionStatus st,) = bounty.getSubmission(submissionId);
        assertEq(uint256(st), uint256(AgentBounty.SubmissionStatus.PENDING));
    }

    function _submissionHash(uint256 submissionId) internal view returns (bytes32) {
        (, , bytes32 h, , , , ,) = bounty.getSubmission(submissionId);
        return h;
    }
}
