// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/EscrowService.sol";
import "../contracts/AIPowerRental.sol";
import "../contracts/PaymentProcessor.sol";
import "../contracts/ZKReceiptVerifier.sol";
import "../contracts/Groth16Verifier.sol";
import "../contracts/AIToken.sol";

/// #3524 pins: EscrowService tracking state was dead or unreliable.
///   - pendingReleases was declared but never written or read (removed).
///   - activeEscrows was append-only, so getActiveEscrows' underlying array
///     grew without bound; it is now swap-pruned on the terminal transition.
///   - conditionEscrows was keyed by the condition hash alone
///     (last-writer-wins across escrows); it is now keyed per escrow.
contract EscrowTrackingState3524Test is Test {
    AIToken token;
    AIPowerRental rental;
    PaymentProcessor processor;
    EscrowService escrow;

    address depositor = makeAddr("depositor");
    address beneficiary = makeAddr("beneficiary");
    address oracle = makeAddr("oracle");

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

        escrow.authorizeOracle(oracle);
    }

    function _create() internal returns (uint256 id) {
        vm.prank(depositor);
        id = escrow.createEscrow(
            beneficiary,
            address(0),
            AMOUNT,
            EscrowService.EscrowType.Standard,
            EscrowService.ReleaseCondition.Manual,
            0,
            "pin"
        );
    }

    /// Headline pin 1: releasing an escrow must prune it from the raw
    /// activeEscrows array. Pre-fix the array was append-only: after the
    /// release, activeEscrows(0) still returned the settled id and
    /// activeEscrows(1) still resolved. Dies on value mismatch unfixed.
    function test_ActiveEscrowsPrunedOnRelease() public {
        uint256 id0 = _create();
        uint256 id1 = _create();

        vm.prank(depositor);
        escrow.releaseEscrow(id0, "done");

        // Swap-remove: the surviving escrow moves into the freed slot.
        assertEq(escrow.activeEscrows(0), id1);
        vm.expectRevert();
        escrow.activeEscrows(1);

        uint256[] memory active = escrow.getActiveEscrows();
        assertEq(active.length, 1);
        assertEq(active[0], id1);
    }

    /// Headline pin 2: the refund path prunes too — every terminal
    /// transition must shrink the tracking array, not just release.
    function test_ActiveEscrowsPrunedOnRefund() public {
        uint256 id0 = _create();
        uint256 id1 = _create();

        vm.prank(depositor);
        escrow.refundEscrow(id0, "depositor changes mind");

        assertEq(escrow.activeEscrows(0), id1);
        vm.expectRevert();
        escrow.activeEscrows(1);
    }

    /// The prune must not eat live escrows: with three created and the
    /// middle one settled, the other two stay active and addressable.
    function test_PruneLeavesOtherEscrowsActive() public {
        uint256 id0 = _create();
        uint256 id1 = _create();
        uint256 id2 = _create();

        vm.prank(depositor);
        escrow.releaseEscrow(id1, "middle done");

        uint256[] memory active = escrow.getActiveEscrows();
        assertEq(active.length, 2);
        assertTrue(active[0] == id0 || active[0] == id2);
        assertTrue(active[1] == id0 || active[1] == id2);

        // Both survivors are still releasable — the index bookkeeping did
        // not corrupt their positions.
        vm.prank(depositor);
        escrow.releaseEscrow(id0, "first done");
        vm.prank(depositor);
        escrow.releaseEscrow(id2, "last done");
        assertEq(escrow.getActiveEscrows().length, 0);
    }

    /// Headline pin 3: conditionEscrows is keyed per escrow. Two escrows
    /// sharing one condition hash must each retain their entry — the old
    /// bytes32=>uint256 map was last-writer-wins. Queried via staticcall so
    /// the pin compiles against either getter signature and dies on the
    /// unfixed contract at runtime.
    function test_ConditionEscrowsKeyedPerEscrow() public {
        bytes32 cond = keccak256("shared-condition");

        vm.prank(depositor);
        uint256 id0 = escrow.createEscrow(
            beneficiary, address(0), AMOUNT,
            EscrowService.EscrowType.Standard,
            EscrowService.ReleaseCondition.OracleVerified,
            0, "pin"
        );
        vm.prank(depositor);
        uint256 id1 = escrow.createEscrow(
            beneficiary, address(0), AMOUNT,
            EscrowService.EscrowType.Standard,
            EscrowService.ReleaseCondition.OracleVerified,
            0, "pin"
        );
        vm.prank(depositor);
        escrow.setReleaseCondition(id0, cond, oracle, "data");
        vm.prank(depositor);
        escrow.setReleaseCondition(id1, cond, oracle, "data");

        (bool ok0, bytes memory d0) = address(escrow).staticcall(
            abi.encodeWithSignature("conditionEscrows(uint256)", id0));
        (bool ok1, bytes memory d1) = address(escrow).staticcall(
            abi.encodeWithSignature("conditionEscrows(uint256)", id1));

        assertTrue(ok0 && ok1);
        assertEq(abi.decode(d0, (bytes32)), cond);
        assertEq(abi.decode(d1, (bytes32)), cond);
    }
}
