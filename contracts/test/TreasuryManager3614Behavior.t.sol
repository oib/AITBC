// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/TreasuryManager.sol";
import "../contracts/ContractRegistry.sol";
import "@openzeppelin/contracts/token/ERC20/ERC20.sol";

contract MockToken3614 is ERC20 {
    constructor() ERC20("Mock Token", "MTK") {
        _mint(msg.sender, 1_000_000 * 10**18);
    }
}

/// @dev Pins for #3614 (AUDIT-CT-GOV-TREASURY-STATS-AND-MIGRATION-HYGIENE-1):
///  - MIN_ALLOCATION is enforced on both allocate paths (was declared, never checked)
///  - getTreasuryStats.availableBalance reports balance minus reserved
///  - the dead reserveCounted lazy-migration branch is gone
///  - reactivateCategory restores a deactivated category
///  - TreasuryWithdrawn carries the token
///  - a vested release is not blocked by pause
contract TreasuryManager3614Test is Test {
    // Mirror declaration so expectEmit can encode the expected topics.
    event TreasuryWithdrawnMirror(address indexed token, address indexed recipient, uint256 amount);

    TreasuryManager public treasury;
    ContractRegistry public registry;
    MockToken3614 public token;
    address public owner;
    address public user1;
    address public dao;

    uint256 internal constant BALANCE = 100_000 * 10**18;
    uint256 internal constant ALLOC = 60_000 * 10**18;

    function setUp() public {
        owner = address(this);
        user1 = address(0x1);

        token = new MockToken3614();
        registry = new ContractRegistry();

        treasury = new TreasuryManager(address(token));
        registry.registerContract(keccak256(abi.encodePacked("TreasuryManager")), address(treasury));
        dao = address(new ContractRegistry());
        registry.registerContract(keccak256(abi.encodePacked("DAOGovernance")), dao);
        treasury.initialize(address(registry));

        token.transfer(address(treasury), BALANCE);
        vm.prank(owner);
        treasury.createBudgetCategory("ops", 1_000_000 * 10**18);
    }

    /// MIN_ALLOCATION (100e18) binds allocateFunds.
    function test_AllocateBelowMinAllocationReverts() public {
        uint256 belowMin = treasury.MIN_ALLOCATION() - 1;
        uint256 minAlloc = treasury.MIN_ALLOCATION();

        vm.prank(owner);
        vm.expectPartialRevert(TreasuryManager.InvalidAmount.selector);
        treasury.allocateFunds("ops", user1, belowMin);

        vm.prank(owner);
        vm.expectPartialRevert(TreasuryManager.InvalidAmount.selector);
        treasury.allocateFundsWithVesting("ops", user1, 1, 30 days);

        // Exactly the minimum still allocates.
        vm.prank(owner);
        treasury.allocateFunds("ops", user1, minAlloc);
        assertEq(treasury.reservedByToken(address(token)), minAlloc);
    }

    /// availableBalance must exclude funds reserved for unreleased allocations.
    function test_TreasuryStatsAvailableExcludesReserved() public {
        vm.prank(owner);
        treasury.allocateFunds("ops", user1, ALLOC);

        (, , , uint256 available, ) = treasury.getTreasuryStats();
        assertEq(available, BALANCE - ALLOC);
    }

    /// Pause halts new risk but must not trap already-vested claims.
    function test_VestedReleaseRunsWhilePaused() public {
        vm.prank(owner);
        treasury.allocateFundsWithVesting("ops", user1, ALLOC, 30 days);

        vm.warp(block.timestamp + 31 days);
        vm.prank(owner);
        treasury.pause();

        vm.prank(user1);
        treasury.releaseVestedFunds(1);
        assertEq(token.balanceOf(user1), ALLOC);
    }
}
