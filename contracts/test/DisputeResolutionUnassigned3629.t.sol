// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/DisputeResolution.sol";
import "../contracts/AIPowerRental.sol";
import "../contracts/ZKReceiptVerifier.sol";
import "../contracts/Groth16Verifier.sol";
import "../contracts/AIToken.sol";

/**
 * Pins issue #3629:
 *  - resolveDisputeAfterDeadline accepted only ArbitrationInProgress, so
 *    a dispute that was never assigned a panel stayed Filed/
 *    EvidenceSubmitted forever with its escrow record open.
 *  - The fix lets the same permissionless deadline call close those
 *    statuses as Expired once the full window has passed — without a
 *    payout.
 */
contract DisputeResolutionUnassigned3629Test is Test {
    DisputeResolution disputes_;
    AIPowerRental rental;
    AIToken token;
    address provider = makeAddr("provider");
    address consumer = makeAddr("consumer");
    address arb1 = makeAddr("arb1");
    uint256 agreementId;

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

        token.mint(consumer, 200e18);
        vm.prank(consumer);
        agreementId = rental.createRental(provider, consumer, 1 days, 100e18, "GPU", 1);
        vm.startPrank(consumer);
        token.approve(address(rental), 200e18);
        vm.stopPrank();
        vm.prank(provider);
        rental.acceptAgreement(agreementId);
        vm.startPrank(consumer);
        rental.startRental(agreementId);
        rental.disputeRental(agreementId, "bad service");
        vm.stopPrank();

        vm.prank(provider);
        disputes_.fileDispute(agreementId, consumer, DisputeResolution.DisputeType.ServiceQuality, "bad service", keccak256("e"));

        rental.transferOwnership(address(disputes_));
    }

    function _status(uint256 id) internal view returns (DisputeResolution.DisputeStatus) {
        (,, , , DisputeResolution.DisputeStatus st, , , , , , ) = disputes_.getDispute(id);
        return st;
    }

    function test_UnassignedDisputeExpiresAfterDeadline_NoPayout() public {
        // Never assigned a panel — stays Filed.
        assertEq(uint256(_status(0)), uint256(DisputeResolution.DisputeStatus.Filed));

        // Before the full window (evidence 3d + arbitration 7d) it cannot close.
        vm.warp(block.timestamp + 5 days);
        vm.expectRevert("Deadline has not passed");
        disputes_.resolveDisputeAfterDeadline(0);

        // Past arbitrationDeadline (filing + 10 days) any caller may close it.
        vm.warp(block.timestamp + 6 days);
        disputes_.resolveDisputeAfterDeadline(0);

        assertEq(uint256(_status(0)), uint256(DisputeResolution.DisputeStatus.Expired));

        // No payout: no winner, no resolution amount, balances unmoved.
        (, , , , , , , , uint256 filingTime, uint256 resolutionAmount, address winner) = disputes_.getDispute(0);
        assertEq(resolutionAmount, 0);
        assertEq(winner, address(0));
        assertEq(token.balanceOf(provider), 0);
        assertLt(token.balanceOf(consumer), 200e18); // only the escrowed 100e18 left

        // Expired disputes leave the active set.
        uint256[] memory active = disputes_.getActiveDisputes();
        assertEq(active.length, 0);
    }

    function test_EvidenceSubmittedDisputeAlsoExpires() public {
        vm.prank(consumer);
        disputes_.submitEvidence(0, "log", "ipfs://evidence");
        assertEq(uint256(_status(0)), uint256(DisputeResolution.DisputeStatus.EvidenceSubmitted));

        vm.warp(block.timestamp + 11 days);
        disputes_.resolveDisputeAfterDeadline(0);
        assertEq(uint256(_status(0)), uint256(DisputeResolution.DisputeStatus.Expired));
    }

    function test_ResolvedDisputeStillRejectsDeadlineCall() public {
        // Sanity: the ArbitrationInProgress path is unchanged — a dispute
        // that reached Resolved cannot be re-resolved.
        address[] memory arbs = new address[](3);
        arbs[0] = arb1; arbs[1] = makeAddr("arb2"); arbs[2] = makeAddr("arb3");
        disputes_.authorizeArbitrator(arbs[1], 100);
        disputes_.authorizeArbitrator(arbs[2], 100);
        disputes_.assignArbitrators(0, arbs);
        vm.warp(block.timestamp + 11 days);
        disputes_.resolveDisputeAfterDeadline(0);
        assertEq(uint256(_status(0)), uint256(DisputeResolution.DisputeStatus.Resolved));

        vm.expectRevert("Invalid dispute status");
        disputes_.resolveDisputeAfterDeadline(0);
    }
}
