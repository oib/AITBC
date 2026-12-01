// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/ContractRegistry.sol";
import "../contracts/StakingPoolFactory.sol";
import "../contracts/RewardDistributor.sol";
import "../contracts/PerformanceAggregator.sol";
import "../contracts/DAOGovernanceEnhanced.sol";
import "../contracts/AIToken.sol";

/// #3575 pins:
///  - ContractRegistry.upgrade() ignored its argument, bumped `version`
///    and desynced getVersion() from contractVersions[registryId] while
///    claiming "supports upgrades";
///  - consumers cached registry addresses once in initialize(), so an
///    owner updateContract() repoint never reached them — each now has an
///    owner-only refreshDependencies() that re-resolves at call time.

contract DummyDep3575 {
    uint256 public marker;
}

contract RegistryUpgrade3575Test is Test {
    ContractRegistry registry;
    DummyDep3575 depA;
    DummyDep3575 depB;
    address other = address(0xBEEF);

    function setUp() public {
        registry = new ContractRegistry();
        depA = new DummyDep3575();
        depB = new DummyDep3575();
    }

    function _id(string memory name) internal pure returns (bytes32) {
        return keccak256(abi.encodePacked(name));
    }

    /// Low-level call so the pin dies behaviorally (missing function →
    /// success=false) rather than failing to compile against unfixed code.
    function _refresh(address consumer) internal returns (bool ok) {
        (ok, ) = consumer.call(abi.encodeWithSignature("refreshDependencies()"));
    }

    function test_RegistryUpgradeReverts() public {
        vm.expectRevert();
        registry.upgrade(address(depA));
        assertEq(registry.getVersion(), 1, "version must not move on a fake upgrade");
    }

    function test_StakingPoolFactoryRefreshFollowsRepoint() public {
        AIToken token = new AIToken(1_000_000e18);
        StakingPoolFactory factory = new StakingPoolFactory(address(token));
        DummyDep3575 aggA = new DummyDep3575();
        DummyDep3575 aggB = new DummyDep3575();
        DummyDep3575 dist = new DummyDep3575();

        registry.registerContract(_id("StakingPoolFactory"), address(factory));
        registry.registerContract(_id("PerformanceAggregator"), address(aggA));
        registry.registerContract(_id("RewardDistributor"), address(dist));
        factory.initialize(address(registry));
        assertEq(address(factory.performanceAggregator()), address(aggA));

        registry.updateContract(_id("PerformanceAggregator"), address(aggB));
        assertEq(address(factory.performanceAggregator()), address(aggA), "cached dep is stale until refresh");

        assertTrue(_refresh(address(factory)), "refreshDependencies must exist and succeed");
        assertEq(address(factory.performanceAggregator()), address(aggB), "refresh must follow the repoint");
    }

    function test_RewardDistributorRefreshFollowsRepointAndDeregister() public {
        RewardDistributor distributor = new RewardDistributor();
        DummyDep3575 aggA = new DummyDep3575();
        DummyDep3575 aggB = new DummyDep3575();
        DummyDep3575 spf = new DummyDep3575();

        registry.registerContract(_id("RewardDistributor"), address(distributor));
        registry.registerContract(_id("PerformanceAggregator"), address(aggA));
        registry.registerContract(_id("StakingPoolFactory"), address(spf));
        distributor.initialize(address(registry));
        assertEq(distributor.performanceAggregator(), address(aggA));

        registry.updateContract(_id("PerformanceAggregator"), address(aggB));
        assertTrue(_refresh(address(distributor)));
        assertEq(distributor.performanceAggregator(), address(aggB));

        registry.deregisterContract(_id("PerformanceAggregator"));
        assertTrue(_refresh(address(distributor)));
        assertEq(distributor.performanceAggregator(), address(0), "deregistered dep must resolve to zero");
    }

    function test_PerformanceAggregatorRefreshFollowsRepoint() public {
        PerformanceAggregator aggregator = new PerformanceAggregator();
        DummyDep3575 verifier = new DummyDep3575();
        DummyDep3575 bountyA = new DummyDep3575();
        DummyDep3575 bountyB = new DummyDep3575();
        DummyDep3575 staking = new DummyDep3575();

        registry.registerContract(_id("PerformanceAggregator"), address(aggregator));
        registry.registerContract(_id("PerformanceVerifier"), address(verifier));
        registry.registerContract(_id("AgentBounty"), address(bountyA));
        registry.registerContract(_id("AgentStaking"), address(staking));
        aggregator.initialize(address(registry));
        assertEq(aggregator.agentBounty(), address(bountyA));

        registry.updateContract(_id("AgentBounty"), address(bountyB));
        assertTrue(_refresh(address(aggregator)));
        assertEq(aggregator.agentBounty(), address(bountyB));
        assertEq(aggregator.agentStaking(), address(staking), "untouched deps must be re-resolved identically");
    }

    function test_DAOGovernanceEnhancedRefreshFollowsRepoint() public {
        AIToken gov = new AIToken(1_000_000e18);
        DAOGovernanceEnhanced dao = new DAOGovernanceEnhanced(address(gov), 1e18);
        DummyDep3575 treasA = new DummyDep3575();
        DummyDep3575 treasB = new DummyDep3575();

        registry.registerContract(_id("DAOGovernanceEnhanced"), address(dao));
        registry.registerContract(_id("TreasuryManager"), address(treasA));
        dao.initialize(address(registry));
        assertEq(address(dao.treasuryManager()), address(treasA));

        registry.updateContract(_id("TreasuryManager"), address(treasB));
        assertTrue(_refresh(address(dao)));
        assertEq(address(dao.treasuryManager()), address(treasB));
    }

    function test_RefreshDependenciesIsOwnerOnly() public {
        RewardDistributor distributor = new RewardDistributor();
        registry.registerContract(_id("RewardDistributor"), address(distributor));
        distributor.initialize(address(registry));

        vm.prank(other);
        (bool ok, ) = address(distributor).call(abi.encodeWithSignature("refreshDependencies()"));
        assertFalse(ok, "non-owner refresh must revert");
    }
}
