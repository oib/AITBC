// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/PerformanceAggregator.sol";
import "../contracts/ContractRegistry.sol";

/// #3563 pins: getAggregatorStats returns real counters, initialize
/// tolerates unregistered optional integrations, and averageAccuracy is
/// not diluted by plain updates.
contract PerfStats3563Test is Test {
    PerformanceAggregator agg;
    ContractRegistry registry;
    address agentA = address(0xA1);
    address agentB = address(0xA2);

    function setUp() public {
        agg = new PerformanceAggregator();
        registry = new ContractRegistry();
        // initialize() self-registers its id only as a fallback and that
        // call would revert (registry owner is this test, not agg), so
        // pre-register like a real deployment does.
        registry.registerContract(
            keccak256(abi.encodePacked("PerformanceAggregator")),
            address(agg)
        );
    }

    function test_AggregatorStatsRealCounters() public {
        (uint256 t0, , , ) = agg.getAggregatorStats();
        assertEq(t0, 0);

        agg.updateAgentPerformance(agentA, 8000);
        agg.updateAgentPerformance(agentB, 6000);

        (uint256 totalAgents, uint256 totalRecords, uint256 avgRep, uint256 active) = agg.getAggregatorStats();
        assertEq(totalAgents, 2);
        assertEq(totalRecords, 2);
        assertEq(active, 2);
        assertGt(avgRep, 0);
        assertLe(avgRep, agg.MAX_REPUTATION());
    }

    function test_AverageReputationTracksSum() public {
        agg.updateAgentPerformance(agentA, 10000);
        agg.updateAgentPerformance(agentA, 0);
        // Second update replaces the stored rep — the sum must not
        // double count the agent.
        (uint256 totalAgents, , uint256 avgRep, ) = agg.getAggregatorStats();
        assertEq(totalAgents, 1);
        (,,,,,, uint256 storedRep, ,) = agg.agentMetrics(agentA);
        assertApproxEqAbs(avgRep, storedRep, 1);
    }

    function test_ActiveWindowExpires() public {
        agg.updateAgentPerformance(agentA, 8000);
        vm.warp(block.timestamp + agg.ACTIVE_WINDOW_SECONDS() + 1);
        (, , , uint256 active) = agg.getAggregatorStats();
        assertEq(active, 0);
        // A new update re-arms the window for that agent only.
        agg.updateAgentPerformance(agentA, 8000);
        (, , , active) = agg.getAggregatorStats();
        assertEq(active, 1);
    }

    function test_InitializeToleratesMissingIntegrations() public {
        agg.initialize(address(registry));
        assertEq(agg.agentStaking(), address(0));
        assertEq(agg.agentBounty(), address(0));
        assertEq(agg.performanceVerifier(), address(0));
    }

    function test_PlainUpdatesDoNotDiluteAccuracy() public {
        agg.updateAgentPerformanceDetailed(agentA, 8000, 9000, 0, "task", true);
        for (uint256 i = 0; i < 9; i++) {
            agg.updateAgentPerformance(agentA, 8000);
        }
        (,,, uint256 avgAcc, , , , , uint256 samples) = agg.agentMetrics(agentA);
        assertEq(avgAcc, 9000);
        assertEq(samples, 1);
    }

    function test_MixedAccuracySamplesWeighted() public {
        agg.updateAgentPerformanceDetailed(agentA, 8000, 9000, 0, "t", true);
        agg.updateAgentPerformanceDetailed(agentA, 8000, 3000, 0, "t", true);
        (,,, uint256 avgAcc, , , , , uint256 samples) = agg.agentMetrics(agentA);
        assertEq(avgAcc, 6000);
        assertEq(samples, 2);
    }
}
