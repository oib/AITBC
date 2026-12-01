// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/TreasuryManager.sol";
import "../contracts/ContractRegistry.sol";
import "@openzeppelin/contracts/token/ERC20/ERC20.sol";

contract MockToken1104 is ERC20 {
    constructor() ERC20("Mock Token", "MTK") {
        _mint(msg.sender, 1_000_000 * 10**18);
    }
}

/// @dev Pins for #1104: allocations reserve against the unreserved balance,
/// emergencyWithdraw is capped at the unreserved part, releases free the
/// reserve, and the DAO-only governanceWithdraw is the escape path.
contract TreasuryReserve1104Test is Test {
    TreasuryManager public treasury;
    ContractRegistry public registry;
    MockToken1104 public token;
    address public owner;
    address public user1;
    address public dao;

    uint256 internal constant BALANCE = 100_000 * 10**18;
    uint256 internal constant ALLOC = 60_000 * 10**18;

    function setUp() public {
        owner = address(this);
        user1 = address(0x1);

        token = new MockToken1104();
        registry = new ContractRegistry();

        treasury = new TreasuryManager(address(token));
        registry.registerContract(keccak256(abi.encodePacked("TreasuryManager")), address(treasury));
        // registerContract requires code at the address and one id per
        // address; a second registry instance stands in as the DAO.
        dao = address(new ContractRegistry());
        registry.registerContract(keccak256(abi.encodePacked("DAOGovernance")), dao);
        treasury.initialize(address(registry));

        token.transfer(address(treasury), BALANCE);
        vm.prank(owner);
        treasury.createBudgetCategory("ops", 1_000_000 * 10**18);
    }

    function test_SecondAllocationCannotExceedUnreservedBalance() public {
        vm.prank(owner);
        treasury.allocateFunds("ops", user1, ALLOC);
        assertEq(treasury.reservedByToken(address(token)), ALLOC);

        // Budget still has room (1M - 60k) but only 40k is unreserved.
        vm.prank(owner);
        vm.expectPartialRevert(TreasuryManager.InsufficientBalance.selector);
        treasury.allocateFunds("ops", user1, 50_000 * 10**18);

        // Exactly the unreserved remainder still fits.
        vm.prank(owner);
        treasury.allocateFunds("ops", user1, 40_000 * 10**18);
        assertEq(treasury.reservedByToken(address(token)), BALANCE);
    }

    function test_EmergencyWithdrawCappedAtUnreserved() public {
        vm.prank(owner);
        treasury.allocateFunds("ops", user1, ALLOC);

        uint256 unreserved = BALANCE - ALLOC;
        uint256 ownerBefore = token.balanceOf(owner);

        vm.prank(owner);
        vm.expectPartialRevert(TreasuryManager.InsufficientBalance.selector);
        treasury.emergencyWithdraw(address(token), unreserved + 1);

        vm.prank(owner);
        treasury.emergencyWithdraw(address(token), unreserved);
        assertEq(token.balanceOf(owner) - ownerBefore, unreserved);
        assertEq(token.balanceOf(address(treasury)), ALLOC);
    }

    function test_ReleaseFreesReserve() public {
        vm.prank(owner);
        treasury.allocateFundsWithVesting("ops", user1, ALLOC, 30 days);
        assertEq(treasury.reservedByToken(address(token)), ALLOC);

        vm.warp(block.timestamp + 31 days);
        vm.prank(user1);
        treasury.releaseVestedFunds(1);

        assertEq(token.balanceOf(user1), ALLOC);
        assertEq(treasury.reservedByToken(address(token)), 0);

        // With the reserve freed the owner can withdraw everything left in
        // the treasury (the released 60k already went to the recipient).
        uint256 remaining = BALANCE - ALLOC;
        uint256 ownerBefore = token.balanceOf(owner);
        vm.prank(owner);
        treasury.emergencyWithdraw(address(token), remaining);
        assertEq(token.balanceOf(owner) - ownerBefore, remaining);
        assertEq(token.balanceOf(address(treasury)), 0);
    }

    function test_GovernanceWithdrawSweepsReservedOnlyForDao() public {
        vm.prank(owner);
        treasury.allocateFunds("ops", user1, ALLOC);

        // Non-DAO callers cannot use the escape path.
        vm.prank(owner);
        vm.expectRevert(TreasuryManager.NotAuthorized.selector);
        treasury.governanceWithdraw(address(token), 1);

        // DAO sweeps part of the FREE balance (40k unreserved, 20k swept);
        // the reserve is untouched — only the excess-over-free part of a
        // sweep may consume it (#3594).
        vm.prank(dao);
        treasury.governanceWithdraw(address(token), 20_000 * 10**18);
        assertEq(treasury.reservedByToken(address(token)), ALLOC);

        // Owner emergencyWithdraw is still capped at balance - reserved.
        vm.prank(owner);
        vm.expectPartialRevert(TreasuryManager.InsufficientBalance.selector);
        treasury.emergencyWithdraw(address(token), 50_000 * 10**18);
    }

    /// @dev #3594: a sweep larger than the free balance consumes the reserve
    /// only by the excess, keeping reserved <= balance and allocations
    /// releasable.
    function test_GovernanceWithdrawDebitsReserveOnlyByExcess() public {
        vm.prank(owner);
        treasury.allocateFunds("ops", user1, ALLOC);

        // balance 100k, reserved 60k, free 40k. Sweep 50k: 40k free + 10k reserve.
        vm.prank(dao);
        treasury.governanceWithdraw(address(token), 50_000 * 10**18);
        assertEq(treasury.reservedByToken(address(token)), 50_000 * 10**18);
        assertEq(token.balanceOf(address(treasury)), 50_000 * 10**18);

        // Sweep the remaining 50k: all of it is reserved now.
        vm.prank(dao);
        treasury.governanceWithdraw(address(token), 50_000 * 10**18);
        assertEq(treasury.reservedByToken(address(token)), 0);
        assertEq(token.balanceOf(address(treasury)), 0);
    }

    /// @dev #3594 end-to-end: sweeping within the free balance must not
    /// strand a vested allocation — the release still pays out.
    function test_SweepWithinFreeBalanceKeepsAllocationReleasable() public {
        vm.prank(owner);
        treasury.allocateFundsWithVesting("ops", user1, ALLOC, 30 days);

        // 40k free; sweep 30k of it. Reserve must stay at 60k.
        vm.prank(dao);
        treasury.governanceWithdraw(address(token), 30_000 * 10**18);
        assertEq(treasury.reservedByToken(address(token)), ALLOC);

        vm.warp(block.timestamp + 31 days);
        vm.prank(user1);
        treasury.releaseVestedFunds(1);
        assertEq(token.balanceOf(user1), ALLOC);
    }
}
