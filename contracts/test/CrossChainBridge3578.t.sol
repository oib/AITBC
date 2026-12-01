// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/CrossChainBridge.sol";
import "@openzeppelin/contracts/token/ERC20/ERC20.sol";

contract PauseGateMockToken is ERC20 {
    constructor() ERC20("Pause Gate Token", "PGT") {
        _mint(msg.sender, 10_000_000 * 10**18);
    }
}

/**
 * @dev Pins for #3578 (AUDIT-CT-BRIDGE-PAUSE-DOES-NOT-STOP-CONFIRM-1):
 * confirmBridge and finalizeConfirmed inherited Pausable but lacked
 * whenNotPaused, so an emergency pause did not stop a leaked validator key
 * (plus a colluder, or anyone via the permissionless finalize path) from
 * moving PENDING requests to CONFIRMED. cancelBridge deliberately stays
 * ungated — it is the user exit during a pause.
 *
 * Fixture mirrors CrossChainBridgeQuorum795.t.sol / PerHash3566.t.sol:
 * 5 validator keys, EIP-712 confirmation signatures (#1463), quorumFor(5)
 * = 4 so three votes leave a request PENDING until two non-confirmer
 * validators are removed (live 3 -> threshold min(4,3) = 3).
 */
contract CrossChainBridge3578Test is Test {
    uint256 internal constant V1_PK = 0x4001;
    uint256 internal constant V2_PK = 0x4002;
    uint256 internal constant V3_PK = 0x4003;
    uint256 internal constant V4_PK = 0x4004;
    uint256 internal constant V5_PK = 0x4005;
    uint256 internal constant TARGET_CHAIN = 1;

    CrossChainBridge public bridge;
    PauseGateMockToken public token;
    address public user = address(0x20);
    address public recipient = address(0x30);
    address public outsider = address(0x40);

    address[5] public validators;
    uint256[5] public validatorPks;

    function setUp() public {
        validatorPks = [V1_PK, V2_PK, V3_PK, V4_PK, V5_PK];
        for (uint256 i = 0; i < 5; i++) {
            validators[i] = vm.addr(validatorPks[i]);
        }
        token = new PauseGateMockToken();
        bridge = new CrossChainBridge(address(0x10));
        bridge.addSupportedToken(address(token), 5_000_000 * 10**18, 0, false);
        token.transfer(user, 1_000_000 * 10**18);
    }

    function _addValidators(uint256 n) internal {
        for (uint256 i = 0; i < n; i++) {
            bridge.addValidator(validators[i], 1);
        }
    }

    /// #1463 EIP-712 digest, computed locally (same construction as the
    /// Quorum795/PerHash3566 helpers).
    function _sign(uint256 pk, uint256 requestId, bytes32 lockTxHash) internal view returns (bytes memory) {
        bytes32 domainTypehash = keccak256(
            "EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)"
        );
        bytes32 domainSeparator = keccak256(
            abi.encode(
                domainTypehash,
                keccak256("CrossChainBridge"),
                keccak256("1"),
                block.chainid,
                address(bridge)
            )
        );
        bytes32 structHash = keccak256(
            abi.encode(
                keccak256("BridgeConfirmation(uint256 requestId,bytes32 lockTxHash)"),
                requestId,
                lockTxHash
            )
        );
        bytes32 digest = keccak256(abi.encodePacked("\x19\x01", domainSeparator, structHash));
        (uint8 v, bytes32 r, bytes32 s) = vm.sign(pk, digest);
        return abi.encodePacked(r, s, v);
    }

    function _initiate() internal returns (uint256 requestId) {
        vm.startPrank(user);
        token.approve(address(bridge), 1000 * 10**18);
        requestId = bridge.initiateBridge(address(token), address(token), 100 * 10**18, TARGET_CHAIN, recipient);
        vm.stopPrank();
    }

    function _confirm(uint256 idx, uint256 requestId, bytes32 lockTxHash) internal {
        vm.prank(validators[idx]);
        bridge.confirmBridge(requestId, lockTxHash, _sign(validatorPks[idx], requestId, lockTxHash));
    }

    function _status(uint256 requestId) internal view returns (CrossChainBridge.BridgeStatus) {
        (, , , , , CrossChainBridge.BridgeStatus st, , , , , , , , , , ) = bridge.getBridgeRequest(requestId);
        return st;
    }

    function _confirmations(uint256 requestId) internal view returns (uint256) {
        (, , , , , , , , , , , , , , , uint256 confs) = bridge.getBridgeRequest(requestId);
        return confs;
    }

    // ---------- 1. pause blocks confirmBridge ----------

    /// @dev The headline defect: a leaked validator key must not confirm
    /// while the bridge is paused. Pre-fix this call succeeded and could
    /// flip the request to CONFIRMED.
    function test_Pause_BlocksConfirmBridge() public {
        _addValidators(2); // quorumFor(2) = 2
        uint256 requestId = _initiate();
        bytes32 lockTxHash = keccak256("lock");

        bridge.pause();
        assertTrue(bridge.paused());

        vm.prank(validators[0]);
        vm.expectRevert("Pausable: paused");
        bridge.confirmBridge(requestId, lockTxHash, _sign(V1_PK, requestId, lockTxHash));

        // No vote was recorded and the request is still PENDING.
        assertEq(uint256(_status(requestId)), uint256(CrossChainBridge.BridgeStatus.PENDING));
        assertEq(_confirmations(requestId), 0);
    }

    // ---------- 2. pause blocks permissionless finalizeConfirmed ----------

    /// @dev finalizeConfirmed is callable by anyone; without the gate a
    /// colluder could flip a quorum-met PENDING request during the pause.
    /// The setup leaves the request PENDING with quorum met (3 active
    /// votes >= threshold 3 after the live set shrinks 5 -> 3), so the
    /// post-unpause finalize below proves the gate — not missing quorum —
    /// was what stopped it.
    function test_Pause_BlocksFinalizeConfirmed_UnpauseRestores() public {
        _addValidators(5); // quorumFor(5) = 4
        uint256 requestId = _initiate();
        bytes32 lockTxHash = keccak256("lock");

        _confirm(0, requestId, lockTxHash);
        _confirm(1, requestId, lockTxHash);
        _confirm(2, requestId, lockTxHash); // 3 < 4 -> still PENDING
        assertEq(uint256(_status(requestId)), uint256(CrossChainBridge.BridgeStatus.PENDING));

        // Shrink live 5 -> 3 via non-confirmer removals: threshold
        // min(4, 3) = 3, effective votes 3 -> quorum met, still PENDING.
        bridge.removeValidator(validators[3]);
        bridge.removeValidator(validators[4]);

        bridge.pause();
        vm.prank(outsider); // permissionless caller — the colluder path
        vm.expectRevert("Pausable: paused");
        bridge.finalizeConfirmed(requestId);
        assertEq(uint256(_status(requestId)), uint256(CrossChainBridge.BridgeStatus.PENDING));

        // After unpause the same permissionless call flips the request.
        bridge.unpause();
        vm.prank(outsider);
        bridge.finalizeConfirmed(requestId);
        assertEq(uint256(_status(requestId)), uint256(CrossChainBridge.BridgeStatus.CONFIRMED));
    }

    // ---------- 3. cancelBridge stays open during pause (user exit) ----------

    /// @dev The deliberate exception: an expired PENDING request must stay
    /// cancellable while paused, or users' locked principal would be stuck
    /// for the whole pause. Only the principal is refunded (fee = 0 here).
    function test_Pause_KeepsCancelBridgeOpen() public {
        _addValidators(2);
        uint256 requestId = _initiate();

        bridge.pause();
        vm.warp(block.timestamp + 24 hours + 1); // past BRIDGE_TIMEOUT

        uint256 before = token.balanceOf(user);
        vm.prank(user);
        bridge.cancelBridge(requestId, "user exit during pause");

        assertEq(uint256(_status(requestId)), uint256(CrossChainBridge.BridgeStatus.CANCELLED));
        assertEq(token.balanceOf(user), before + 100 * 10**18);
        assertEq(bridge.totalBridgedAmount(), 0);
    }

    // ---------- 4. unpause restores confirmBridge ----------

    /// @dev Pause -> revert -> unpause -> the same validator confirms and
    /// the request reaches CONFIRMED: the gate is a pause, not a removal.
    function test_Unpause_RestoresConfirmBridge() public {
        _addValidators(2); // quorum 2
        uint256 requestId = _initiate();
        bytes32 lockTxHash = keccak256("lock");

        bridge.pause();
        vm.prank(validators[0]);
        vm.expectRevert("Pausable: paused");
        bridge.confirmBridge(requestId, lockTxHash, _sign(V1_PK, requestId, lockTxHash));

        bridge.unpause();
        _confirm(0, requestId, lockTxHash);
        _confirm(1, requestId, lockTxHash);
        assertEq(uint256(_status(requestId)), uint256(CrossChainBridge.BridgeStatus.CONFIRMED));
    }

    // ---------- 5. regression guards: existing gates still hold ----------

    /// @dev initiateBridge already carried whenNotPaused (#795-era) — pin
    /// it so a future refactor cannot silently drop the deposit gate.
    function test_Pause_BlocksInitiateBridge() public {
        _addValidators(2);
        bridge.pause();

        vm.startPrank(user);
        token.approve(address(bridge), 100 * 10**18);
        vm.expectRevert("Pausable: paused");
        bridge.initiateBridge(address(token), address(token), 100 * 10**18, TARGET_CHAIN, recipient);
        vm.stopPrank();
    }

    /// @dev completeBridge already carried whenNotPaused — pin it too.
    /// Fixture: CONFIRMED request + owner-published merkle leaf, then the
    /// chain switches to the target chain where completion would run.
    function test_Pause_BlocksCompleteBridge() public {
        _addValidators(2); // quorum 2
        uint256 requestId = _initiate(); // targetChainId = TARGET_CHAIN
        bytes32 lockTxHash = keccak256("lock");

        _confirm(0, requestId, lockTxHash);
        _confirm(1, requestId, lockTxHash);
        assertEq(uint256(_status(requestId)), uint256(CrossChainBridge.BridgeStatus.CONFIRMED));

        // Single-leaf merkle root: empty proof verifies against it. The
        // leaf packs request.amount as uint256 — same types the bridge uses.
        uint256 amount = 100 * 10**18;
        bytes32 leaf = keccak256(abi.encodePacked(requestId, recipient, amount));
        bridge.updateMerkleRoot(leaf);

        vm.chainId(TARGET_CHAIN); // now on the destination chain
        bridge.pause();
        bytes32[] memory proof = new bytes32[](0);
        vm.expectRevert("Pausable: paused");
        bridge.completeBridge(requestId, keccak256("unlock-tx"), proof);
    }
}
