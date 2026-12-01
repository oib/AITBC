// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/TreasuryManager.sol";
import "../contracts/ContractRegistry.sol";
import "@openzeppelin/contracts/token/ERC20/ERC20.sol";

contract Pause3797MockToken is ERC20 {
    constructor() ERC20("Mock Token", "MTK") {
        _mint(msg.sender, 1_000_000 * 10**18);
    }
}

/// #3797 pins (PAUSE-GATE-TM-1, follow-through from the #3793 pause-gate
/// census): TreasuryManager.pause() gated budget/allocation management
/// but NOT the two treasury outflows — releaseVestedFunds paid vested
/// allocations and governanceWithdraw swept any token (including the
/// reserve backing unreleased allocations) while paused. Per the
/// pause-gates-value-moving-completions ruling both now carry
/// whenNotPaused. emergencyWithdraw (owner escape) and the category
/// admin functions stay open.
contract TreasuryPause3797Test is Test {
    TreasuryManager public treasury;
    ContractRegistry public registry;
    Pause3797MockToken public token;
    address public owner;
    address public user1;
    address public dao;

    uint256 internal constant BALANCE = 100_000 * 10**18;
    uint256 internal constant ALLOC = 60_000 * 10**18;

    function setUp() public {
        owner = address(this);
        user1 = address(0x1);

        token = new Pause3797MockToken();
        registry = new ContractRegistry();

        treasury = new TreasuryManager(address(token));
        registry.registerContract(keccak256(abi.encodePacked("TreasuryManager")), address(treasury));
        // registerContract requires code at the address; a second registry
        // instance stands in as the DAO (same pattern as #1104/#3600).
        dao = address(new ContractRegistry());
        registry.registerContract(keccak256(abi.encodePacked("DAOGovernance")), dao);
        treasury.initialize(address(registry));

        token.transfer(address(treasury), BALANCE);
        vm.prank(owner);
        treasury.createBudgetCategory("ops", 1_000_000 * 10**18);
    }

    function _allocateFullyVested() internal {
        vm.prank(owner);
        treasury.allocateFundsWithVesting("ops", user1, ALLOC, 30 days);
        // Past the full vesting period: without whenNotPaused the release
        // below would transfer the whole ALLOC to the recipient.
        vm.warp(block.timestamp + 31 days);
    }

    /// The audit repro: a fully-vested allocation must not pay out while
    /// paused; the claim survives and releases after unpause.
    function test_PauseBlocksReleaseVestedFunds() public {
        _allocateFullyVested();
        assertEq(treasury.getVestedAmount(1), ALLOC);

        vm.prank(owner);
        treasury.pause();

        vm.prank(user1);
        vm.expectRevert("Pausable: paused");
        treasury.releaseVestedFunds(1);
        assertEq(token.balanceOf(user1), 0);
        assertEq(treasury.reservedByToken(address(token)), ALLOC);

        vm.prank(owner);
        treasury.unpause();
        vm.prank(user1);
        treasury.releaseVestedFunds(1);
        assertEq(token.balanceOf(user1), ALLOC);
        assertEq(treasury.reservedByToken(address(token)), 0);
    }

    /// The other outflow: the DAO sweep of ANY token — including the
    /// reserve backing unreleased allocations — must also stop while
    /// paused.
    function test_PauseBlocksGovernanceWithdraw() public {
        _allocateFullyVested();

        vm.prank(owner);
        treasury.pause();

        vm.prank(dao);
        vm.expectRevert("Pausable: paused");
        treasury.governanceWithdraw(address(token), 50_000 * 10**18);
        assertEq(token.balanceOf(dao), 0);
        assertEq(token.balanceOf(address(treasury)), BALANCE);

        // Unpause restores the sweep.
        vm.prank(owner);
        treasury.unpause();
        vm.prank(dao);
        treasury.governanceWithdraw(address(token), 1_000 * 10**18);
        assertEq(token.balanceOf(dao), 1_000 * 10**18);
    }

    /// Owner escape stays open during a pause (same ruling as
    /// refundEscrow/cancelBridge): emergencyWithdraw is deliberately not
    /// gated, and it remains capped at the unreserved balance so the
    /// allocation reserve is untouched.
    function test_PauseKeepsEmergencyWithdrawOpen() public {
        vm.prank(owner);
        treasury.allocateFunds("ops", user1, ALLOC);
        vm.prank(owner);
        treasury.pause();

        uint256 unreserved = BALANCE - ALLOC;
        uint256 ownerBefore = token.balanceOf(owner);
        vm.prank(owner);
        treasury.emergencyWithdraw(address(token), unreserved);
        assertEq(token.balanceOf(owner) - ownerBefore, unreserved);
        // The reserved ALLOC still backs the allocation.
        assertEq(token.balanceOf(address(treasury)), ALLOC);
        assertEq(treasury.reservedByToken(address(token)), ALLOC);
    }

    /// releaseVestedFunds has three authorized callers; the pause gate
    /// binds the owner caller too, not just the recipient.
    function test_PauseBlocksOwnerReleaseCaller() public {
        _allocateFullyVested();

        vm.prank(owner);
        treasury.pause();

        vm.prank(owner);
        vm.expectRevert("Pausable: paused");
        treasury.releaseVestedFunds(1);
        assertEq(token.balanceOf(user1), 0);
    }
}
