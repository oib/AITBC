// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

import "forge-std/Test.sol";
import "../contracts/DynamicPricing.sol";
import "../contracts/IEnergyPricing.sol";

/// #3639 pins: energy profiles and the published rate can actually be
/// disabled (nothing used to write enabled = false), and pause covers the
/// energy setters publishEnergyRate/setResourceTariff.
contract DynamicPricingDisable3639Test is Test {
    DynamicPricing public pricing;
    address public publisher;
    address public provider;
    address public stranger;

    function setUp() public {
        publisher = makeAddr("publisher");
        provider = makeAddr("provider");
        stranger = makeAddr("stranger");
        pricing = new DynamicPricing();
        pricing.setEnergyPublisher(publisher);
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
    }

    function _floor() internal view returns (uint256, bool, string memory) {
        return pricing.getEnergyFloor("gpu-001", 1, 3600, 1e18);
    }

    function test_DisableEnergyProfile_StopsFloor() public {
        (, bool validBefore, ) = _floor();
        assertTrue(validBefore);

        pricing.disableEnergyProfile("gpu-001");

        IEnergyPricing.EnergyProfile memory profile = pricing.getEnergyProfile("gpu-001");
        assertFalse(profile.enabled);
        (, bool validAfter, string memory reason) = _floor();
        assertFalse(validAfter);
        assertEq(reason, "profile disabled");
    }

    function test_DisableEnergyProfile_UnknownReverts() public {
        vm.expectRevert("Profile not found");
        pricing.disableEnergyProfile("gpu-999");
    }

    function test_DisableEnergyProfile_TwiceReverts() public {
        pricing.disableEnergyProfile("gpu-001");
        vm.expectRevert("Profile already disabled");
        pricing.disableEnergyProfile("gpu-001");
    }

    function test_DisableEnergyProfile_NonOwnerReverts() public {
        vm.prank(stranger);
        vm.expectRevert();
        pricing.disableEnergyProfile("gpu-001");
    }

    function test_DisableEnergyProfile_ReregisterReenables() public {
        pricing.disableEnergyProfile("gpu-001");
        pricing.registerEnergyProfile(
            "gpu-001",
            provider,
            "rtx-4060-ti",
            165,
            300_000_000_000_000_000
        );
        assertTrue(pricing.getEnergyProfile("gpu-001").enabled);
    }

    function test_DisableEnergyRate_StopsFloor() public {
        pricing.disableEnergyRate();

        IEnergyPricing.EnergyRate memory rate = pricing.getEnergyRate();
        assertFalse(rate.enabled);
        assertEq(rate.version, 1); // history preserved
        (, bool valid, string memory reason) = _floor();
        assertFalse(valid);
        assertEq(reason, "rate disabled");
    }

    function test_DisableEnergyRate_TwiceReverts() public {
        pricing.disableEnergyRate();
        vm.expectRevert("Rate already disabled");
        pricing.disableEnergyRate();
    }

    function test_DisableEnergyRate_NonOwnerReverts() public {
        vm.prank(stranger);
        vm.expectRevert();
        pricing.disableEnergyRate();
    }

    function test_DisableEnergyRate_PublishReenables() public {
        pricing.disableEnergyRate();
        vm.warp(block.timestamp + 1);
        vm.prank(publisher);
        pricing.publishEnergyRate(
            4_100_000_000_000_000_000,
            block.timestamp,
            "operator_reference"
        );
        assertTrue(pricing.getEnergyRate().enabled);
        assertEq(pricing.getEnergyRate().version, 2);
    }

    function test_PauseBlocksEnergySetters() public {
        pricing.pause();

        vm.prank(provider);
        vm.expectRevert("Pausable: paused");
        pricing.setResourceTariff("gpu-001", 400_000_000_000_000_000);

        vm.prank(publisher);
        vm.expectRevert("Pausable: paused");
        pricing.publishEnergyRate(
            4_000_000_000_000_000_000,
            block.timestamp,
            "operator_reference"
        );
    }

    function test_UnpauseRestoresEnergySetters() public {
        pricing.pause();
        pricing.unpause();

        vm.prank(provider);
        pricing.setResourceTariff("gpu-001", 400_000_000_000_000_000);

        vm.warp(block.timestamp + 1);
        vm.prank(publisher);
        pricing.publishEnergyRate(
            4_100_000_000_000_000_000,
            block.timestamp,
            "operator_reference"
        );
        assertTrue(pricing.getEnergyRate().enabled);
    }
}
