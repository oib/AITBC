// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/TreasuryManager.sol";
import "../contracts/ContractRegistry.sol";
import "@openzeppelin/contracts/token/ERC20/ERC20.sol";

contract MockToken3600 is ERC20 {
    constructor() ERC20("Mock Token", "MTK") {
        _mint(msg.sender, 1_000_000 * 10**18);
    }
}

/// #3600 pins: initialize resolved daoGovernance once from the
/// 'DAOGovernance' registry id with no repair path, while the live DAO
/// (DAOGovernanceEnhanced) registers under its own id — Enhanced
/// governanceWithdraw calls reverted NotAuthorized forever.
contract TreasuryDaoLink3600Test is Test {
    // Same signature as TreasuryManager.DaoGovernanceUpdated so
    // expectEmit's topic0 matches (solc won't resolve the contract-scoped
    // event from the test).
    event DaoGovernanceUpdated(address indexed previous, address indexed current);

    TreasuryManager public treasury;
    ContractRegistry public registry;
    MockToken3600 public token;
    address public owner;
    address public dao;

    function setUp() public {
        owner = address(this);
        token = new MockToken3600();
        registry = new ContractRegistry();
        treasury = new TreasuryManager(address(token));
        registry.registerContract(keccak256(abi.encodePacked("TreasuryManager")), address(treasury));
        dao = address(new ContractRegistry()); // stand-in DAO contract
        token.transfer(address(treasury), 100_000 * 10**18);
        vm.prank(owner);
        treasury.createBudgetCategory("ops", 1_000_000 * 10**18);
    }

    /// The audit repro: DAO registered ONLY under 'DAOGovernanceEnhanced'.
    function test_InitializeResolvesEnhancedId() public {
        registry.registerContract(keccak256(abi.encodePacked("DAOGovernanceEnhanced")), dao);
        vm.prank(owner);
        treasury.initialize(address(registry));
        assertEq(treasury.daoGovernance(), dao);

        // governanceWithdraw now has a caller.
        vm.prank(dao);
        treasury.governanceWithdraw(address(token), 1_000 * 10**18);
        assertEq(token.balanceOf(dao), 1_000 * 10**18);
    }

    /// Legacy id still wins when both are registered.
    function test_LegacyIdPreferred() public {
        address legacy = address(new ContractRegistry());
        registry.registerContract(keccak256(abi.encodePacked("DAOGovernance")), legacy);
        registry.registerContract(keccak256(abi.encodePacked("DAOGovernanceEnhanced")), dao);
        vm.prank(owner);
        treasury.initialize(address(registry));
        assertEq(treasury.daoGovernance(), legacy);
    }

    /// The repair path: owner can repoint the link after initialize —
    /// covers a DAO redeployed under a new address.
    function test_SetDaoGovernanceRepairsLink() public {
        vm.prank(owner);
        treasury.initialize(address(registry)); // nothing registered -> 0
        assertEq(treasury.daoGovernance(), address(0));

        vm.prank(address(0xBEEF));
        vm.expectRevert();
        treasury.setDaoGovernance(dao);

        vm.expectEmit(true, true, false, true);
        emit DaoGovernanceUpdated(address(0), dao);
        vm.prank(owner);
        treasury.setDaoGovernance(dao);
        assertEq(treasury.daoGovernance(), dao);

        vm.prank(dao);
        treasury.governanceWithdraw(address(token), 500 * 10**18);
        assertEq(token.balanceOf(dao), 500 * 10**18);
    }
}
