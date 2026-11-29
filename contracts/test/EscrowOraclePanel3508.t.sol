// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/EscrowService.sol";
import "../contracts/AIPowerRental.sol";
import "../contracts/PaymentProcessor.sol";
import "../contracts/ZKReceiptVerifier.sol";
import "../contracts/Groth16Verifier.sol";
import "../contracts/AIToken.sol";

/// #3508 pins: the oracle panel accepted duplicate addresses and let a
/// participant mutate an owner-assigned panel.
///
/// Pre-fix:
///   - assignMultipleOracles pushed _oracles[] verbatim — [o,o,o,o] made
///     one oracle's single verdict count four times in the positiveVotes
///     tally, faking a majority with threshold=1.
///   - setReleaseCondition appended the depositor's oracle to an
///     owner-assigned panel and reset requiredVerifications, so a
///     participant could change a panel the owner had fixed — and could
///     reset a tally that verdicts had already started on.
contract EscrowOraclePanel3508Test is Test {
    AIToken token;
    AIPowerRental rental;
    PaymentProcessor processor;
    EscrowService escrow;

    address depositor = makeAddr("depositor");
    address beneficiary = makeAddr("beneficiary");
    address oracle1 = makeAddr("oracle1");
    address oracle2 = makeAddr("oracle2");
    address oracle3 = makeAddr("oracle3");
    address oracle4 = makeAddr("oracle4");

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
        escrow.authorizeOracle(oracle4);
    }

    function _create() internal returns (uint256 id) {
        vm.prank(depositor);
        id = escrow.createEscrow(
            beneficiary,
            address(0),
            AMOUNT,
            EscrowService.EscrowType.Conditional,
            EscrowService.ReleaseCondition.OracleVerified,
            0,
            "panel pin"
        );
    }

    function _panel(address a, address b, address c, address d)
        internal
        pure
        returns (address[] memory p)
    {
        p = new address[](4);
        p[0] = a;
        p[1] = b;
        p[2] = c;
        p[3] = d;
    }

    /// Headline pin: a duplicated panel let ONE oracle's verdict count
    /// once per array slot. With threshold=1 a single "met" vote scored
    /// positiveVotes=4 > 4/2 and released the escrow — a fake majority.
    /// Post-fix the duplicate panel is rejected outright. Dies on revert
    /// unfixed (the panel is accepted and the escrow pays out).
    function test_DuplicateOracleCannotFakeMajority() public {
        escrow.setOracleVerificationThreshold(1);
        uint256 id = _create();

        // The exploit: four slots, one colluding oracle.
        vm.expectRevert("Duplicate oracle");
        escrow.assignMultipleOracles(id, _panel(oracle1, oracle1, oracle1, oracle1));

        // Panel stays empty — no verdict can be cast at all, let alone
        // fake a majority.
        vm.prank(oracle1);
        vm.expectRevert("Not assigned oracle");
        escrow.verifyCondition(id, true, 90);
        assertEq(token.balanceOf(beneficiary), 0);
    }

    /// Panels are capped like every other bounded list on the contract.
    function test_OraclePanelIsCapped() public {
        uint256 id = _create();
        address[] memory big = new address[](11); // MAX_ORACLE_PANEL is 10
        for (uint256 i; i < big.length; i++) {
            // Reuse authorized addresses is impossible past 4 — the cap
            // check runs before authorization, so any fill works.
            big[i] = oracle1;
        }
        vm.expectRevert("Oracle panel too large");
        escrow.assignMultipleOracles(id, big);
    }

    /// A participant must not extend or replace an owner-assigned panel:
    /// the oracle hint may only name a panel member or nobody.
    /// Dies on revert unfixed (the outsider oracle is appended).
    function test_ParticipantCannotExtendOwnerPanel() public {
        uint256 id = _create();
        address[] memory panel = new address[](2);
        panel[0] = oracle1;
        panel[1] = oracle2;
        escrow.assignMultipleOracles(id, panel);

        // Outsider oracle3 is authorized but not on the owner panel.
        vm.prank(depositor);
        vm.expectRevert("Oracle panel already assigned");
        escrow.setReleaseCondition(id, keccak256("perf"), oracle3, "sneaky");

        // Naming a panel member is fine and appends nothing.
        vm.prank(depositor);
        escrow.setReleaseCondition(id, keccak256("perf"), oracle1, "legit");
    }

    /// Verdicts can be cast before the condition is set (verifyCondition
    /// does not require it) — the depositor's write-once call must not
    /// reset a tally that already started. Dies on revert unfixed
    /// (the in-flight count is wiped to 0).
    function test_ParticipantCannotResetStartedTally() public {
        uint256 id = _create();
        address[] memory panel = new address[](2);
        panel[0] = oracle1;
        panel[1] = oracle2;
        escrow.assignMultipleOracles(id, panel);

        // A verdict lands before the depositor ever sets a condition.
        vm.prank(oracle1);
        escrow.verifyCondition(id, true, 90);

        vm.prank(depositor);
        vm.expectRevert("Verdicts already cast");
        escrow.setReleaseCondition(id, keccak256("perf"), address(0), "late");
    }

    /// Guard: the depositor-seeded single-oracle panel must actually be
    /// verifiable — requiredVerifications tracks panel size, so one
    /// assigned oracle reaches the threshold alone. Pre-fix the panel
    /// inherited oracleVerificationThreshold=2 and could never verify.
    function test_SingleOraclePanelVerifies() public {
        uint256 id = _create();
        vm.prank(depositor);
        escrow.setReleaseCondition(id, keccak256("perf"), oracle1, "proof");

        vm.prank(oracle1);
        escrow.verifyCondition(id, true, 90);

        (, , bool met, , , , , , , uint256 finalTime) = escrow.conditionalReleases(id);
        assertTrue(met);
        assertEq(finalTime, block.timestamp);

        vm.warp(block.timestamp + escrow.oracleVerificationDelay() + 1);
        vm.prank(beneficiary);
        escrow.releaseEscrow(id, "verified");
        assertEq(token.balanceOf(beneficiary), AMOUNT);
    }
}
