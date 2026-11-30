// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

import "forge-std/Test.sol";
import "../../contracts/EscrowService.sol";
import "../../contracts/DynamicPricing.sol";
import "../../contracts/AIToken.sol";

contract EscrowServiceFuzzTest is Test {
    EscrowService public escrow;
    AIToken public paymentToken;
    address public client;
    address public provider;

    function setUp() public {
        client = makeAddr("client");
        provider = makeAddr("provider");

        paymentToken = new AIToken(0);
        vm.warp(block.timestamp + 2 days); // AIToken enforces a 1-day minting cooldown
        escrow = new EscrowService(address(paymentToken), address(1), address(2));
    }

    function testFuzz_EscrowFlow(uint256 amount) public {
        amount = bound(amount, escrow.minEscrowAmount(), escrow.maxEscrowAmount());
        uint256 total = amount + (amount * escrow.platformFeePercentage()) / 10000;

        paymentToken.mint(client, total);

        vm.startPrank(client);
        paymentToken.approve(address(escrow), total);
        uint256 escrowId = escrow.createEscrow(
            provider,
            address(0),
            amount,
            EscrowService.EscrowType.Standard,
            EscrowService.ReleaseCondition.Manual,
            0,
            "fuzz"
        );
        vm.stopPrank();

        (address depositor, address beneficiary, , uint256 storedAmount, , , , bool isReleased, bool isRefunded) =
            escrow.getEscrowAccount(escrowId);

        assertEq(depositor, client);
        assertEq(beneficiary, provider);
        assertEq(storedAmount, amount);
        assertFalse(isReleased);
        assertFalse(isRefunded);
        assertEq(paymentToken.balanceOf(address(escrow)), total);
    }
}

contract EscrowServiceProtectedTest is Test {
    EscrowService public escrow;
    DynamicPricing public energyPricing;
    AIToken public paymentToken;
    address public client;
    address public provider;
    address public publisher;

    function setUp() public {
        client = makeAddr("client");
        provider = makeAddr("provider");
        publisher = makeAddr("publisher");

        paymentToken = new AIToken(0);
        vm.warp(block.timestamp + 2 days);

        escrow = new EscrowService(address(paymentToken), address(1), address(2));
        energyPricing = new DynamicPricing();
        energyPricing.setEnergyPublisher(publisher);
        escrow.setEnergyPricing(address(energyPricing));
    }

    function test_ProtectedComputeEscrowFlow() public {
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

        uint256 amount = 200_000_000_000_000_000; // 0.2 AIT > floor
        uint256 platformFee = (amount * escrow.platformFeePercentage()) / 10000;
        uint256 totalAmount = amount + platformFee;
        paymentToken.mint(client, totalAmount);

        vm.startPrank(client);
        paymentToken.approve(address(escrow), totalAmount);
        uint256 escrowId = escrow.createComputeEscrow(
            provider,
            "gpu-001",
            "rtx-4060-ti",
            1,
            3600,
            amount,
            totalAmount,
            1_000_000_000_000_000_000
        );
        vm.stopPrank();

        (
            address depositor,
            address beneficiary,
            ,
            uint256 storedAmount,
            uint256 releaseTime,
            EscrowService.EscrowType escrowType,
            EscrowService.ReleaseCondition condition,
            bool released,
            bool refunded
        ) = escrow.getEscrowAccount(escrowId);
        assertEq(uint8(condition), uint8(EscrowService.ReleaseCondition.TimeBased));
        assertFalse(released);
        assertFalse(refunded);
        assertEq(depositor, client);
        assertEq(beneficiary, provider);
        assertEq(storedAmount, amount);
        assertEq(uint256(escrowType), uint256(EscrowService.EscrowType.ProtectedCompute));
        assertTrue(releaseTime > block.timestamp);
        assertEq(paymentToken.balanceOf(address(escrow)), totalAmount);

        (, , , , , , , , , uint256 netEnergyFloor, , bool isProtected) = escrow.getComputeEscrowTerms(escrowId);
        assertTrue(isProtected);
        assertEq(netEnergyFloor, 198_000_000_000_000_000);

        // Release after duration
        vm.warp(releaseTime + 1);
        vm.prank(provider);
        escrow.releaseEscrow(escrowId, "work completed");

        (,,,,,,, bool isReleased, bool isRefunded) = escrow.getEscrowAccount(escrowId);
        assertTrue(isReleased);
        assertFalse(isRefunded);
        assertEq(paymentToken.balanceOf(provider), amount);
    }

    function test_ProtectedComputeEscrow_BelowFloorReverts() public {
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

        uint256 amount = 100_000_000_000_000_000; // below floor
        uint256 platformFee = (amount * escrow.platformFeePercentage()) / 10000;
        uint256 totalAmount = amount + platformFee;
        paymentToken.mint(client, totalAmount);

        vm.startPrank(client);
        paymentToken.approve(address(escrow), totalAmount);
        vm.expectRevert();
        escrow.createComputeEscrow(
            provider,
            "gpu-001",
            "rtx-4060-ti",
            1,
            3600,
            amount,
            totalAmount,
            1_000_000_000_000_000_000
        );
        vm.stopPrank();
    }

    function test_ProtectedComputeEscrow_RefundBeforeRelease() public {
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

        uint256 amount = 200_000_000_000_000_000;
        uint256 platformFee = (amount * escrow.platformFeePercentage()) / 10000;
        uint256 totalAmount = amount + platformFee;
        paymentToken.mint(client, totalAmount);

        vm.startPrank(client);
        paymentToken.approve(address(escrow), totalAmount);
        uint256 escrowId = escrow.createComputeEscrow(
            provider,
            "gpu-001",
            "rtx-4060-ti",
            1,
            3600,
            amount,
            totalAmount,
            1_000_000_000_000_000_000
        );
        escrow.refundEscrow(escrowId, "cancelled");
        vm.stopPrank();

        (,,,,,,, bool isReleased, bool isRefunded) = escrow.getEscrowAccount(escrowId);
        assertFalse(isReleased);
        assertTrue(isRefunded);
        assertEq(paymentToken.balanceOf(client), totalAmount);
    }
}

/// #3529: drives escrow create/release/refund/sign so the conservation
/// invariant below has teeth (the old ETH-balance check was vacuous — the
/// contract has no payable entry).
contract EscrowServiceConservationHandler is Test {
    EscrowService public escrow;
    AIToken public token;
    address public client;
    address public provider;

    constructor(EscrowService _escrow, AIToken _token, address _client, address _provider) {
        escrow = _escrow;
        token = _token;
        client = _client;
        provider = _provider;
        vm.prank(client);
        token.approve(address(escrow), type(uint256).max);
    }

    function create(uint256 amountSeed, uint256 kindSeed) external {
        uint256 amount = bound(amountSeed, escrow.minEscrowAmount(), escrow.maxEscrowAmount());
        if (kindSeed % 4 == 0) {
            _createMulti(amount);
        } else {
            _createStandard(amount);
        }
    }

    function _createStandard(uint256 amount) internal {
        vm.prank(client);
        try escrow.createEscrow(
            provider,
            address(0),
            amount,
            EscrowService.EscrowType.Standard,
            EscrowService.ReleaseCondition.Manual,
            0,
            "fuzz"
        ) {} catch {}
    }

    function _createMulti(uint256 amount) internal {
        vm.prank(client);
        try escrow.createEscrow(
            provider,
            address(0),
            amount,
            EscrowService.EscrowType.MultiSignature,
            EscrowService.ReleaseCondition.Manual,
            0,
            "fuzz"
        ) {} catch {}
    }

    function release(uint256 idSeed) external {
        uint256 n = escrow.escrowCounter();
        if (n == 0) return;
        uint256 id = idSeed % n;
        vm.prank(client);
        try escrow.releaseEscrow(id, "fuzz") {} catch {}
    }

    function refund(uint256 idSeed) external {
        uint256 n = escrow.escrowCounter();
        if (n == 0) return;
        uint256 id = idSeed % n;
        vm.prank(client);
        try escrow.refundEscrow(id, "fuzz") {} catch {}
    }

    /// Multi-signature escrows release once depositor + beneficiary sign —
    /// the refund-then-sign drain path the old invariant could not see.
    function sign(uint256 idSeed, uint256 whoSeed) external {
        uint256 n = escrow.escrowCounter();
        if (n == 0) return;
        uint256 id = idSeed % n;
        address who = whoSeed % 2 == 0 ? client : provider;
        vm.prank(who);
        try escrow.submitSignature(id) {} catch {}
    }
}

contract EscrowServiceConservationInvariantTest is Test {
    AIToken token;
    EscrowService escrow;
    EscrowServiceConservationHandler handler;
    address client = makeAddr("client");
    address provider = makeAddr("provider");

    function setUp() public {
        token = new AIToken(0);
        vm.warp(block.timestamp + 2 days); // AIToken minting cooldown
        escrow = new EscrowService(address(token), address(1), address(2));
        token.mint(client, 1_000_000_000 ether);
        handler = new EscrowServiceConservationHandler(escrow, token, client, provider);
        targetContract(address(handler));
    }

    /// Token conservation: the contract must always hold at least the
    /// principal of every unsettled escrow. A refund-then-sign double-pay
    /// (or any leak) drops the balance below this bound.
    function invariant_openPrincipalIsHeld() public {
        uint256 open;
        uint256 n = escrow.escrowCounter();
        for (uint256 i = 0; i < n; i++) {
            (,,,, uint256 amount, , , bool isReleased, bool isRefunded) =
                escrow.getEscrowAccount(i);
            if (!isReleased && !isRefunded) open += amount;
        }
        assertGe(
            token.balanceOf(address(escrow)),
            open,
            "escrow token balance below open principal"
        );
    }
}
