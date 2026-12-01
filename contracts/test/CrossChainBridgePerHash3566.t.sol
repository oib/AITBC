// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/CrossChainBridge.sol";
import "@openzeppelin/contracts/token/ERC20/ERC20.sol";

contract PerHashMockToken is ERC20 {
    constructor() ERC20("Per-Hash Token", "PHT") {
        _mint(msg.sender, 10_000_000 * 10**18);
    }
}

/**
 * @dev Pins for #3566 (AUDIT-CT-BRIDGE-FIRST-CONFIRMER-PINS-LOCK-HASH-1):
 * confirmBridge no longer requires every confirmer to sign the same
 * lockTxHash, and quorum is tallied PER hash across the live validator
 * set. The pre-fix contract let the first confirmer pin request.lockTxHash
 * — one fast validator signing a junk hash forced honest validators to
 * attest the junk hash or stall the request forever (fee lost on expiry),
 * and removing the racer did not unpin because lockTxHash + the
 * confirmations counter persisted.
 *
 * Fixture mirrors CrossChainBridgeQuorum795.t.sol: 5 validator keys,
 * quorumFor(5) = 4, so a single junk vote can never reach quorum and four
 * honest votes always can.
 */
contract CrossChainBridgePerHash3566Test is Test {
    // Mirror declaration so expectEmit can match the bridge's
    // BridgeFinalized topic/data — the event now carries the winning
    // lockTxHash (#3566).
    event BridgeFinalized(uint256 indexed requestId, bytes32 lockTxHash);

    uint256 internal constant V1_PK = 0x3001;
    uint256 internal constant V2_PK = 0x3002;
    uint256 internal constant V3_PK = 0x3003;
    uint256 internal constant V4_PK = 0x3004;
    uint256 internal constant V5_PK = 0x3005;
    uint256 internal constant TARGET_CHAIN = 1;

    CrossChainBridge public bridge;
    PerHashMockToken public token;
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
        token = new PerHashMockToken();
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
    /// Quorum795 helper — these run inside vm.prank argument lists).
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

    // ---------- 1. the racer cannot veto ----------

    /// @dev First confirmer signs a junk hash; the other four sign the real
    /// hash. realHash reaches quorum 4 and wins — BridgeFinalized publishes
    /// realHash, never the junk hash. Pre-#3566 the second distinct hash
    /// reverted ("Confirmations must agree on lock tx hash"), so this pin
    /// fails on the old contract.
    function test_FirstConfirmerJunkHash_CannotVeto() public {
        _addValidators(5); // quorum 4
        uint256 requestId = _initiate();
        bytes32 junkHash = keccak256("junk-lock-tx");
        bytes32 realHash = keccak256("real-lock-tx");

        _confirm(0, requestId, junkHash); // racer first — one junk vote
        _confirm(1, requestId, realHash);
        _confirm(2, requestId, realHash);
        _confirm(3, requestId, realHash);
        assertEq(uint256(_status(requestId)), uint256(CrossChainBridge.BridgeStatus.PENDING)); // 3 < 4

        vm.expectEmit(true, false, false, true, address(bridge));
        emit BridgeFinalized(requestId, realHash);
        _confirm(4, requestId, realHash); // 4th real vote -> quorum, realHash wins

        assertEq(uint256(_status(requestId)), uint256(CrossChainBridge.BridgeStatus.CONFIRMED));
    }

    // ---------- 2. a junk hash alone never confirms ----------

    /// @dev Only the junk vote exists -> finalizeConfirmed must refuse.
    /// A second distinct hash is then accepted and tallied separately, but
    /// the 1-1 split still reaches no quorum — neither hash can confirm.
    function test_JunkHashAlone_NeverConfirms() public {
        _addValidators(5);
        uint256 requestId = _initiate();
        bytes32 junkHash = keccak256("junk-lock-tx");
        bytes32 realHash = keccak256("real-lock-tx");

        _confirm(0, requestId, junkHash);
        vm.expectRevert("Quorum not met");
        bridge.finalizeConfirmed(requestId); // junk alone: 1 < 4

        _confirm(1, requestId, realHash); // second distinct hash — tallied, not merged
        vm.expectRevert("Quorum not met");
        bridge.finalizeConfirmed(requestId); // split 1-1: neither reaches 4

        assertEq(uint256(_status(requestId)), uint256(CrossChainBridge.BridgeStatus.PENDING));
    }

    // ---------- 3. removing the racer unpins ----------

    /// @dev The junk voter is removed after voting: their vote stops
    /// counting on EVERY hash (per-hash tally scans activeValidators
    /// only), and the honest hash still reaches quorum via the
    /// permissionless finalize path — BridgeFinalized carries realHash.
    function test_RemovedJunkVoter_VotesStopCounting_HonestHashWins() public {
        _addValidators(5); // quorum 4
        uint256 requestId = _initiate();
        bytes32 junkHash = keccak256("junk-lock-tx");
        bytes32 realHash = keccak256("real-lock-tx");

        _confirm(0, requestId, junkHash);
        _confirm(1, requestId, realHash);
        _confirm(2, requestId, realHash);
        _confirm(3, requestId, realHash); // realHash 3 < 4 -> PENDING
        assertEq(uint256(_status(requestId)), uint256(CrossChainBridge.BridgeStatus.PENDING));

        // Remove the junk voter AND a silent validator: live 5 -> 3,
        // threshold min(4, 3) = 3, realHash active votes = 3 -> quorum met.
        // The removed junk vote counts on no hash now.
        bridge.removeValidator(validators[0]);
        bridge.removeValidator(validators[4]);

        vm.expectEmit(true, false, false, true, address(bridge));
        emit BridgeFinalized(requestId, realHash);
        vm.prank(outsider); // permissionless — not a validator, not the owner
        bridge.finalizeConfirmed(requestId);

        assertEq(uint256(_status(requestId)), uint256(CrossChainBridge.BridgeStatus.CONFIRMED));
    }

    // ---------- 4. a split vote with no quorum stays pending ----------

    /// @dev 2 votes per hash, one abstention: the best tally is 2 < quorum
    /// 4, so the request can never confirm — it expires to cancelBridge
    /// rather than attesting a plurality hash.
    function test_SplitVote_NoHashReachesQuorum_StaysPending() public {
        _addValidators(5);
        uint256 requestId = _initiate();
        bytes32 hashA = keccak256("lock-tx-A");
        bytes32 hashB = keccak256("lock-tx-B");

        _confirm(0, requestId, hashA);
        _confirm(1, requestId, hashA);
        _confirm(2, requestId, hashB);
        _confirm(3, requestId, hashB); // hashA 2, hashB 2 — no winner at 4
        assertEq(uint256(_status(requestId)), uint256(CrossChainBridge.BridgeStatus.PENDING));

        vm.expectRevert("Quorum not met");
        bridge.finalizeConfirmed(requestId);

        // The locked deposit is still recoverable by the sender after the
        // initiation timeout — a split vote costs the fee, not the principal.
        vm.warp(block.timestamp + 24 hours + 1);
        uint256 before = token.balanceOf(user);
        vm.prank(user);
        bridge.cancelBridge(requestId, "validators split");
        assertEq(token.balanceOf(user), before + 100 * 10**18);
    }
}
