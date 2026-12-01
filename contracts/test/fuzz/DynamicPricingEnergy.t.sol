// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

import "forge-std/Test.sol";
import "../../contracts/DynamicPricing.sol";
import "../../contracts/IEnergyPricing.sol";

contract DynamicPricingEnergyTest is Test {
    DynamicPricing public pricing;
    address public publisher;
    address public provider;

    function setUp() public {
        publisher = makeAddr("publisher");
        provider = makeAddr("provider");
        pricing = new DynamicPricing();
        pricing.setEnergyPublisher(publisher);
    }

    function test_RegisterAndGetProfile() public {
        pricing.registerEnergyProfile(
            "gpu-001",
            provider,
            "rtx-4060-ti",
            165,
            300_000_000_000_000_000
        );

        IEnergyPricing.EnergyProfile memory profile = pricing.getEnergyProfile("gpu-001");

        assertTrue(profile.enabled);
        assertEq(profile.revision, 1);
        assertEq(profile.modelId, "rtx-4060-ti");
        assertEq(profile.provider, provider);
        assertEq(profile.tbpWatts, 165);
        assertEq(profile.eurPerKwh, 300_000_000_000_000_000);
    }

    function test_PublishAndGetRate() public {
        vm.prank(publisher);
        pricing.publishEnergyRate(
            4_000_000_000_000_000_000,
            block.timestamp,
            "operator_reference"
        );

        IEnergyPricing.EnergyRate memory rate = pricing.getEnergyRate();

        assertTrue(rate.enabled);
        assertEq(rate.version, 1);
        assertEq(rate.aitPerEur, 4_000_000_000_000_000_000);
        assertEq(rate.observedAt, block.timestamp);
        assertEq(rate.submittedAt, block.timestamp);
        assertEq(rate.sourceKind, "operator_reference");
    }

    function test_GetEnergyFloor_NativeUnits() public {
        pricing.registerEnergyProfile(
            "gpu-001",
            provider,
            "rtx-4060-ti",
            165,
            300_000_000_000_000_000
        );
        vm.prank(publisher);
        pricing.publishEnergyRate(
            4_000_000_000_000_000_000,
            block.timestamp,
            "operator_reference"
        );

        (uint256 netFloor, bool valid, string memory reason) = pricing.getEnergyFloor(
            "gpu-001",
            1,
            3600,
            36_000_000
        );

        assertTrue(valid, reason);
        assertEq(netFloor, 7_128_000);
    }

    function test_GetEnergyFloor_EvmUnits() public {
        pricing.registerEnergyProfile(
            "gpu-001",
            provider,
            "rtx-4060-ti",
            165,
            300_000_000_000_000_000
        );
        vm.prank(publisher);
        pricing.publishEnergyRate(
            4_000_000_000_000_000_000,
            block.timestamp,
            "operator_reference"
        );

        (uint256 netFloor, bool valid, string memory reason) = pricing.getEnergyFloor(
            "gpu-001",
            1,
            3600,
            1_000_000_000_000_000_000
        );

        assertTrue(valid, reason);
        assertEq(netFloor, 198_000_000_000_000_000);
    }

    function test_GetEnergyFloor_MissingProfile() public {
        (uint256 netFloor, bool valid, ) = pricing.getEnergyFloor(
            "missing",
            1,
            3600,
            1_000_000_000_000_000_000
        );
        assertFalse(valid);
        assertEq(netFloor, 0);
    }

    function test_GetEnergyFloor_StaleRate() public {
        pricing.registerEnergyProfile(
            "gpu-001",
            provider,
            "rtx-4060-ti",
            165,
            300_000_000_000_000_000
        );
        vm.prank(publisher);
        pricing.publishEnergyRate(
            4_000_000_000_000_000_000,
            block.timestamp,
            "operator_reference"
        );

        vm.warp(block.timestamp + 301);
        (uint256 netFloor, bool valid, ) = pricing.getEnergyFloor(
            "gpu-001",
            1,
            3600,
            1_000_000_000_000_000_000
        );
        assertFalse(valid);
        assertEq(netFloor, 0);
    }

    function test_ProviderSetResourceTariff() public {
        pricing.registerEnergyProfile(
            "gpu-001",
            provider,
            "rtx-4060-ti",
            165,
            300_000_000_000_000_000
        );

        vm.prank(provider);
        pricing.setResourceTariff("gpu-001", 400_000_000_000_000_000);

        IEnergyPricing.EnergyProfile memory profile = pricing.getEnergyProfile("gpu-001");
        assertEq(profile.revision, 2);
        assertEq(profile.eurPerKwh, 400_000_000_000_000_000);
    }

    function test_ProviderSetResourceTariff_Unauthorized() public {
        pricing.registerEnergyProfile(
            "gpu-001",
            provider,
            "rtx-4060-ti",
            165,
            300_000_000_000_000_000
        );

        address attacker = makeAddr("attacker");
        vm.prank(attacker);
        vm.expectRevert();
        pricing.setResourceTariff("gpu-001", 400_000_000_000_000_000);
    }

    function test_GetEnergyFloor_InvalidGpuCount() public {
        pricing.registerEnergyProfile(
            "gpu-001",
            provider,
            "rtx-4060-ti",
            165,
            300_000_000_000_000_000
        );
        vm.prank(publisher);
        pricing.publishEnergyRate(
            4_000_000_000_000_000_000,
            block.timestamp,
            "operator_reference"
        );

        (uint256 netFloor, bool valid, ) = pricing.getEnergyFloor(
            "gpu-001",
            0,
            3600,
            1_000_000_000_000_000_000
        );
        assertFalse(valid);
        assertEq(netFloor, 0);
    }

    // #3673: publishEnergyRate must refuse observations that getEnergyFloor
    // would immediately reject, so a bad publish cannot evict a valid rate
    // and block every protected rental until the next publish.
    function test_PublishEnergyRate_RejectsFutureObservedAt() public {
        vm.prank(publisher);
        vm.expectRevert("Observed at is in the future");
        pricing.publishEnergyRate(
            4_000_000_000_000_000_000,
            block.timestamp + 1,
            "operator_reference"
        );
    }

    function test_PublishEnergyRate_RejectsStaleObservedAt() public {
        vm.warp(1_700_000_000);
        vm.prank(publisher);
        vm.expectRevert("Observed at is stale");
        pricing.publishEnergyRate(
            4_000_000_000_000_000_000,
            block.timestamp - 301,
            "operator_reference"
        );
    }

    function test_PublishEnergyRate_RejectsRegressionBehindStoredRate() public {
        vm.warp(1_700_000_000);
        vm.prank(publisher);
        pricing.publishEnergyRate(
            4_000_000_000_000_000_000,
            block.timestamp,
            "operator_reference"
        );

        // Fresh enough for maxRateAge but older than the stored observation.
        vm.prank(publisher);
        vm.expectRevert("Observed at regresses stored rate");
        pricing.publishEnergyRate(
            5_000_000_000_000_000_000,
            block.timestamp - 60,
            "operator_reference"
        );
    }

    function test_PublishEnergyRate_StillReplacesStaleRate() public {
        vm.warp(1_700_000_000);
        vm.prank(publisher);
        pricing.publishEnergyRate(
            4_000_000_000_000_000_000,
            block.timestamp,
            "operator_reference"
        );

        // Once the stored rate itself is stale, a fresh observation must
        // still be publishable.
        vm.warp(block.timestamp + 301);
        vm.prank(publisher);
        pricing.publishEnergyRate(
            5_000_000_000_000_000_000,
            block.timestamp,
            "operator_reference"
        );

        IEnergyPricing.EnergyRate memory rate = pricing.getEnergyRate();
        assertEq(rate.version, 2);
        assertEq(rate.aitPerEur, 5_000_000_000_000_000_000);
    }
}
