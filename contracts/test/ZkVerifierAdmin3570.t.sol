// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/ZKReceiptVerifier.sol";

/// #3570 pins: ZKReceiptVerifier admin was a flat authorized-verifier set —
/// any member (including the disposable deployer key the deploy script
/// never removed) could de-authorize the Safe, repoint settlementContract
/// and manage the set with no events. Admin is now a single address (the
/// Safe after the deploy-script handoff) behind onlyAdmin, and every
/// management call emits an event.
contract ZkVerifierAdmin3570Test is Test {
    // Mirror declarations so expectEmit can declare expected logs.
    event AuthorizedVerifierAdded(address indexed verifier);
    event AuthorizedVerifierRemoved(address indexed verifier);
    event SettlementContractUpdated(
        address indexed previousContract,
        address indexed newContract
    );
    event AdminUpdated(address indexed previousAdmin, address indexed newAdmin);

    ZKReceiptVerifier zkv;

    address constant SAFE = address(0x5afe);
    address constant VERIFIER_EOA = address(0xBEEF);
    address constant SETTLEMENT = address(0x51E7);

    function setUp() public {
        zkv = new ZKReceiptVerifier(); // deployer (this) = admin + verifier
    }

    function test_InitialStateDeployerIsAdminAndVerifier() public view {
        assertEq(zkv.admin(), address(this));
        assertTrue(zkv.authorizedVerifiers(address(this)));
    }

    function test_NonAdminVerifierCannotManage() public {
        // An authorized verifier that is NOT admin must not manage anything.
        zkv.addAuthorizedVerifier(VERIFIER_EOA);
        vm.startPrank(VERIFIER_EOA);
        vm.expectRevert("ZKReceiptVerifier: Not admin");
        zkv.addAuthorizedVerifier(SAFE);
        vm.expectRevert("ZKReceiptVerifier: Not admin");
        zkv.removeAuthorizedVerifier(address(this));
        vm.expectRevert("ZKReceiptVerifier: Not admin");
        zkv.setSettlementContract(SETTLEMENT);
        vm.expectRevert("ZKReceiptVerifier: Not admin");
        zkv.setAdmin(SAFE);
        vm.stopPrank();
        // And the Safe was never added / settlement never repointed.
        assertFalse(zkv.authorizedVerifiers(SAFE));
        assertEq(zkv.settlementContract(), address(0));
        assertEq(zkv.admin(), address(this));
    }

    function test_AdminCallsEmitEvents() public {
        vm.expectEmit(true, true, true, true);
        emit AuthorizedVerifierAdded(VERIFIER_EOA);
        zkv.addAuthorizedVerifier(VERIFIER_EOA);

        vm.expectEmit(true, true, true, true);
        emit AuthorizedVerifierRemoved(VERIFIER_EOA);
        zkv.removeAuthorizedVerifier(VERIFIER_EOA);

        vm.expectEmit(true, true, true, true);
        emit SettlementContractUpdated(address(0), SETTLEMENT);
        zkv.setSettlementContract(SETTLEMENT);
        assertEq(zkv.settlementContract(), SETTLEMENT);

        vm.expectEmit(true, true, true, true);
        emit AdminUpdated(address(this), SAFE);
        zkv.setAdmin(SAFE);
        assertEq(zkv.admin(), SAFE);
    }

    function test_ZeroAdminRejected() public {
        vm.expectRevert("ZKReceiptVerifier: zero admin");
        zkv.setAdmin(address(0));
    }

    /// Mirrors the deploy script's postDeployCalls order for
    /// ZKReceiptVerifier: add Safe + admins, strip the deployer, setAdmin.
    function test_HandoffLeavesDeployerPowerless() public {
        zkv.addAuthorizedVerifier(SAFE);
        zkv.removeAuthorizedVerifier(address(this));
        zkv.setAdmin(SAFE);

        assertEq(zkv.admin(), SAFE);
        assertTrue(zkv.authorizedVerifiers(SAFE));
        assertFalse(zkv.authorizedVerifiers(address(this)));

        // The deployer can no longer manage anything.
        vm.startPrank(address(this));
        vm.expectRevert("ZKReceiptVerifier: Not admin");
        zkv.addAuthorizedVerifier(VERIFIER_EOA);
        vm.expectRevert("ZKReceiptVerifier: Not admin");
        zkv.setAdmin(address(this));
        vm.stopPrank();

        // The Safe can.
        vm.startPrank(SAFE);
        zkv.addAuthorizedVerifier(VERIFIER_EOA);
        zkv.setSettlementContract(SETTLEMENT);
        vm.stopPrank();
        assertTrue(zkv.authorizedVerifiers(VERIFIER_EOA));
        assertEq(zkv.settlementContract(), SETTLEMENT);
    }
}
