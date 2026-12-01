// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/TreasuryManager.sol";
import "../contracts/ContractRegistry.sol";
import "@openzeppelin/contracts/token/ERC20/ERC20.sol";

contract MockToken3614Api is ERC20 {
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
///  - a vested release is not blocked by pause — superseded by #3797
///    (pause now gates the release; see TreasuryManager3614Behavior)
contract TreasuryManager3614ApiTest is Test {
    // Mirror declaration so expectEmit can encode the expected topics.
    event TreasuryWithdrawn(address indexed token, address indexed recipient, uint256 amount);

    TreasuryManager public treasury;
    ContractRegistry public registry;
    MockToken3614Api public token;
    address public owner;
    address public user1;
    address public dao;

    uint256 internal constant BALANCE = 100_000 * 10**18;
    uint256 internal constant ALLOC = 60_000 * 10**18;

    function setUp() public {
        owner = address(this);
        user1 = address(0x1);

        token = new MockToken3614Api();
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

    /// A deactivated category can be reactivated and allocated to again.
    function test_ReactivateCategoryRestoresAllocation() public {
        vm.prank(owner);
        treasury.deactivateCategory("ops");

        vm.prank(owner);
        vm.expectPartialRevert(TreasuryManager.InvalidCategory.selector);
        treasury.allocateFunds("ops", user1, ALLOC);

        vm.prank(owner);
        treasury.reactivateCategory("ops");

        vm.prank(owner);
        treasury.allocateFunds("ops", user1, ALLOC);
        assertEq(treasury.reservedByToken(address(token)), ALLOC);
    }

    /// Reactivating a category that never existed is refused.
    function test_ReactivateUnknownCategoryReverts() public {
        vm.prank(owner);
        vm.expectPartialRevert(TreasuryManager.InvalidCategory.selector);
        treasury.reactivateCategory("never-existed");
    }

    /// TreasuryWithdrawn names the token moved.
    function test_TreasuryWithdrawnIncludesToken() public {
        vm.expectEmit(true, true, true, true);
        emit TreasuryWithdrawn(address(token), owner, 1_000 * 10**18);

        vm.prank(owner);
        treasury.emergencyWithdraw(address(token), 1_000 * 10**18);
    }
}
