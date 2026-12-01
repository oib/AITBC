// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/PerformanceAggregator.sol";

/// #3560 pins: reputation is a weighted average (a score-0 report can no
/// longer saturate MAX_REPUTATION), the earnings bonus uses the documented
/// 10%-per-decade scale, and decay applies on read between updates.
contract PerfReputation3560Test is Test {
    PerformanceAggregator agg;
    address agent = address(0xAA);

    function setUp() public {
        agg = new PerformanceAggregator();
    }

    function test_ScoreZeroReportCannotSaturate() public {
        // Worst report: score 0 on a positive task. Old clamped sum gave
        // 0 + 10000 completion + bonuses -> MAX_REPUTATION.
        agg.updateAgentPerformance(agent, 0);
        uint256 rep = agg.getReputationScore(agent);
        // Weighted: 0*0.7 + 10000*0.2 + 0*0.1 = 2000.
        assertEq(rep, 2000);
        assertLt(rep, agg.MAX_REPUTATION() / 2);
    }

    function test_PerfectReportReachesMax() public {
        agg.updateAgentPerformanceDetailed(agent, 10000, 10000, 0, "task", true);
        assertEq(agg.getReputationScore(agent), agg.MAX_REPUTATION());
    }

    function test_EarningsBonusUsesDocumentedScale() public {
        address rich = address(0xB1);
        address poor = address(0xB2);
        // Same score/accuracy; only earnings differ (10 vs 0 -> log10 1 vs 0
        // -> 1000 vs 0 bonus at the documented 10%-per-decade scale).
        agg.updateAgentPerformanceDetailed(rich, 8000, 5000, 10, "task", true);
        agg.updateAgentPerformanceDetailed(poor, 8000, 5000, 0, "task", true);
        assertEq(agg.getReputationScore(rich) - agg.getReputationScore(poor), 1000);
    }

    function test_EarningsBonusCappedAt20Percent() public {
        // earnings >= 1e10 hits the log10 cap of 10 -> 10000 raw, clamped 2000.
        agg.updateAgentPerformanceDetailed(agent, 0, 0, 1e12, "task", true);
        // blended = 0 (score 0, completion 10000*0.2? isPositive=true -> 2000,
        // accuracy 0) + 2000 bonus = 4000
        assertEq(agg.getReputationScore(agent), 4000);
    }

    function test_DecayAppliesOnRead() public {
        agg.updateAgentPerformance(agent, 8000);
        (, , , , , uint256 lastUpdated, uint256 storedRep, , ) = _metrics(agent);
        assertGt(storedRep, 0);

        vm.warp(lastUpdated + 30 days);
        // 30 days * REPUTATION_DECAY_RATE(100)/day = 3000 points of decay,
        // visible on read without any new update.
        assertEq(agg.getReputationScore(agent), storedRep - 3000);
    }

    function _metrics(address a) internal view returns (
        uint256, uint256, uint256, uint256, uint256, uint256, uint256, uint256, uint256
    ) {
        return agg.agentMetrics(a);
    }
}
