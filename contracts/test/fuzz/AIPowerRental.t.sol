// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

import "forge-std/Test.sol";
import "../../contracts/AIPowerRental.sol";
import "../../contracts/DynamicPricing.sol";
import "../../contracts/ZKReceiptVerifier.sol";
import "../../contracts/Groth16Verifier.sol";
import "../../contracts/AIToken.sol";

contract AIPowerRentalFuzzTest is Test {
    AIPowerRental public rental;
    AIToken public paymentToken;
    address public provider;
    address public renter;

    function setUp() public {
        provider = makeAddr("provider");
        renter = makeAddr("renter");

        paymentToken = new AIToken(0);
        vm.warp(block.timestamp + 2 days); // AIToken enforces a 1-day minting cooldown
        ZKReceiptVerifier zkVerifier = new ZKReceiptVerifier();
        Groth16Verifier groth16Verifier = new Groth16Verifier();
        rental = new AIPowerRental(
            address(paymentToken),
            address(zkVerifier),
            address(groth16Verifier)
        );

        rental.authorizeProvider(provider);
        rental.authorizeConsumer(renter);
    }

    function testFuzz_RentalFlow(uint256 duration, uint256 price) public {
        duration = bound(duration, rental.minRentalDuration(), rental.maxRentalDuration());
        price = bound(price, 1, 1_000_000 ether);

        uint256 totalAmount = price + (price * rental.platformFeePercentage()) / 10000;
        paymentToken.mint(renter, totalAmount);

        vm.startPrank(renter);
        uint256 agreementId = rental.createRental(provider, renter, duration, price, "GPU", 1);
        paymentToken.approve(address(rental), totalAmount);
        vm.stopPrank();
        // #3070: funding requires the named provider's consent first.
        vm.prank(provider);
        rental.acceptAgreement(agreementId);
        vm.prank(renter);
        rental.startRental(agreementId);

        (
            ,
            ,
            ,
            ,
            ,
            uint256 startTime,
            uint256 endTime,
            ,
            AIPowerRental.RentalStatus status,
            ,
            ,

        ) = rental.getRentalAgreement(agreementId);
        assertEq(endTime, startTime + duration);
        assertEq(uint8(status), uint8(AIPowerRental.RentalStatus.Active));
    }
}

contract AIPowerRentalProtectedTest is Test {
    AIPowerRental public rental;
    DynamicPricing public energyPricing;
    AIToken public paymentToken;
    address public provider;
    address public renter;
    address public publisher;
    address public owner;

    function setUp() public {
        owner = address(this);
        provider = makeAddr("provider");
        renter = makeAddr("renter");
        publisher = makeAddr("publisher");

        paymentToken = new AIToken(0);
        vm.warp(block.timestamp + 2 days);

        ZKReceiptVerifier zkVerifier = new ZKReceiptVerifier();
        Groth16Verifier groth16Verifier = new Groth16Verifier();
        rental = new AIPowerRental(
            address(paymentToken),
            address(zkVerifier),
            address(groth16Verifier)
        );

        energyPricing = new DynamicPricing();
        energyPricing.setEnergyPublisher(publisher);
        rental.setEnergyPricing(address(energyPricing));

        rental.authorizeProvider(provider);
        rental.authorizeConsumer(renter);
    }

    function test_ProtectedRentalFlow() public {
        energyPricing.registerEnergyProfile(
            "gpu-001",
            provider,
            "rtx-4060-ti",
            165,
            300_000_000_000_000_000
        );
        vm.prank(publisher);
        energyPricing.publishEnergyRate(
            4_000_000_000_000_000_000,
            block.timestamp,
            "operator_reference"
        );

        uint256 price = 200_000_000_000_000_000;
        uint256 platformFee = (price * rental.platformFeePercentage()) / 10000;
        uint256 totalAmount = price + platformFee;
        paymentToken.mint(renter, totalAmount);

        vm.startPrank(renter);
        uint256 agreementId = rental.createProtectedRental(
            provider,
            renter,
            "gpu-001",
            "rtx-4060-ti",
            1,
            3600,
            price,
            totalAmount,
            1_000_000_000_000_000_000,
            bytes32(uint256(1))
        );
        paymentToken.approve(address(rental), totalAmount);
        vm.stopPrank();
        vm.prank(provider);
        rental.acceptAgreement(agreementId);
        vm.startPrank(renter);
        rental.startRental(agreementId);
        vm.stopPrank();

        (
            ,
            ,
            ,
            ,
            uint256 agreementPrice,
            ,
            ,
            ,
            AIPowerRental.RentalStatus status,
            ,
            ,

        ) = rental.getRentalAgreement(agreementId);
        assertEq(uint8(status), uint8(AIPowerRental.RentalStatus.Active));
        assertEq(agreementPrice, price);

        AIPowerRental.RentalEnergyTerms memory terms = rental.getRentalEnergyTerms(agreementId);
        assertTrue(terms.isProtected);
        assertEq(terms.netEnergyFloor, 198_000_000_000_000_000);
        assertEq(paymentToken.balanceOf(address(rental)), totalAmount);
    }

    function test_ProtectedRental_BelowFloorReverts() public {
        energyPricing.registerEnergyProfile(
            "gpu-001",
            provider,
            "rtx-4060-ti",
            165,
            300_000_000_000_000_000
        );
        vm.prank(publisher);
        energyPricing.publishEnergyRate(
            4_000_000_000_000_000_000,
            block.timestamp,
            "operator_reference"
        );

        uint256 price = 100_000_000_000_000_000; // below floor
        uint256 platformFee = (price * rental.platformFeePercentage()) / 10000;
        uint256 totalAmount = price + platformFee;
        paymentToken.mint(renter, totalAmount);

        vm.startPrank(renter);
        vm.expectRevert();
        rental.createProtectedRental(
            provider,
            renter,
            "gpu-001",
            "rtx-4060-ti",
            1,
            3600,
            price,
            totalAmount,
            1_000_000_000_000_000_000,
            bytes32(uint256(1))
        );
        vm.stopPrank();
    }

    function test_ProtectedRental_StaleRateAtStartReverts() public {
        energyPricing.registerEnergyProfile(
            "gpu-001",
            provider,
            "rtx-4060-ti",
            165,
            300_000_000_000_000_000
        );
        vm.prank(publisher);
        energyPricing.publishEnergyRate(
            4_000_000_000_000_000_000,
            block.timestamp,
            "operator_reference"
        );

        uint256 price = 200_000_000_000_000_000;
        uint256 platformFee = (price * rental.platformFeePercentage()) / 10000;
        uint256 totalAmount = price + platformFee;
        paymentToken.mint(renter, totalAmount);

        vm.startPrank(renter);
        uint256 agreementId = rental.createProtectedRental(
            provider,
            renter,
            "gpu-001",
            "rtx-4060-ti",
            1,
            3600,
            price,
            totalAmount,
            1_000_000_000_000_000_000,
            bytes32(uint256(1))
        );
        paymentToken.approve(address(rental), totalAmount);
        vm.stopPrank();
        vm.prank(provider);
        rental.acceptAgreement(agreementId);
        vm.startPrank(renter);
        vm.warp(block.timestamp + 301);
        vm.expectRevert();
        rental.startRental(agreementId);
        vm.stopPrank();
    }

    function test_LegacyRentalBlockedWhenRequireProtected() public {
        // When requireProtectedRentals is true, createRental is blocked.
        rental.setRequireProtectedRentals(true);
        uint256 price = 1 ether;
        uint256 totalAmount = price + (price * rental.platformFeePercentage()) / 10000;
        paymentToken.mint(renter, totalAmount);

        vm.startPrank(renter);
        vm.expectRevert("Legacy rentals disabled; use createProtectedRental");
        rental.createRental(provider, renter, 3600, price, "GPU", 1);
        vm.stopPrank();
    }

    function test_LegacyRentalAllowedWhenNotRequired() public {
        // When requireProtectedRentals is false (default), createRental works.
        assertFalse(rental.requireProtectedRentals());
        uint256 price = 1 ether;
        uint256 totalAmount = price + (price * rental.platformFeePercentage()) / 10000;
        paymentToken.mint(renter, totalAmount);

        vm.startPrank(renter);
        uint256 agreementId = rental.createRental(provider, renter, 3600, price, "GPU", 1);
        vm.stopPrank();
        assertLt(agreementId, rental.agreementCounter());
    }

    function test_StartRentalRevertsWhenPaused() public {
        // startRental should revert when the contract is paused.
        uint256 price = 1 ether;
        uint256 totalAmount = price + (price * rental.platformFeePercentage()) / 10000;
        paymentToken.mint(renter, totalAmount);

        vm.startPrank(renter);
        uint256 agreementId = rental.createRental(provider, renter, 3600, price, "GPU", 1);
        paymentToken.approve(address(rental), totalAmount);
        vm.stopPrank();

        rental.pause(); // owner (address(this)) pauses
        vm.prank(renter);
        vm.expectRevert("Pausable: paused");
        rental.startRental(agreementId);
    }
}

contract AIPowerRentalOverflowTest is Test {
    DynamicPricing public energyPricing;
    AIToken public paymentToken;
    address public provider;
    address public publisher;

    function setUp() public {
        provider = makeAddr("provider");
        publisher = makeAddr("publisher");
        paymentToken = new AIToken(0);
        vm.warp(block.timestamp + 2 days);
        energyPricing = new DynamicPricing();
        energyPricing.setEnergyPublisher(publisher);
    }

    function test_GetEnergyFloorMaxValuesNoOverflow() public {
        // Register a profile with extreme but valid values to test that
        // getEnergyFloor does not overflow with mulDiv intermediates.
        energyPricing.registerEnergyProfile(
            "gpu-extreme",
            provider,
            "extreme-gpu",
            50000, // MAX_TBP_WATTS
            1_000_000 * 1e18 // MAX_EUR_PER_KWH_WHOLE * SCALE
        );
        vm.prank(publisher);
        energyPricing.publishEnergyRate(
            1_000_000_000 * 1e18, // MAX_AIT_PER_EUR_WHOLE * SCALE
            block.timestamp,
            "operator_reference"
        );

        (uint256 netFloor, bool valid, ) = energyPricing.getEnergyFloor(
            "gpu-extreme",
            10000, // MAX_GPU_COUNT
            86400 * 365, // MAX_DURATION_SECONDS
            1e36 // MAX_SETTLEMENT_UNIT_SCALE
        );
        assertTrue(valid);
        assertGt(netFloor, 0);
        // The result must fit in uint256 (no revert from overflow).
    }

    function test_GetEnergyFloorMatchesPythonArithmetic() public {
        // Reference vector: 165W, 0.30 EUR/kWh, 1 GPU, 3600s, 4 AIT/EUR, 1e18 scale
        energyPricing.registerEnergyProfile(
            "gpu-ref",
            provider,
            "rtx-4060-ti",
            165,
            300_000_000_000_000_000
        );
        vm.prank(publisher);
        energyPricing.publishEnergyRate(
            4_000_000_000_000_000_000,
            block.timestamp,
            "operator_reference"
        );

        (uint256 netFloor, bool valid, ) = energyPricing.getEnergyFloor(
            "gpu-ref",
            1,
            3600,
            1e18
        );
        assertTrue(valid);
        // Python: ceil(165 * 1 * 3600 * 3e17 * 4e18 * 1e18 / (1000 * 3600 * 1e18 * 1e18))
        // = ceil(165 * 3e17 * 4e18 * 1e18 / (1000 * 1e18 * 1e18))
        // = ceil(165 * 12e53 / 1e39)
        // = ceil(1980e14) = 198_000_000_000_000_000
        assertEq(netFloor, 198_000_000_000_000_000);
    }
}

contract AIPowerRentalPinnedFloorTest is Test {
    AIPowerRental public rental;
    DynamicPricing public energyPricing;
    AIToken public paymentToken;
    address public provider;
    address public renter;
    address public publisher;

    function setUp() public {
        provider = makeAddr("provider");
        renter = makeAddr("renter");
        publisher = makeAddr("publisher");

        paymentToken = new AIToken(0);
        vm.warp(block.timestamp + 2 days);

        ZKReceiptVerifier zkVerifier = new ZKReceiptVerifier();
        Groth16Verifier groth16Verifier = new Groth16Verifier();
        rental = new AIPowerRental(
            address(paymentToken),
            address(zkVerifier),
            address(groth16Verifier)
        );

        energyPricing = new DynamicPricing();
        energyPricing.setEnergyPublisher(publisher);
        rental.setEnergyPricing(address(energyPricing));

        rental.authorizeProvider(provider);
        rental.authorizeConsumer(renter);

        energyPricing.registerEnergyProfile(
            "gpu-001",
            provider,
            "rtx-4060-ti",
            165,
            300_000_000_000_000_000
        );
        vm.prank(publisher);
        energyPricing.publishEnergyRate(
            4_000_000_000_000_000_000,
            block.timestamp,
            "operator_reference"
        );
    }

    function test_StartRentalUsesPinnedFloorNotRecomputed() public {
        // §5.1: Create a protected rental at the current floor, then raise the
        // rate before startRental. The pinned floor from creation should be
        // used, not the new (higher) floor. If startRental re-prices, the
        // previously-valid agreement would be rejected.
        uint256 price = 200_000_000_000_000_000; // above the floor
        uint256 platformFee = (price * rental.platformFeePercentage()) / 10000;
        uint256 totalAmount = price + platformFee;
        paymentToken.mint(renter, totalAmount);

        vm.startPrank(renter);
        uint256 agreementId = rental.createProtectedRental(
            provider,
            renter,
            "gpu-001",
            "rtx-4060-ti",
            1,
            3600,
            price,
            totalAmount,
            1_000_000_000_000_000_000,
            bytes32(uint256(1))
        );
        vm.stopPrank();

        // Raise the rate significantly — the new floor would be much higher.
        vm.prank(publisher);
        energyPricing.publishEnergyRate(
            100_000_000_000_000_000_000, // 100 AIT/EUR, up from 4
            block.timestamp,
            "operator_reference"
        );

        // startRental should still succeed because it uses the pinned floor
        // from creation, not the new (higher) recomputed floor.
        vm.prank(provider);
        rental.acceptAgreement(agreementId);
        vm.startPrank(renter);
        paymentToken.approve(address(rental), totalAmount);
        rental.startRental(agreementId);
        vm.stopPrank();

        (
            ,
            ,
            ,
            ,
            ,
            ,
            ,
            ,
            AIPowerRental.RentalStatus status,
            ,
            ,

        ) = rental.getRentalAgreement(agreementId);
        assertEq(uint8(status), uint8(AIPowerRental.RentalStatus.Active));
    }

    function test_StartRentalRevertsOnInsufficientBalance() public {
        // §5.4: startRental should revert with a clear message when the buyer
        // has insufficient token balance.
        uint256 price = 200_000_000_000_000_000;
        uint256 platformFee = (price * rental.platformFeePercentage()) / 10000;
        uint256 totalAmount = price + platformFee;
        // Mint less than required
        paymentToken.mint(renter, totalAmount - 1);

        vm.startPrank(renter);
        uint256 agreementId = rental.createProtectedRental(
            provider,
            renter,
            "gpu-001",
            "rtx-4060-ti",
            1,
            3600,
            price,
            totalAmount,
            1_000_000_000_000_000_000,
            bytes32(uint256(1))
        );
        paymentToken.approve(address(rental), totalAmount);
        vm.stopPrank();
        vm.prank(provider);
        rental.acceptAgreement(agreementId);
        vm.startPrank(renter);
        vm.expectRevert("Insufficient token balance");
        rental.startRental(agreementId);
        vm.stopPrank();
    }

    function test_StartRentalRevertsOnInsufficientAllowance() public {
        // §5.4: startRental should revert with a clear message when the buyer
        // has insufficient allowance.
        uint256 price = 200_000_000_000_000_000;
        uint256 platformFee = (price * rental.platformFeePercentage()) / 10000;
        uint256 totalAmount = price + platformFee;
        paymentToken.mint(renter, totalAmount);

        vm.startPrank(renter);
        uint256 agreementId = rental.createProtectedRental(
            provider,
            renter,
            "gpu-001",
            "rtx-4060-ti",
            1,
            3600,
            price,
            totalAmount,
            1_000_000_000_000_000_000,
            bytes32(uint256(1))
        );
        // Approve less than required
        paymentToken.approve(address(rental), totalAmount - 1);
        vm.stopPrank();
        vm.prank(provider);
        rental.acceptAgreement(agreementId);
        vm.startPrank(renter);
        vm.expectRevert("Insufficient token allowance");
        rental.startRental(agreementId);
        vm.stopPrank();
    }
}

/// #3529: drives rental create/accept/start/submit/complete/dispute/cancel
/// so the conservation invariant below has teeth (the old ETH-balance
/// check was vacuous — the contract has no payable entry).
contract AIPowerRentalConservationHandler is Test {
    AIPowerRental public rental;
    AIToken public token;
    address public provider;
    address public consumer;

    constructor(AIPowerRental _rental, AIToken _token, address _provider, address _consumer) {
        rental = _rental;
        token = _token;
        provider = _provider;
        consumer = _consumer;
        vm.prank(consumer);
        token.approve(address(rental), type(uint256).max);
    }

    function create(uint256 durSeed, uint256 priceSeed) external {
        uint256 duration = bound(durSeed, rental.minRentalDuration(), rental.maxRentalDuration());
        uint256 price = bound(priceSeed, 1, 1_000 ether);
        vm.prank(consumer);
        try rental.createRental(provider, consumer, duration, price, "gpu-1", 1) {} catch {}
    }

    function passTime(uint256 secs) external {
        vm.warp(block.timestamp + bound(secs, 1, 45 days));
    }

    function accept(uint256 idSeed) external {
        uint256 n = rental.agreementCounter();
        if (n == 0) return;
        uint256 id = idSeed % n;
        vm.prank(provider);
        try rental.acceptAgreement(id) {} catch {}
    }

    function start(uint256 idSeed) external {
        uint256 n = rental.agreementCounter();
        if (n == 0) return;
        uint256 id = idSeed % n;
        vm.prank(consumer);
        try rental.startRental(id) {} catch {}
    }

    function submit(uint256 idSeed) external {
        uint256 n = rental.agreementCounter();
        if (n == 0) return;
        uint256 id = idSeed % n;
        vm.prank(provider);
        try rental.submitPerformance(id, 100, 90, 90, 100, "") {} catch {}
    }

    function complete(uint256 idSeed) external {
        uint256 n = rental.agreementCounter();
        if (n == 0) return;
        uint256 id = idSeed % n;
        vm.prank(consumer);
        try rental.completeRental(id) {} catch {}
    }

    function dispute(uint256 idSeed) external {
        uint256 n = rental.agreementCounter();
        if (n == 0) return;
        uint256 id = idSeed % n;
        vm.prank(consumer);
        try rental.disputeRental(id, "fuzz") {} catch {}
    }

    function cancel(uint256 idSeed) external {
        uint256 n = rental.agreementCounter();
        if (n == 0) return;
        uint256 id = idSeed % n;
        vm.prank(consumer);
        try rental.cancelRental(id) {} catch {}
    }

}

contract AIPowerRentalConservationInvariantTest is Test {
    AIToken token;
    AIPowerRental rental;
    AIPowerRentalConservationHandler handler;
    address provider = makeAddr("provider");
    address consumer = makeAddr("consumer");

    function setUp() public {
        token = new AIToken(0);
        vm.warp(block.timestamp + 2 days); // AIToken minting cooldown
        ZKReceiptVerifier zkVerifier = new ZKReceiptVerifier();
        Groth16Verifier groth16Verifier = new Groth16Verifier();
        rental = new AIPowerRental(
            address(token),
            address(zkVerifier),
            address(groth16Verifier)
        );
        rental.authorizeProvider(provider);
        rental.authorizeConsumer(consumer);
        token.mint(consumer, 1_000_000_000 ether);
        handler = new AIPowerRentalConservationHandler(rental, token, provider, consumer);
        targetContract(address(handler));
    }

    /// Token conservation: the contract must always hold at least the
    /// unpaid deposit (price + platformFee - paidOut) of every funded,
    /// unsettled agreement. Created/Cancelled agreements never pulled
    /// funds, so they carry no obligation.
    function invariant_openDepositsAreHeld() public {
        uint256 open;
        uint256 n = rental.agreementCounter();
        for (uint256 i = 0; i < n; i++) {
            (, , , , uint256 price, , , uint256 platformFee, AIPowerRental.RentalStatus status, , , ) =
                rental.getRentalAgreement(i);
            if (status == AIPowerRental.RentalStatus.Created ||
                status == AIPowerRental.RentalStatus.Cancelled) {
                continue;
            }
            uint256 deposit = price + platformFee;
            uint256 paid = rental.agreementPaidOut(i);
            if (paid < deposit) open += deposit - paid;
        }
        assertGe(
            token.balanceOf(address(rental)),
            open,
            "rental token balance below open deposits"
        );
    }
}
