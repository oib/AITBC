// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/PerformanceVerifier.sol";

/// #3557 pins: updatePerformanceThreshold(ComputePower) must not emit a
/// fake old==new change, and re-authorizing a revoked oracle must not
/// list it twice in getAuthorizedOracles.

contract PerformanceVerifier3557Test is Test {
    PerformanceVerifier verifier;
    address oracle = address(0x0AC1E);

    function setUp() public {
        verifier = new PerformanceVerifier(address(0), address(0), address(0));
    }

    function test_ComputePowerThresholdReverts() public {
        vm.expectRevert("Invalid metric type");
        verifier.updatePerformanceThreshold(PerformanceVerifier.MetricType.ComputePower, 123);
        // The implemented types still work.
        verifier.updatePerformanceThreshold(PerformanceVerifier.MetricType.Accuracy, 95);
        assertEq(verifier.minAccuracy(), 95);
    }

    function test_ReauthorizedOracleListedOnce() public {
        verifier.authorizeOracle(oracle, 100);
        verifier.revokeOracle(oracle, "rotated");
        verifier.authorizeOracle(oracle, 100);

        address[] memory active = verifier.getAuthorizedOracles();
        assertEq(active.length, 1);
        assertEq(active[0], oracle);
    }
}
