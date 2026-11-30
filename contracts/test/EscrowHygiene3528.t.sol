// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/EscrowService.sol";
import "../contracts/AIPowerRental.sol";
import "../contracts/PaymentProcessor.sol";
import "../contracts/ZKReceiptVerifier.sol";
import "../contracts/mocks/MockEnergyPricing.sol";
import "../contracts/IEnergyPricing.sol";
import "../contracts/AIToken.sol";

/// #3528 pins: dead constructor deps are gone (params kept, zero allowed),
/// the mock energy floor computes from gpuCount/duration/scale, and
/// publishEnergyRate bumps version/submittedAt.
contract EscrowHygiene3528Test is Test {
    AIToken token;
    MockEnergyPricing energy;
    address provider = makeAddr("provider");

    uint256 constant FLOOR = 0.5e18; // reference: 1 GPU × 3600 s @ 1e18 scale

    function setUp() public {
        token = new AIToken(0);
        vm.warp(block.timestamp + 2 days);
        energy = new MockEnergyPricing(provider, "rtx4090", FLOOR, 1);
    }

    function test_MockFloorScalesWithGpuCountAndDuration() public {
        // reference job: 1 GPU × 3600 s
        (uint256 fRef,,) = energy.getEnergyFloor("gpu-1", 1, 3600, 1e18);
        assertEq(fRef, FLOOR);
        // 2 GPUs × 7200 s → 4× the reference floor
        (uint256 fBig,,) = energy.getEnergyFloor("gpu-1", 2, 7200, 1e18);
        assertEq(fBig, FLOOR * 4);
        // half a GPU-hour of work → quarter floor
        (uint256 fSmall,,) = energy.getEnergyFloor("gpu-1", 1, 900, 1e18);
        assertEq(fSmall, FLOOR / 4);
    }

    function test_MockFloorRejectsZeroInputs() public {
        (, bool vGpu,) = energy.getEnergyFloor("gpu-1", 0, 3600, 1e18);
        (, bool vDur,) = energy.getEnergyFloor("gpu-1", 1, 0, 1e18);
        assertFalse(vGpu);
        assertFalse(vDur);
    }

    function test_PublishEnergyRateBumpsVersionAndSubmittedAt() public {
        IEnergyPricing.EnergyRate memory before_ = energy.getEnergyRate();
        vm.warp(block.timestamp + 1 hours);
        energy.publishEnergyRate(2e18, block.timestamp, "test");
        IEnergyPricing.EnergyRate memory after_ = energy.getEnergyRate();
        assertEq(after_.version, before_.version + 1);
        assertEq(after_.submittedAt, block.timestamp);
        assertEq(after_.aitPerEur, 2e18);
    }

    function test_ZeroDeadDepsAccepted() public {
        // Params kept for deploy-script compatibility; the contracts never
        // read them, so zero addresses must deploy cleanly now.
        new EscrowService(address(token), address(0), address(0));
        new PaymentProcessor(address(token), address(0));
        new AIPowerRental(address(token), address(new ZKReceiptVerifier()), address(0));
    }
}
