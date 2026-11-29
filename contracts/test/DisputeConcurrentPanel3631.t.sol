// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/DisputeResolution.sol";
import "../contracts/AIPowerRental.sol";
import "../contracts/ZKReceiptVerifier.sol";
import "../contracts/Groth16Verifier.sol";
import "../contracts/AIToken.sol";

/// #3631 pins: fileDispute accepted unlimited concurrent panel disputes
/// per agreement in ANY agreement status. Each got its own panel and
/// deadline; whichever resolved first drove the rental payout while
/// agreementDisputes pointed at the last-filed — lookups landed on the
/// wrong dispute and the other panel's decision was moot. Now: the
/// rental must be Disputed, and at most one UNRESOLVED panel dispute may
/// exist per agreement.
contract DisputeConcurrentPanel3631Test is Test {
    DisputeResolution disputes_;
    AIPowerRental rental;
    AIToken token;
    address provider = makeAddr("provider");
    address consumer = makeAddr("consumer");
    address arb1 = makeAddr("arb1");
    address arb2 = makeAddr("arb2");
    address arb3 = makeAddr("arb3");
    uint256 agreementId;
    uint256 undisputedAgreementId;

    function setUp() public {
        token = new AIToken(0);
        vm.warp(block.timestamp + 2 days);
        ZKReceiptVerifier zkv = new ZKReceiptVerifier();
        Groth16Verifier g16 = new Groth16Verifier();
        rental = new AIPowerRental(address(token), address(zkv), address(g16));
        rental.authorizeProvider(provider);
        rental.authorizeConsumer(consumer);

        disputes_ = new DisputeResolution(address(rental), address(0xB1), address(0xB2));
        disputes_.authorizeArbitrator(arb1, 100);
        disputes_.authorizeArbitrator(arb2, 100);
        disputes_.authorizeArbitrator(arb3, 100);

        // agreementId: funded, started, rental-disputed (panel-eligible)
        token.mint(consumer, 400e18);
        vm.startPrank(consumer);
        token.approve(address(rental), 400e18);
        vm.stopPrank();
        vm.prank(consumer);
        agreementId = rental.createRental(provider, consumer, 1 days, 100e18, "GPU", 1);
        vm.prank(provider);
        rental.acceptAgreement(agreementId);
        vm.startPrank(consumer);
        rental.startRental(agreementId);
        vm.stopPrank();
        vm.prank(provider);
        rental.disputeRental(agreementId, "bad service");

        // undisputedAgreementId: active but never disputed
        vm.prank(consumer);
        undisputedAgreementId = rental.createRental(provider, consumer, 1 days, 100e18, "GPU", 1);
        vm.prank(provider);
        rental.acceptAgreement(undisputedAgreementId);
        vm.startPrank(consumer);
        rental.startRental(undisputedAgreementId);
        vm.stopPrank();

        rental.transferOwnership(address(disputes_));
    }

    function _file(uint256 aid, address initiator, address respondent) internal returns (uint256) {
        vm.prank(initiator);
        return disputes_.fileDispute(aid, respondent, DisputeResolution.DisputeType.ServiceQuality, "r", keccak256("e"));
    }

    function _resolve(uint256 disputeId) internal {
        address[] memory arbs = new address[](3);
        arbs[0] = arb1; arbs[1] = arb2; arbs[2] = arb3;
        disputes_.assignArbitrators(disputeId, arbs);
        vm.prank(arb1);
        disputes_.submitArbitrationVote(disputeId, true, 60, "a");
        vm.prank(arb2);
        disputes_.submitArbitrationVote(disputeId, true, 60, "b");
        vm.prank(arb3);
        disputes_.submitArbitrationVote(disputeId, false, 60, "c");
    }

    /// The headline repro (E15): provider and consumer could each open a
    /// panel dispute on the same agreement; agreementDisputes flipped to
    /// the second while the first still raced for the escrow.
    function test_SecondPanelDisputeRejectedWhileOpen() public {
        _file(agreementId, provider, consumer);

        // the other participant cannot open a concurrent panel dispute
        vm.prank(consumer);
        vm.expectRevert("Open dispute already exists for agreement");
        disputes_.fileDispute(agreementId, provider, DisputeResolution.DisputeType.ServiceQuality, "r2", keccak256("e2"));

        // and the same participant cannot either
        vm.prank(provider);
        vm.expectRevert("Open dispute already exists for agreement");
        disputes_.fileDispute(agreementId, consumer, DisputeResolution.DisputeType.Payment, "r3", keccak256("e3"));
    }

    /// Panel disputes arbitrate rental disputes — an agreement whose
    /// deposit is not Disputed has nothing to decide.
    function test_FileDisputeRequiresDisputedAgreement() public {
        vm.prank(provider);
        vm.expectRevert("Agreement not disputed");
        disputes_.fileDispute(undisputedAgreementId, consumer, DisputeResolution.DisputeType.ServiceQuality, "r", keccak256("e"));
    }

    /// "While one is unresolved" — once the panel dispute resolves, a new
    /// dispute on the same (still Disputed-status) agreement may file.
    function test_NewDisputeAllowedAfterResolution() public {
        uint256 d0 = _file(agreementId, provider, consumer);
        _resolve(d0);

        uint256 d1 = _file(agreementId, consumer, provider);
        assertEq(d1, 1);
        assertEq(disputes_.agreementDisputes(agreementId), d1);
    }
}
