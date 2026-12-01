// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/DAOGovernanceEnhanced.sol";
import "../contracts/ContractRegistry.sol";
import "@openzeppelin/contracts/token/ERC20/ERC20.sol";

contract Cc3585Token is ERC20 {
    constructor() ERC20("Mock Token", "MTK") {
        _mint(msg.sender, 1_000_000 * 10 ** 18);
    }
}

/// Stand-in for the (nonexistent) CrossChainGovernance implementation.
contract MockCrossChain3585 {
    function submitCrossChainProposal(uint256, bytes32) external {}

    function validateCrossChainVote(uint256, bytes32) external {}

    function executeCrossChainProposal(uint256) external {}

    function getCrossChainProposal(uint256) external pure returns (bytes32, uint256, bool) {
        return (bytes32(0), 0, false);
    }
}

/// Inert stub — registry entries only need code at the address.
contract Marker3585 {}

/// Minimal PerformanceAggregator — _updateVotingPower calls
/// getReputationScore + calculateAPYMultiplier on every stake.
contract StubPerformanceAggregator3585 {
    function getReputationScore(address) external pure returns (uint256) {
        return 0;
    }

    function calculateAPYMultiplier(uint256) external pure returns (uint256) {
        return 10000; // 1x
    }
}

/**
 * Pins issue #3585: DAOGovernanceEnhanced's cross-chain dependency is an
 * explicit owner opt-in, not a ContractRegistry auto-resolution. Before
 * the fix, initialize()/refreshDependencies() bound whatever contract was
 * registered under keccak256("CrossChainGovernance") — an unimplemented
 * id — and auto-allowlisted it, making any registered contract a
 * legitimate proposal execution target and validateCrossChainVote
 * passthrough with no on-chain interface check.
 *
 *  - setCrossChainGovernance binds the contract AND allowlists it (the
 *    allowlist entry is what lets a passed CROSS_CHAIN proposal execute
 *    submitCrossChainProposal(uint256,bytes32) on the bound contract —
 *    the end-to-end execution pin lives in
 *    DAOGovernanceEnhancedCrossChain3604.t.sol);
 *  - setCrossChainGovernance(address(0)) clears the binding AND revokes
 *    the allowlist entry of the previously bound address;
 *  - the setter is owner-only and rejects the governance token;
 *  - refreshDependencies() must not touch the owner-set binding — an
 *    owner opt-in persists across registry repoints, and a registry id
 *    must never silently (re)bind or allowlist it.
 */
contract DAOGovernanceEnhanced3585Test is Test {
    Cc3585Token token;
    ContractRegistry registry;
    DAOGovernanceEnhanced dao;
    MockCrossChain3585 cc;
    MockCrossChain3585 ccOther;

    address voter = address(0xA77AC);
    address stranger = address(0x5E7715);

    function setUp() public {
        token = new Cc3585Token();
        token.transfer(voter, 10_000 * 10 ** 18);
        registry = new ContractRegistry();
        cc = new MockCrossChain3585();
        ccOther = new MockCrossChain3585();
        dao = new DAOGovernanceEnhanced(address(token), 1 * 10 ** 18);

        // Pre-register the ids initialize() looks up. The
        // "CrossChainGovernance" id IS registered — the decisive setup:
        // a registered id alone must never bind the dependency.
        registry.registerContract(
            keccak256(abi.encodePacked("DAOGovernanceEnhanced")), address(new Marker3585())
        );
        registry.registerContract(
            keccak256(abi.encodePacked("TreasuryManager")), address(new Marker3585())
        );
        registry.registerContract(
            keccak256(abi.encodePacked("PerformanceAggregator")), address(new StubPerformanceAggregator3585())
        );
        registry.registerContract(
            keccak256(abi.encodePacked("CrossChainGovernance")), address(cc)
        );
        dao.initialize(address(registry));
    }

    function _stakeVoter() internal {
        vm.startPrank(voter);
        token.approve(address(dao), 10_000 * 10 ** 18);
        dao.stake(2 * 10 ** 18);
        vm.stopPrank();
    }

    /// With the id registered, initialize() must still leave the
    /// dependency unset — registry state is not consent (#3585).
    function test_InitializeDoesNotBindRegisteredId() public {
        assertEq(address(dao.crossChainGovernance()), address(0));
        assertFalse(dao.allowedTargets(address(cc)));
    }

    /// The owner setter binds the contract and allowlists it — the
    /// allowlist entry is required for CROSS_CHAIN proposal execution.
    /// Rebinding to a different address keeps the previous allowlist
    /// entry (the owner may revoke it via setTargetAllowed).
    function test_SetterBindsAndAllowlists() public {
        dao.setCrossChainGovernance(address(cc));
        assertEq(address(dao.crossChainGovernance()), address(cc));
        assertTrue(dao.allowedTargets(address(cc)));

        dao.setCrossChainGovernance(address(ccOther));
        assertEq(address(dao.crossChainGovernance()), address(ccOther));
        assertTrue(dao.allowedTargets(address(ccOther)));
        assertTrue(dao.allowedTargets(address(cc)), "rebind leaves prior entry for owner revocation");
    }

    /// address(0) disables the feature AND revokes the allowlist entry of
    /// the previously bound address; afterwards cross-chain submission
    /// reverts as unconfigured.
    function test_SetterZeroClearsBindingAndAllowlist() public {
        dao.setCrossChainGovernance(address(cc));
        assertTrue(dao.allowedTargets(address(cc)));

        dao.setCrossChainGovernance(address(0));
        assertEq(address(dao.crossChainGovernance()), address(0));
        assertFalse(dao.allowedTargets(address(cc)));

        // Clearing an already-clear binding is a no-op that does not revert.
        dao.setCrossChainGovernance(address(0));
        assertEq(address(dao.crossChainGovernance()), address(0));

        _stakeVoter();
        vm.roll(block.number + 1);
        vm.prank(voter);
        vm.expectRevert("Cross-chain governance not configured");
        dao.submitCrossChainProposal(7, bytes32(uint256(1)), "cc");
    }

    /// Only the owner may bind — a stranger cannot point the DAO's
    /// cross-chain passthrough and proposal target at an arbitrary
    /// contract.
    function test_SetterIsOwnerOnly() public {
        vm.prank(stranger);
        vm.expectRevert();
        dao.setCrossChainGovernance(address(cc));
        assertEq(address(dao.crossChainGovernance()), address(0));
        assertFalse(dao.allowedTargets(address(cc)));
    }

    /// The governance token can never be a proposal target — the setter
    /// enforces the same invariant as setTargetAllowed.
    function test_SetterRejectsGovernanceToken() public {
        vm.expectRevert("Governance token is not a proposal target");
        dao.setCrossChainGovernance(address(token));
        assertEq(address(dao.crossChainGovernance()), address(0));
    }

    /// refreshDependencies() re-resolves the registry integrations but
    /// must NOT touch the owner-set cross-chain binding: repointing the
    /// "CrossChainGovernance" id and refreshing must neither rebind nor
    /// allowlist the registry entry.
    function test_RefreshDependenciesLeavesOwnerBinding() public {
        dao.setCrossChainGovernance(address(cc));

        registry.updateContract(
            keccak256(abi.encodePacked("CrossChainGovernance")), address(ccOther)
        );
        dao.refreshDependencies();

        assertEq(address(dao.crossChainGovernance()), address(cc), "refresh must not rebind from the registry");
        assertTrue(dao.allowedTargets(address(cc)));
        assertFalse(dao.allowedTargets(address(ccOther)), "refresh must not allowlist the registry entry");
    }
}
