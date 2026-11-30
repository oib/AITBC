// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/DAOGovernance.sol";
import "@openzeppelin/contracts/token/ERC20/ERC20.sol";

contract T3615bToken is ERC20 {
    constructor() ERC20("T", "T") { _mint(msg.sender, 1_000_000e18); }
}

/// #3615 pin: the constructor accepted _minStakeAmount = 0, letting an
/// unstaked address propose while totalStaked == 0 (quorum 0). This file
/// uses only pre-existing surface so it dies *behaviorally* unfixed —
/// the deployment succeeds and expectRevert fails.
contract DAOGovernanceMinStake3615Test is Test {
    function test_ZeroMinStakeDeploymentReverts() public {
        T3615bToken token = new T3615bToken();
        vm.expectRevert("Min stake must be > 0");
        new DAOGovernance(address(token), 0);
    }
}
