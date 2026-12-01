// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/TreasuryManager.sol";
import "../contracts/ContractRegistry.sol";
import "@openzeppelin/contracts/token/ERC20/ERC20.sol";

contract CancelMockToken is ERC20 {
    constructor() ERC20("Mock Token", "MTK") {
        _mint(msg.sender, 1_000_000 * 10**18);
    }
}

/**
 * Pins issue #3607: TreasuryManager.allocateFunds accepted recipient
 * address(0) — releaseVestedFunds safeTransfers to the recipient and OZ
 * reverts on to == 0, so the amount stayed reserved forever with no cancel
 * path (emergencyWithdraw is capped at the unreserved balance). The fix
 * rejects zero recipients at allocation and adds cancelAllocation, which
 * returns the unvested remainder to the reserve-free balance and the
 * category's available budget.
 *
 * cancelAllocation is invoked through a low-level call so this file still
 * compiles against the pre-fix contract (where the function does not
 * exist) and the pins die on assertions instead of failing to compile.
 */
contract TreasuryCancel3607Test is Test {
    TreasuryManager public treasury;
    ContractRegistry public registry;
    CancelMockToken public token;
    address public owner;
    address public user1;
    address public stranger = address(0x5E7715);

    uint256 internal constant BALANCE = 100_000 * 10**18;
    uint256 internal constant ALLOC = 60_000 * 10**18;

    function setUp() public {
        owner = address(this);
        user1 = address(0x1);

        token = new CancelMockToken();
        registry = new ContractRegistry();

        treasury = new TreasuryManager(address(token));
        registry.registerContract(keccak256(abi.encodePacked("TreasuryManager")), address(treasury));
        treasury.initialize(address(registry));

        token.transfer(address(treasury), BALANCE);
        vm.prank(owner);
        treasury.createBudgetCategory("ops", 1_000_000 * 10**18);
    }

    function _cancel(uint256 id) internal returns (bool ok, bytes memory rd) {
        (ok, rd) = address(treasury).call(
            abi.encodeWithSignature("cancelAllocation(uint256)", id)
        );
    }

    function _selector(bytes memory rd) internal pure returns (bytes4 s) {
        assembly {
            s := mload(add(rd, 32))
        }
    }

    /// Both allocation entry points must reject a zero recipient —
    /// pre-fix the allocation was created and could never be released.
    function test_ZeroRecipientRejected() public {
        vm.prank(owner);
        vm.expectPartialRevert(bytes4(keccak256("InvalidRecipient(address)")));
        treasury.allocateFunds("ops", address(0), ALLOC);

        vm.prank(owner);
        vm.expectPartialRevert(bytes4(keccak256("InvalidRecipient(address)")));
        treasury.allocateFundsWithVesting("ops", address(0), ALLOC, 30 days);

        assertEq(treasury.reservedByToken(address(token)), 0);
        assertEq(treasury.allocationCounter(), 0);
    }

    /// Cancelling frees the whole remainder: reserve drops, the category's
    /// available budget is restored, emergencyWithdraw reaches the full
    /// balance, and the allocation is terminal.
    function test_CancelReleasesReserveAndBudget() public {
        vm.prank(owner);
        treasury.allocateFunds("ops", user1, ALLOC);
        assertEq(treasury.reservedByToken(address(token)), ALLOC);
        assertEq(treasury.getBudgetBalance("ops"), 940_000 * 10**18);

        (bool ok,) = _cancel(1);
        assertTrue(ok);

        assertEq(treasury.reservedByToken(address(token)), 0);
        assertEq(treasury.getBudgetBalance("ops"), 1_000_000 * 10**18);

        // The owner can now withdraw the entire treasury balance.
        uint256 ownerBefore = token.balanceOf(owner);
        vm.prank(owner);
        treasury.emergencyWithdraw(address(token), BALANCE);
        assertEq(token.balanceOf(owner) - ownerBefore, BALANCE);

        // Terminal: no second cancel, no release. The completed-allocation
        // error is AllocationCompletedError(uint256).
        bytes memory rd;
        (ok, rd) = _cancel(1);
        assertFalse(ok);
        assertEq(_selector(rd), bytes4(keccak256("AllocationCompletedError(uint256)")));
        vm.prank(user1);
        vm.expectPartialRevert(bytes4(keccak256("AllocationCompletedError(uint256)")));
        treasury.releaseVestedFunds(1);
        assertEq(token.balanceOf(user1), 0);
    }

    /// A partially-vested allocation cancels only its remainder: the
    /// released part stays with the recipient, the reserve and budget
    /// accounting move by totalAmount - releasedAmount only.
    function test_CancelPartiallyReleasedAllocation() public {
        vm.prank(owner);
        treasury.allocateFundsWithVesting("ops", user1, ALLOC, 30 days);

        // Half the vesting period elapsed -> half vested.
        vm.warp(block.timestamp + 15 days);
        vm.prank(user1);
        treasury.releaseVestedFunds(1);
        uint256 released = ALLOC / 2;
        assertEq(token.balanceOf(user1), released);
        assertEq(treasury.reservedByToken(address(token)), ALLOC - released);

        (bool ok,) = _cancel(1);
        assertTrue(ok);

        assertEq(treasury.reservedByToken(address(token)), 0);
        // allocatedAmount keeps the released part, drops the remainder.
        assertEq(treasury.getBudgetBalance("ops"), 1_000_000 * 10**18 - released);
        assertEq(token.balanceOf(user1), released);
    }

    /// cancelAllocation is owner/authorized only, and unknown ids revert
    /// AllocationNotFound — the revert data distinguishes the real guards
    /// from a missing function (empty returndata pre-fix).
    function test_CancelRequiresAuthorization() public {
        vm.prank(owner);
        treasury.allocateFunds("ops", user1, ALLOC);

        // A stranger cannot cancel — reverts NotAuthorized().
        vm.prank(stranger);
        (bool ok, bytes memory rd) = _cancel(1);
        assertFalse(ok);
        assertEq(_selector(rd), bytes4(keccak256("NotAuthorized()")));

        // Unknown id reverts AllocationNotFound(uint256).
        (ok, rd) = _cancel(999);
        assertFalse(ok);
        assertEq(_selector(rd), bytes4(keccak256("AllocationNotFound(uint256)")));

        // The allocation is untouched and the owner can still cancel it.
        assertEq(treasury.reservedByToken(address(token)), ALLOC);
        (ok,) = _cancel(1);
        assertTrue(ok);
    }
}
