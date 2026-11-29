// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../../contracts/DisputeResolution.sol";
import "../../contracts/AIPowerRental.sol";
import "../../contracts/ZKReceiptVerifier.sol";
import "../../contracts/Groth16Verifier.sol";
import "../../contracts/AIToken.sol";

contract DisputeResolutionFuzzTest is Test {
    DisputeResolution public disputes_;
    AIPowerRental public rental;
    AIToken public token;
    address public owner;
    address public provider;
    address public consumer;
    address public arb1;
    address public arb2;
    address public arb3;
    uint256 public agreementId;

    function setUp() public {
        owner = address(this);
        provider = makeAddr("provider");
        consumer = makeAddr("consumer");
        arb1 = makeAddr("arb1");
        arb2 = makeAddr("arb2");
        arb3 = makeAddr("arb3");

        token = new AIToken(0);
        vm.warp(block.timestamp + 2 days); // AIToken minting cooldown
        ZKReceiptVerifier zkVerifier = new ZKReceiptVerifier();
        Groth16Verifier groth16Verifier = new Groth16Verifier();
        rental = new AIPowerRental(address(token), address(zkVerifier), address(groth16Verifier));
        rental.authorizeProvider(provider);
        rental.authorizeConsumer(consumer);

        vm.prank(consumer);
        agreementId = rental.createRental(provider, consumer, 1 days, 100e18, "GPU", 1);

        // #3631: fileDispute now requires the rental to be Disputed —
        // drive the agreement through accept/start/dispute first.
        token.mint(consumer, 200e18);
        vm.startPrank(consumer);
        token.approve(address(rental), 200e18);
        vm.stopPrank();
        vm.prank(provider);
        rental.acceptAgreement(agreementId);
        vm.startPrank(consumer);
        rental.startRental(agreementId);
        vm.stopPrank();
        vm.prank(provider);
        rental.disputeRental(agreementId, "bad service");

        disputes_ = new DisputeResolution(address(rental));

        disputes_.authorizeArbitrator(arb1, 100);
        disputes_.authorizeArbitrator(arb2, 100);
        disputes_.authorizeArbitrator(arb3, 100);
    }

    function _file() internal returns (uint256 disputeId) {
        vm.prank(provider);
        disputeId = disputes_.fileDispute(
            agreementId, consumer, DisputeResolution.DisputeType.ServiceQuality, "bad service", keccak256("e")
        );
    }

    function _fileAndAssign() internal returns (uint256 disputeId) {
        disputeId = _file();
        address[] memory arbs = new address[](3);
        arbs[0] = arb1;
        arbs[1] = arb2;
        arbs[2] = arb3;
        disputes_.assignArbitrators(disputeId, arbs);
    }

    /// Evidence can only be filed while the dispute is Filed/
    /// EvidenceSubmitted — i.e. BEFORE a panel is assigned (#3633 tests
    /// need evidence + panel, so file and submit first, then assign).
    function _fileSubmitEvidence() internal returns (uint256 disputeId) {
        disputeId = _file();
        vm.prank(provider);
        disputes_.submitEvidence(disputeId, "Documents", "x");
    }

    function _assignDefaultPanel(uint256 disputeId) internal {
        address[] memory arbs = new address[](3);
        arbs[0] = arb1;
        arbs[1] = arb2;
        arbs[2] = arb3;
        disputes_.assignArbitrators(disputeId, arbs);
    }

    // ---------- fileDispute ----------

    function testFuzz_FileDispute(bool byProvider, string calldata reason, bytes32 evidenceHash) public {
        vm.assume(bytes(reason).length > 0 && bytes(reason).length <= 128);

        address initiator = byProvider ? provider : consumer;
        address respondent = byProvider ? consumer : provider;

        vm.prank(initiator);
        uint256 disputeId = disputes_.fileDispute(
            agreementId, respondent, DisputeResolution.DisputeType.Payment, reason, evidenceHash
        );

        assertEq(disputeId, 0);
        (, , address dInitiator, address dRespondent, DisputeResolution.DisputeStatus dStatus, , , , , , ) = disputes_.getDispute(disputeId);
        (uint256 dEvidenceDeadline, , , , , ) = disputes_.getDisputeDeadlines(disputeId);
        assertEq(dInitiator, initiator);
        assertEq(dRespondent, respondent);
        assertEq(uint256(dStatus), uint256(DisputeResolution.DisputeStatus.Filed));
        assertEq(dEvidenceDeadline, block.timestamp + 3 days);
        assertEq(disputes_.userDisputes(initiator, 0), disputeId);
        assertEq(disputes_.userDisputes(respondent, 0), disputeId);
        assertEq(disputes_.agreementDisputes(agreementId), disputeId);
    }

    function testFuzz_FileDisputeRejectsZeroRespondent() public {
        vm.prank(provider);
        vm.expectRevert("Invalid respondent");
        disputes_.fileDispute(agreementId, address(0), DisputeResolution.DisputeType.Payment, "r", bytes32(0));
    }

    function testFuzz_FileDisputeRejectsSelf() public {
        vm.prank(provider);
        vm.expectRevert("Cannot dispute yourself");
        disputes_.fileDispute(agreementId, provider, DisputeResolution.DisputeType.Payment, "r", bytes32(0));
    }

    function testFuzz_FileDisputeRejectsEmptyReason() public {
        vm.prank(provider);
        vm.expectRevert("Reason required");
        disputes_.fileDispute(agreementId, consumer, DisputeResolution.DisputeType.Payment, "", bytes32(0));
    }

    function testFuzz_FileDisputeRejectsInvalidAgreement(uint256 badAgreementId) public {
        vm.assume(badAgreementId != agreementId);

        // AIPowerRental.getRentalAgreement itself reverts for unknown ids,
        // before the dispute contract's own "Invalid agreement" check.
        vm.prank(provider);
        vm.expectRevert("Agreement does not exist");
        disputes_.fileDispute(badAgreementId, consumer, DisputeResolution.DisputeType.Payment, "r", bytes32(0));
    }

    function testFuzz_FileDisputeRejectsNonParticipant(address caller) public {
        vm.assume(caller != provider && caller != consumer);

        vm.prank(caller);
        vm.expectRevert("Not agreement participant");
        disputes_.fileDispute(agreementId, consumer, DisputeResolution.DisputeType.Payment, "r", bytes32(0));
    }

    function testFuzz_FileDisputeRejectsWrongRespondent(address wrongRespondent) public {
        vm.assume(wrongRespondent != address(0) && wrongRespondent != consumer && wrongRespondent != provider);

        vm.prank(provider);
        vm.expectRevert("Respondent not in agreement");
        disputes_.fileDispute(agreementId, wrongRespondent, DisputeResolution.DisputeType.Payment, "r", bytes32(0));
    }

    // ---------- evidence ----------

    function testFuzz_SubmitEvidence(bool byInitiator, string calldata data) public {
        vm.assume(bytes(data).length <= 256);
        uint256 disputeId = _file();

        address submitter = byInitiator ? provider : consumer;
        vm.prank(submitter);
        disputes_.submitEvidence(disputeId, "Documents", data);

        DisputeResolution.Evidence[] memory ev = disputes_.getDisputeEvidence(disputeId);
        assertEq(ev.length, 1);
        assertEq(ev[0].submitter, submitter);
        (, , , , DisputeResolution.DisputeStatus dStatus, , , , , , ) = disputes_.getDispute(disputeId);
        assertEq(uint256(dStatus), uint256(DisputeResolution.DisputeStatus.EvidenceSubmitted));
    }

    function testFuzz_SubmitEvidenceRejectsNonParticipant(address caller) public {
        vm.assume(caller != provider && caller != consumer);
        uint256 disputeId = _file();

        vm.prank(caller);
        vm.expectRevert("Not dispute participant");
        disputes_.submitEvidence(disputeId, "Documents", "x");
    }

    function testFuzz_SubmitEvidenceRejectsAfterDeadline() public {
        uint256 disputeId = _file();

        vm.warp(block.timestamp + 3 days + 1);
        vm.prank(provider);
        vm.expectRevert("Deadline passed");
        disputes_.submitEvidence(disputeId, "Documents", "x");
    }

    function testFuzz_VerifyEvidenceOnlyArbitrator(address caller) public {
        vm.assume(caller != arb1 && caller != arb2 && caller != arb3);
        uint256 disputeId = _file();

        vm.prank(provider);
        disputes_.submitEvidence(disputeId, "Documents", "x");

        vm.prank(caller);
        vm.expectRevert("Not authorized arbitrator");
        disputes_.verifyEvidence(disputeId, 0, true, 80);
    }

    function testFuzz_VerifyEvidence(uint256 score) public {
        vm.assume(score <= 100); // #3633: scores are bounded 0-100
        uint256 disputeId = _fileSubmitEvidence();
        _assignDefaultPanel(disputeId);

        vm.prank(arb1);
        disputes_.verifyEvidence(disputeId, 0, true, score);

        DisputeResolution.Evidence[] memory ev = disputes_.getDisputeEvidence(disputeId);
        assertTrue(ev[0].isValid);
        assertEq(ev[0].verificationScore, score);
        assertEq(ev[0].verifiedBy, arb1);
    }

    // ---------- #3633 pins: panel-gated evidence scoring, bounded score,
    //          re-authorization keeps one list entry and the stats ----------

    /// An authorized arbitrator who is NOT on the dispute's panel cannot
    /// score its evidence — pre-fix any authorized arbitrator could.
    function test_VerifyEvidenceRequiresPanelMembership() public {
        address arb4 = makeAddr("arb4");
        disputes_.authorizeArbitrator(arb4, 100);

        uint256 disputeId = _fileSubmitEvidence();
        _assignDefaultPanel(disputeId);

        vm.prank(arb4);
        vm.expectRevert("Arbitrator not assigned");
        disputes_.verifyEvidence(disputeId, 0, true, 80);
    }

    /// Panel membership is per-dispute: arb1 sits on dispute 0's panel but
    /// must not score evidence on a second agreement's dispute whose
    /// panel excludes it.
    function test_VerifyEvidencePanelIsPerDispute() public {
        _fileAndAssign(); // dispute 0: panel arb1, arb2, arb3 (no evidence needed)

        // Second agreement driven to Disputed (fileDispute requires it
        // and allows only one unresolved panel dispute per agreement).
        vm.warp(block.timestamp + 1 days + 1);
        token.mint(consumer, 200e18);
        vm.prank(consumer);
        uint256 agreementId2 = rental.createRental(provider, consumer, 1 days, 100e18, "GPU", 1);
        vm.startPrank(consumer);
        token.approve(address(rental), 200e18);
        vm.stopPrank();
        vm.prank(provider);
        rental.acceptAgreement(agreementId2);
        vm.startPrank(consumer);
        rental.startRental(agreementId2);
        vm.stopPrank();
        vm.prank(provider);
        rental.disputeRental(agreementId2, "bad service");

        address arb4 = makeAddr("arb4");
        address arb5 = makeAddr("arb5");
        disputes_.authorizeArbitrator(arb4, 100);
        disputes_.authorizeArbitrator(arb5, 100);

        vm.prank(provider);
        uint256 disputeId = disputes_.fileDispute(
            agreementId2, consumer, DisputeResolution.DisputeType.ServiceQuality, "bad service", keccak256("e2")
        );
        vm.prank(provider);
        disputes_.submitEvidence(disputeId, "Documents", "x");
        address[] memory arbs = new address[](3);
        arbs[0] = arb2;
        arbs[1] = arb4;
        arbs[2] = arb5;
        disputes_.assignArbitrators(disputeId, arbs);

        vm.prank(arb1);
        vm.expectRevert("Arbitrator not assigned");
        disputes_.verifyEvidence(disputeId, 0, true, 80);
    }

    /// Scores are a 0-100 scale — an unbounded score let one verification
    /// outweigh the whole panel's evidence.
    function test_VerifyEvidenceRejectsScoreAbove100() public {
        uint256 disputeId = _fileSubmitEvidence();
        _assignDefaultPanel(disputeId);

        vm.prank(arb1);
        vm.expectRevert("Score exceeds 100");
        disputes_.verifyEvidence(disputeId, 0, true, 101);
    }

    /// Re-authorizing a revoked arbitrator must keep a single entry in
    /// authorizedArbitratorList and preserve totalDisputes /
    /// successfulResolutions — pre-fix it pushed a duplicate and zeroed
    /// the record.
    function test_ReauthorizeKeepsSingleEntryAndStats() public {
        uint256 disputeId = _fileAndAssign();

        // One vote bumps arb1.totalDisputes to 1 (not all three vote, so
        // the dispute stays in arbitration).
        vm.prank(arb1);
        disputes_.submitArbitrationVote(disputeId, true, 80, "looks right");
        assertEq(disputes_.getArbitrator(arb1).totalDisputes, 1);

        disputes_.revokeArbitrator(arb1, "misconduct");
        disputes_.authorizeArbitrator(arb1, 90);

        // Still exactly the three setup arbitrators — a duplicate list
        // entry would surface as a fourth active arbitrator.
        assertEq(disputes_.getAuthorizedArbitrators().length, 3);
        DisputeResolution.Arbitrator memory a = disputes_.getArbitrator(arb1);
        assertEq(a.totalDisputes, 1);
        assertEq(a.reputationScore, 90);
        assertEq(uint256(a.status), uint256(DisputeResolution.ArbitratorStatus.Active));
        assertTrue(disputes_.authorizedArbitrators(arb1));
    }

    // ---------- arbitrators ----------

    function testFuzz_AuthorizeArbitratorOnlyOwner(address caller, address target) public {
        vm.assume(caller != owner);
        vm.assume(target != address(0));

        vm.prank(caller);
        vm.expectRevert("Ownable: caller is not the owner");
        disputes_.authorizeArbitrator(target, 50);
    }

    function testFuzz_AuthorizeArbitratorRejectsDuplicate() public {
        vm.expectRevert("Arbitrator already authorized");
        disputes_.authorizeArbitrator(arb1, 50);
    }

    function testFuzz_RevokeArbitrator(address target) public {
        vm.assume(target != address(0) && target != arb1 && target != arb2 && target != arb3);

        disputes_.authorizeArbitrator(target, 50);
        disputes_.revokeArbitrator(target, "misconduct");

        assertFalse(disputes_.authorizedArbitrators(target));
        DisputeResolution.Arbitrator memory a = disputes_.getArbitrator(target);
        assertEq(uint256(a.status), uint256(DisputeResolution.ArbitratorStatus.Suspended));
    }

    function testFuzz_RevokeArbitratorRejectsUnknown(address target) public {
        vm.assume(target != arb1 && target != arb2 && target != arb3);

        vm.expectRevert("Arbitrator not authorized");
        disputes_.revokeArbitrator(target, "n/a");
    }

    function testFuzz_AssignArbitratorsOnlyOwner(address caller) public {
        vm.assume(caller != owner);
        uint256 disputeId = _file();

        address[] memory arbs = new address[](3);
        arbs[0] = arb1;
        arbs[1] = arb2;
        arbs[2] = arb3;

        vm.prank(caller);
        vm.expectRevert("Ownable: caller is not the owner");
        disputes_.assignArbitrators(disputeId, arbs);
    }

    function testFuzz_AssignArbitratorsRejectsBadCount(uint8 count) public {
        count = uint8(bound(count, 0, 10));
        vm.assume(count < 3 || count > 5);
        uint256 disputeId = _file();

        address[] memory arbs = new address[](count);
        for (uint256 i = 0; i < count; i++) {
            arbs[i] = address(uint160(0x100 + i));
        }

        vm.expectRevert("Invalid arbitrator count");
        disputes_.assignArbitrators(disputeId, arbs);
    }

    function testFuzz_AssignArbitratorsRejectsUnauthorized(address unauthorized) public {
        vm.assume(unauthorized != arb1 && unauthorized != arb2 && unauthorized != arb3);
        vm.assume(unauthorized != provider && unauthorized != consumer);
        uint256 disputeId = _file();

        address[] memory arbs = new address[](3);
        arbs[0] = arb1;
        arbs[1] = arb2;
        arbs[2] = unauthorized;

        vm.expectRevert("Arbitrator not authorized");
        disputes_.assignArbitrators(disputeId, arbs);
    }

    function testFuzz_AssignArbitratorsRejectsConflictOfInterest() public {
        uint256 disputeId = _file();

        disputes_.authorizeArbitrator(provider, 10);
        address[] memory arbs = new address[](3);
        arbs[0] = arb1;
        arbs[1] = arb2;
        arbs[2] = provider; // initiator is a party

        vm.expectRevert("Conflict of interest");
        disputes_.assignArbitrators(disputeId, arbs);
    }

    function testFuzz_AssignArbitratorsTransitionsStatus() public {
        uint256 disputeId = _fileAndAssign();

        (, , , , DisputeResolution.DisputeStatus dStatus, , , , , , ) = disputes_.getDispute(disputeId);
        (, , , uint256 dArbitratorCount, , ) = disputes_.getDisputeDeadlines(disputeId);
        assertEq(dArbitratorCount, 3);
        assertEq(uint256(dStatus), uint256(DisputeResolution.DisputeStatus.ArbitrationInProgress));
        assertEq(disputes_.getArbitratorDisputes(arb1).length, 1);
    }

    // ---------- voting ----------

    function testFuzz_SubmitVoteRejectsUnassignedArbitrator(address unassigned) public {
        vm.assume(unassigned != address(0));
        vm.assume(unassigned != arb1 && unassigned != arb2 && unassigned != arb3);
        uint256 disputeId = _fileAndAssign();

        disputes_.authorizeArbitrator(unassigned, 10);
        vm.prank(unassigned);
        vm.expectRevert("Arbitrator not assigned");
        disputes_.submitArbitrationVote(disputeId, true, 80, "ok");
    }

    function testFuzz_SubmitVoteRejectsDoubleVote() public {
        uint256 disputeId = _fileAndAssign();

        vm.startPrank(arb1);
        disputes_.submitArbitrationVote(disputeId, true, 80, "first");
        vm.expectRevert("Already voted");
        disputes_.submitArbitrationVote(disputeId, true, 80, "second");
        vm.stopPrank();
    }

    function testFuzz_ResolutionInitiatorWins() public {
        uint256 disputeId = _fileAndAssign();

        vm.prank(arb1);
        disputes_.submitArbitrationVote(disputeId, true, 90, "yes");
        vm.prank(arb2);
        disputes_.submitArbitrationVote(disputeId, true, 90, "yes");
        vm.prank(arb3);
        disputes_.submitArbitrationVote(disputeId, false, 50, "no");

        (, , , , DisputeResolution.DisputeStatus dStatus, , , , , uint256 dResolutionAmount, address dWinner) = disputes_.getDispute(disputeId);
        assertEq(uint256(dStatus), uint256(DisputeResolution.DisputeStatus.Resolved));
        assertEq(dWinner, provider); // initiator
        assertEq(dResolutionAmount, 100e18);
    }

    function testFuzz_ResolutionRespondentWins() public {
        uint256 disputeId = _fileAndAssign();

        vm.prank(arb1);
        disputes_.submitArbitrationVote(disputeId, false, 90, "no");
        vm.prank(arb2);
        disputes_.submitArbitrationVote(disputeId, false, 90, "no");
        vm.prank(arb3);
        disputes_.submitArbitrationVote(disputeId, true, 50, "yes");

        (, , , , , , , , , uint256 dResolutionAmount, address dWinner) = disputes_.getDispute(disputeId);
        assertEq(dWinner, consumer); // respondent
        // The escrowed price goes to the winner either way (#1108 rework) —
        // 0 here stranded the escrow on a resolved record.
        assertEq(dResolutionAmount, 100e18);
    }

    function testFuzz_VoteRejectsWrongStatus() public {
        uint256 disputeId = _file(); // Filed, not ArbitrationInProgress

        vm.prank(arb1);
        vm.expectRevert("Invalid dispute status");
        disputes_.submitArbitrationVote(disputeId, true, 80, "ok");
    }

    // ---------- escalation ----------

    function testFuzz_EscalateOnlyAfterResolved() public {
        uint256 disputeId = _fileAndAssign();

        vm.expectRevert("Cannot escalate unresolved dispute");
        disputes_.escalateDispute(disputeId, "appeal");
    }

    function testFuzz_EscalateResolvedDispute() public {
        uint256 disputeId = _fileAndAssign();

        vm.prank(arb1);
        disputes_.submitArbitrationVote(disputeId, true, 90, "y");
        vm.prank(arb2);
        disputes_.submitArbitrationVote(disputeId, true, 90, "y");
        vm.prank(arb3);
        disputes_.submitArbitrationVote(disputeId, false, 50, "n");

        disputes_.escalateDispute(disputeId, "appeal");

        (, , , , DisputeResolution.DisputeStatus dStatus, , , , , , ) = disputes_.getDispute(disputeId);
        (, , , , bool dIsEscalated, uint256 dEscalationLevel) = disputes_.getDisputeDeadlines(disputeId);
        assertEq(uint256(dStatus), uint256(DisputeResolution.DisputeStatus.Escalated));
        assertEq(dEscalationLevel, 2);
        assertTrue(dIsEscalated);
    }

    function testFuzz_EscalateOnlyOwner(address caller) public {
        vm.assume(caller != owner);
        uint256 disputeId = _fileAndAssign();

        vm.prank(caller);
        vm.expectRevert("Ownable: caller is not the owner");
        disputes_.escalateDispute(disputeId, "appeal");
    }

    // ---------- views ----------

    function testFuzz_GetDisputeRejectsInvalidId(uint256 disputeId) public {
        vm.assume(disputeId >= disputes_.disputeCounter());

        vm.expectRevert("Dispute does not exist");
        disputes_.getDispute(disputeId);
    }

    function testFuzz_GetActiveDisputes() public {
        _file();
        uint256[] memory active = disputes_.getActiveDisputes();
        assertEq(active.length, 1);
        assertEq(active[0], 0);
    }

    function testFuzz_PauseBlocksFiling() public {
        disputes_.pause();

        vm.prank(provider);
        vm.expectRevert("Pausable: paused");
        disputes_.fileDispute(agreementId, consumer, DisputeResolution.DisputeType.Payment, "r", bytes32(0));
        disputes_.unpause();
    }

    // ---------- #3647 pins ----------

    /// The only wired dependency is the rental — a zero address must fail
    /// at construction.
    function test_ConstructorRejectsZeroRental() public {
        vm.expectRevert("aiPowerRental cannot be zero address");
        new DisputeResolution(address(0));
    }

    /// Terminal transitions prune activeDisputes: a fully-voted dispute
    /// resolves and leaves the live set.
    function test_ActiveDisputesPrunedOnResolve() public {
        uint256 disputeId = _fileAndAssign();
        assertEq(disputes_.getActiveDisputes().length, 1);

        vm.prank(arb1);
        disputes_.submitArbitrationVote(disputeId, true, 80, "a");
        vm.prank(arb2);
        disputes_.submitArbitrationVote(disputeId, true, 80, "b");
        vm.prank(arb3);
        disputes_.submitArbitrationVote(disputeId, true, 80, "c");

        (, , , , DisputeResolution.DisputeStatus st, , , , , , ) = disputes_.getDispute(disputeId);
        assertEq(uint256(st), uint256(DisputeResolution.DisputeStatus.Resolved));
        assertEq(disputes_.getActiveDisputes().length, 0);
    }

    /// Same pruning on the no-panel expiry path.
    function test_ActiveDisputesPrunedOnExpire() public {
        _file();
        assertEq(disputes_.getActiveDisputes().length, 1);

        // arbitrationDeadline = filing + evidence(3d) + arbitration(7d).
        vm.warp(block.timestamp + 11 days);
        disputes_.resolveDisputeAfterDeadline(0);

        assertEq(disputes_.getActiveDisputes().length, 0);
    }

    /// Pause used to gate only fileDispute — the fund-moving paths
    /// (vote-driven resolution and deadline resolution both pay the
    /// winner through the rental) now revert while paused.
    function test_PauseBlocksFundMovingPaths() public {
        uint256 disputeId = _fileAndAssign();
        disputes_.pause();

        vm.prank(arb1);
        vm.expectRevert("Pausable: paused");
        disputes_.submitArbitrationVote(disputeId, true, 80, "a");

        // Deadline resolution is gated too — whenNotPaused runs before
        // the status/deadline checks inside.
        vm.expectRevert("Pausable: paused");
        disputes_.resolveDisputeAfterDeadline(disputeId);

        disputes_.unpause();
    }
}
