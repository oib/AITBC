// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/PerformanceAggregator.sol";

/// #3561 pins: history trimming uses a ring buffer (O(1), chronological
/// reads preserved) and batchUpdatePerformance emits only applied rows.
contract PerfHistoryRing3561Test is Test {
    PerformanceAggregator agg;
    address agent = address(0xAA);

    function setUp() public {
        agg = new PerformanceAggregator();
    }

    function test_RingBufferTrimsWithoutShift() public {
        // 1005 updates: 5 oldest records must be evicted, length stays 1000.
        for (uint256 i = 0; i < 1005; i++) {
            agg.updateAgentPerformance(agent, 5000);
        }

        uint256[] memory history = agg.getPerformanceHistory(agent);
        assertEq(history.length, agg.MAX_HISTORY_RECORDS());
        assertGt(agg.agentHistoryHead(agent), 0);

        // Chronological order preserved: first live record is id 6
        // (ids 1-5 evicted), last is id 1005.
        assertEq(history[0], 6);
        assertEq(history[history.length - 1], 1005);
        for (uint256 i = 1; i < history.length; i++) {
            assertEq(history[i], history[i - 1] + 1);
        }

        // Evicted records are deleted; live ones intact.
        assertEq(agg.recordToAgent(5), address(0));
        assertEq(agg.recordToAgent(6), agent);
        (, address evictedAgent, , , , , , ) = agg.performanceRecords(5);
        assertEq(evictedAgent, address(0));
        (, address liveAgent, , , , , , ) = agg.performanceRecords(6);
        assertEq(liveAgent, agent);
    }

    function test_SmallHistoryUnchanged() public {
        agg.updateAgentPerformance(agent, 5000);
        agg.updateAgentPerformance(agent, 6000);
        uint256[] memory history = agg.getPerformanceHistory(agent);
        assertEq(history.length, 2);
        assertEq(history[0], 1);
        assertEq(history[1], 2);
        assertEq(agg.agentHistoryHead(agent), 0);
    }

    function test_BatchEmitsOnlyAppliedRows() public {
        address a1 = address(0xB1);
        address a2 = address(0xB2);
        address[] memory agents = new address[](3);
        agents[0] = a1;
        agents[1] = address(0); // skipped
        agents[2] = a2;
        uint256[] memory scores = new uint256[](3);
        scores[0] = 5000;
        scores[1] = 5000;
        scores[2] = 99999; // above MAX_REPUTATION — skipped

        vm.recordLogs();
        agg.batchUpdatePerformance(agents, scores);
        Vm.Log[] memory logs = vm.getRecordedLogs();

        // Find the BatchPerformanceUpdated log and decode its arrays.
        bytes32 topic = keccak256("BatchPerformanceUpdated(address[],uint256[])");
        bool found;
        for (uint256 i = 0; i < logs.length; i++) {
            if (logs[i].topics[0] == topic) {
                found = true;
                (address[] memory evAgents, uint256[] memory evScores) =
                    abi.decode(logs[i].data, (address[], uint256[]));
                assertEq(evAgents.length, 1);
                assertEq(evAgents[0], a1);
                assertEq(evScores[0], 5000);
            }
        }
        assertTrue(found, "BatchPerformanceUpdated not emitted");
    }
}
