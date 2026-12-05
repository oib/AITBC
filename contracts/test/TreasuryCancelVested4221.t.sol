// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/TreasuryManager.sol";
import "../contracts/ContractRegistry.sol";
import "@openzeppelin/contracts/token/ERC20/ERC20.sol";

contract CancelVestedMockToken is ERC20 {
    constructor() ERC20("Mock Token", "MTK") {
        _mint(msg.sender, 1_000_000 * 10**18);
    }
}

/**
 * Pins issue #4221: cancelAllocation was documented as releasing the
 * "unvested remainder" but freed totalAmount - releasedAmount — the
 * vested-but-unreleased part was forfeited to the owner (54,000 of a
 * 60,000 allocation cancelled at day 27 of 30). Cancel now pays the
 * vested-unreleased part to the recipient and returns only the unvested
 * remainder to the category's available budget.
 */
contract TreasuryCancelVested4221Test is Test {
    TreasuryManager public treasury;
    ContractRegistry public registry;
    CancelVestedMockToken public token;
    address public owner;
    address public user1 = address(0x1);

    uint256 internal constant BALANCE = 100_000 * 10**18;
    uint256 internal constant ALLOC = 60_000 * 10**18;

    function setUp() public {
        owner = address(this);

        token = new CancelVestedMockToken();
        registry = new ContractRegistry();

        treasury = new TreasuryManager(address(token));
        registry.registerContract(keccak256(abi.encodePacked("TreasuryManager")), address(treasury));
        treasury.initialize(address(registry));

        token.transfer(address(treasury), BALANCE);
        vm.prank(owner);
        treasury.createBudgetCategory("ops", 1_000_000 * 10**18);
    }

    /// The audit's numbers: 60,000 allocated with 30-day vesting, cancelled
    /// at day 27 — 54,000 is already vested and must reach the recipient,
    /// only the 6,000 unvested remainder returns to the treasury.
    function test_CancelPaysVestedUnreleasedToRecipient() public {
        vm.prank(owner);
        treasury.allocateFundsWithVesting("ops", user1, ALLOC, 30 days);

        vm.warp(block.timestamp + 27 days);
        vm.prank(owner);
        treasury.cancelAllocation(1);

        uint256 vested = (ALLOC * 27 days) / 30 days; // 54,000; unvested = ALLOC - vested = 6,000

        // Recipient got exactly the vested-but-unreleased part.
        assertEq(token.balanceOf(user1), vested);

        // Reserve fully released; only the unvested part returned to the
        // category's available budget (allocated keeps the spent 54k).
        assertEq(treasury.reservedByToken(address(token)), 0);
        assertEq(treasury.getBudgetBalance("ops"), 1_000_000 * 10**18 - vested);

        // Treasury kept BALANCE - vested; the owner can withdraw exactly
        // that — the forfeiture hole is closed.
        uint256 ownerBefore = token.balanceOf(owner);
        vm.prank(owner);
        treasury.emergencyWithdraw(address(token), BALANCE - vested);
        assertEq(token.balanceOf(owner) - ownerBefore, BALANCE - vested);
    }

    /// A fully-vested allocation cancelled late pays out the whole
    /// unreleased remainder — unvested is zero, nothing returns to budget.
    function test_CancelAfterFullVestingPaysEverything() public {
        vm.prank(owner);
        treasury.allocateFundsWithVesting("ops", user1, ALLOC, 30 days);

        vm.warp(block.timestamp + 31 days);
        vm.prank(owner);
        treasury.cancelAllocation(1);

        assertEq(token.balanceOf(user1), ALLOC);
        assertEq(treasury.reservedByToken(address(token)), 0);
        assertEq(treasury.getBudgetBalance("ops"), 1_000_000 * 10**18 - ALLOC);
    }

    /// A cancel before any vesting is unchanged: nothing is paid, the
    /// whole amount returns to the available budget.
    function test_CancelBeforeVestingUnchanged() public {
        vm.prank(owner);
        treasury.allocateFundsWithVesting("ops", user1, ALLOC, 30 days);

        vm.prank(owner);
        treasury.cancelAllocation(1);

        assertEq(token.balanceOf(user1), 0);
        assertEq(treasury.reservedByToken(address(token)), 0);
        assertEq(treasury.getBudgetBalance("ops"), 1_000_000 * 10**18);
    }
}
