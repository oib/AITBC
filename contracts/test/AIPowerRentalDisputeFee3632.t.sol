// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/DisputeResolution.sol";
import "../contracts/AIPowerRental.sol";
import "../contracts/ZKReceiptVerifier.sol";
import "../contracts/Groth16Verifier.sol";
import "../contracts/AIToken.sol";

/// #3632 pins: DisputeResolution awards agreementPrice, so a provider win
/// used to refund the platform fee to the losing consumer — the platform
/// collected no fee on any disputed agreement. On a provider win the fee
/// slice of the remainder now routes to feeRecipient; a consumer win
/// still waives the fee back to the depositor.
contract AIPowerRentalDisputeFee3632Test is Test {
    DisputeResolution disputes_;
    AIPowerRental rental;
    AIToken token;
    address provider = makeAddr("provider");
    address consumer = makeAddr("consumer");
    address arb1 = makeAddr("arb1");
    address arb2 = makeAddr("arb2");
    address arb3 = makeAddr("arb3");
    uint256 agreementId;

    uint256 constant PRICE = 100e18;
    uint256 constant FEE = 2.5e18; // 2.5% of 100e18
    uint256 constant DEPOSIT = PRICE + FEE;

    function setUp() public {
        token = new AIToken(0);
        vm.warp(block.timestamp + 2 days); // AIToken MINTING_COOLDOWN is 1 day
        ZKReceiptVerifier zkv = new ZKReceiptVerifier();
        Groth16Verifier g16 = new Groth16Verifier();
        rental = new AIPowerRental(address(token), address(zkv), address(g16));
        rental.authorizeProvider(provider);
        rental.authorizeConsumer(consumer);

        // DisputeResolution must own the rental so its resolveDispute call lands.
        disputes_ = new DisputeResolution(address(rental), address(0xB1), address(0xB2));
        disputes_.authorizeArbitrator(arb1, 100);
        disputes_.authorizeArbitrator(arb2, 100);
        disputes_.authorizeArbitrator(arb3, 100);

        // Fund + activate the rental, file the rental-side dispute, then
        // the panel dispute (provider-initiated).
        token.mint(consumer, DEPOSIT);
        vm.prank(consumer);
        agreementId = rental.createRental(provider, consumer, 1 days, PRICE, "GPU", 1);
        vm.startPrank(consumer);
        token.approve(address(rental), DEPOSIT);
        vm.stopPrank();
        vm.prank(provider);
        rental.acceptAgreement(agreementId);
        vm.startPrank(consumer);
        rental.startRental(agreementId);
        vm.stopPrank();
        vm.prank(provider);
        rental.disputeRental(agreementId, "bad service");
        vm.prank(provider);
        disputes_.fileDispute(agreementId, consumer, DisputeResolution.DisputeType.ServiceQuality, "bad service", keccak256("e"));

        rental.transferOwnership(address(disputes_));
    }

    function _assignAndVote(uint256 disputeId, bool forInitiator) internal {
        address[] memory arbs = new address[](3);
        arbs[0] = arb1; arbs[1] = arb2; arbs[2] = arb3;
        disputes_.assignArbitrators(disputeId, arbs);
        for (uint256 i = 0; i < 3; i++) {
            vm.prank(arbs[i]);
            disputes_.submitArbitrationVote(disputeId, forInitiator, 60, "v");
        }
    }

    /// Provider (the initiator) wins the panel: provider is paid the
    /// price, feeRecipient (the deployer) collects the platform fee, and
    /// the losing consumer gets nothing back.
    function test_ProviderWinRoutesFeeToFeeRecipient() public {
        _assignAndVote(0, true);

        assertEq(token.balanceOf(provider), PRICE);
        assertEq(token.balanceOf(address(this)), FEE); // feeRecipient = deployer
        assertEq(token.balanceOf(consumer), 0);
        assertEq(token.balanceOf(address(rental)), 0);
        assertEq(rental.agreementPaidOut(agreementId), DEPOSIT);
    }

    /// Consumer-initiated dispute the consumer loses: provider still wins
    /// the price and the fee still routes to feeRecipient — the winner's
    /// side, not the filing side, decides (#1108 rework semantics kept).
    function test_ProviderWinOnConsumerFiledDisputeStillPaysFee() public {
        vm.warp(block.timestamp + 1 days + 1); // AIToken MINTING_COOLDOWN
        token.mint(consumer, DEPOSIT);
        vm.prank(consumer);
        uint256 aid2 = rental.createRental(provider, consumer, 1 days, PRICE, "GPU", 1);
        vm.startPrank(consumer);
        token.approve(address(rental), DEPOSIT);
        vm.stopPrank();
        vm.prank(provider);
        rental.acceptAgreement(aid2);
        vm.startPrank(consumer);
        rental.startRental(aid2);
        rental.disputeRental(aid2, "refund me");
        disputes_.fileDispute(aid2, provider, DisputeResolution.DisputeType.ServiceQuality, "refund me", keccak256("e2"));
        vm.stopPrank();

        // Panel votes against the initiator (consumer) -> provider wins.
        // (The setUp dispute is left unresolved, so only aid2 pays out.)
        _assignAndVote(1, false);

        assertEq(token.balanceOf(provider), PRICE);
        assertEq(token.balanceOf(address(this)), FEE);
        assertEq(token.balanceOf(address(rental)), DEPOSIT); // aid1 escrow still held
    }

    /// Consumer wins the panel: the consumer-side award plus the waived
    /// fee refund the whole deposit to the depositor; feeRecipient gets
    /// nothing.
    function test_ConsumerWinWaivesFee() public {
        // Panel votes against the initiator (provider) -> consumer wins.
        _assignAndVote(0, false);

        assertEq(token.balanceOf(provider), 0);
        assertEq(token.balanceOf(address(this)), 0);
        assertEq(token.balanceOf(consumer), DEPOSIT);
        assertEq(token.balanceOf(address(rental)), 0);
        assertEq(rental.agreementPaidOut(agreementId), DEPOSIT);
    }
}
