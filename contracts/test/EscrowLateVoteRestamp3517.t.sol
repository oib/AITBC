// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/EscrowService.sol";
import "../contracts/AIPowerRental.sol";
import "../contracts/PaymentProcessor.sol";
import "../contracts/ZKReceiptVerifier.sol";
import "../contracts/Groth16Verifier.sol";
import "../contracts/AIToken.sol";

/// #3517 pins: verifyCondition re-stamped finalVerificationTime on every
/// panel vote after the threshold was met — each late oracle pushed the
/// beneficiary's release out by up to the full oracleVerificationDelay.
/// The met latch now gates the stamp: verdicts still record, but only the
/// first majority-met vote sets the release clock.
contract EscrowLateVoteRestamp3517Test is Test {
    AIToken token;
    AIPowerRental rental;
    PaymentProcessor processor;
    EscrowService escrow;

    address depositor = makeAddr("depositor");
    address beneficiary = makeAddr("beneficiary");
    address oracle1 = makeAddr("oracle1");
    address oracle2 = makeAddr("oracle2");
    address oracle3 = makeAddr("oracle3");

    uint256 constant AMOUNT = 1e18;

    function setUp() public {
        token = new AIToken(0);
        vm.warp(block.timestamp + 2 days); // AIToken MINTING_COOLDOWN is 1 day
        ZKReceiptVerifier zkv = new ZKReceiptVerifier();
        Groth16Verifier g16 = new Groth16Verifier();
        rental = new AIPowerRental(address(token), address(zkv), address(g16));
        processor = new PaymentProcessor(address(token), address(rental));
        escrow = new EscrowService(address(token), address(rental), address(processor));

        token.mint(depositor, 100e18);
        vm.prank(depositor);
        token.approve(address(escrow), 100e18);

        escrow.authorizeOracle(oracle1);
        escrow.authorizeOracle(oracle2);
        escrow.authorizeOracle(oracle3);
    }

    function _panel3() internal view returns (address[] memory p) {
        p = new address[](3);
        p[0] = oracle1;
        p[1] = oracle2;
        p[2] = oracle3;
    }

    function _finalTime(uint256 id) internal view returns (uint256) {
        (, , , , , , , , , uint256 finalTime) = escrow.conditionalReleases(id);
        return finalTime;
    }

    /// Headline pin: threshold=2, three-oracle panel. oracle1+oracle2 met
    /// the condition at T; oracle3's late vote half an hour later must not
    /// move the release clock. Dies unfixed (finalTime re-stamps to T+30m).
    function test_LateVoteDoesNotRestampReleaseTime() public {
        vm.prank(depositor);
        uint256 id = escrow.createEscrow(
            beneficiary,
            address(0),
            AMOUNT,
            EscrowService.EscrowType.Conditional,
            EscrowService.ReleaseCondition.OracleVerified,
            0,
            "late vote pin"
        );
        escrow.assignMultipleOracles(id, _panel3());
        vm.prank(depositor);
        escrow.setReleaseCondition(id, keccak256("perf"), address(0), "proof");

        vm.prank(oracle1);
        escrow.verifyCondition(id, true, 90);
        vm.prank(oracle2);
        escrow.verifyCondition(id, true, 90);
        uint256 stamped = _finalTime(id);
        assertGt(stamped, 0);

        // A late vote arrives after the threshold — the tally records it,
        // but the release clock must not move.
        vm.warp(block.timestamp + 30 minutes);
        vm.prank(oracle3);
        escrow.verifyCondition(id, false, 50);

        assertEq(_finalTime(id), stamped);
    }

    /// The release itself is bounded by the FIRST met stamp: after the
    /// delay from that stamp the beneficiary can release even though a
    /// late vote landed inside the window.
    function test_ReleaseNotExtendedByLateVote() public {
        vm.prank(depositor);
        uint256 id = escrow.createEscrow(
            beneficiary,
            address(0),
            AMOUNT,
            EscrowService.EscrowType.Conditional,
            EscrowService.ReleaseCondition.OracleVerified,
            0,
            "release pin"
        );
        escrow.assignMultipleOracles(id, _panel3());
        vm.prank(depositor);
        escrow.setReleaseCondition(id, keccak256("perf"), address(0), "proof");

        vm.prank(oracle1);
        escrow.verifyCondition(id, true, 90);
        vm.prank(oracle2);
        escrow.verifyCondition(id, true, 90);

        vm.warp(block.timestamp + 30 minutes);
        vm.prank(oracle3);
        escrow.verifyCondition(id, false, 50);

        // oracleVerificationDelay is 1h from the FIRST met stamp — 30m of
        // it remains; a re-stamp would push release an hour out instead.
        vm.warp(block.timestamp + 31 minutes);
        vm.prank(beneficiary);
        escrow.releaseEscrow(id, "verified");
        assertEq(token.balanceOf(beneficiary), AMOUNT);
    }
}
