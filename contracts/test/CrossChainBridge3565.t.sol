// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/CrossChainBridge.sol";
import "@openzeppelin/contracts/token/ERC20/ERC20.sol";

contract Pin3565MockToken is ERC20 {
    constructor() ERC20("Pin 3565 Token", "P35") {
        _mint(msg.sender, 10_000_000 * 10**18);
    }
}

/**
 * @dev Pins for #3565 (AUDIT-CT-BRIDGE-COMPLETE-UNREACHABLE-CONFIRMED-REFUND-DOUBLE-SPEND-1).
 *
 * The bug: completeBridge required block.chainid == request.targetChainId on
 * the same storage where initiateBridge requires targetChainId !=
 * block.chainid — unreachable on EVERY deployment, so COMPLETED never
 * happened. Meanwhile cancelBridge refunded CONFIRMED requests after
 * confirmedAt + COMPLETION_TIMEOUT on time alone — and CONFIRMED is the
 * only "validators attested the lock" signal a target-side releaser keys
 * on. Any release + this refund = double-spend.
 *
 * The fix: the unreachable target-side completeBridge is replaced by
 * source-side quorum-attested markReleased (per-releaseTxHash tally,
 * mirroring #3566), a quorum-signed attestNotReleased gates the
 * CONFIRMED-expiry refund, and the two attestation quorums are mutually
 * exclusive — first quorum to land decides the request's fate.
 *
 * Fixture mirrors CrossChainBridgePerHash3566.t.sol: 5 validator keys,
 * quorumFor(5) = 4. The token carries a 1% fee so the refund pins can
 * assert principal-only semantics.
 */
contract CrossChainBridge3565Test is Test {
    // Mirror declarations so expectEmit can match the bridge's events.
    event BridgeCompleted(uint256 indexed requestId, bytes32 releaseTxHash);
    event BridgeFinalized(uint256 indexed requestId, bytes32 lockTxHash);
    event BridgeReleaseAttested(uint256 indexed requestId, address indexed validator, bytes32 releaseTxHash);
    event BridgeNotReleasedAttested(uint256 indexed requestId, address indexed validator);
    event BridgeNotReleasedQuorum(uint256 indexed requestId);
    event BridgeCancelled(uint256 indexed requestId);
    event BridgeConfirmed(uint256 indexed requestId, address indexed validator, bytes32 lockTxHash);

    uint256 internal constant V1_PK = 0x4001;
    uint256 internal constant V2_PK = 0x4002;
    uint256 internal constant V3_PK = 0x4003;
    uint256 internal constant V4_PK = 0x4004;
    uint256 internal constant V5_PK = 0x4005;
    uint256 internal constant TARGET_CHAIN = 1;
    uint256 internal constant FEE_BPS = 100; // 1%

    CrossChainBridge public bridge;
    Pin3565MockToken public token;
    address public user = address(0x20);
    address public recipient = address(0x30);
    address public outsider = address(0x40);
    address public feeRecipient = address(0x10);

    address[5] public validators;
    uint256[5] public validatorPks;

    function setUp() public {
        validatorPks = [V1_PK, V2_PK, V3_PK, V4_PK, V5_PK];
        for (uint256 i = 0; i < 5; i++) {
            validators[i] = vm.addr(validatorPks[i]);
        }
        token = new Pin3565MockToken();
        bridge = new CrossChainBridge(feeRecipient);
        bridge.addSupportedToken(address(token), 5_000_000 * 10**18, FEE_BPS, false);
        token.transfer(user, 1_000_000 * 10**18);
    }

    function _addValidators(uint256 n) internal {
        for (uint256 i = 0; i < n; i++) {
            bridge.addValidator(validators[i], 1);
        }
    }

    // ---------- EIP-712 digest helpers (local copies; helpers run inside
    // ---------- vm.prank argument lists where external calls are unsafe) ----------

    function _domainSeparator() internal view returns (bytes32) {
        bytes32 domainTypehash = keccak256(
            "EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)"
        );
        return keccak256(
            abi.encode(
                domainTypehash,
                keccak256("CrossChainBridge"),
                keccak256("1"),
                block.chainid,
                address(bridge)
            )
        );
    }

    function _digestForStruct(bytes32 structHash) internal view returns (bytes32) {
        return keccak256(abi.encodePacked("\x19\x01", _domainSeparator(), structHash));
    }

    function _confirmDigest(uint256 requestId, bytes32 lockTxHash) internal view returns (bytes32) {
        return _digestForStruct(
            keccak256(
                abi.encode(
                    keccak256("BridgeConfirmation(uint256 requestId,bytes32 lockTxHash)"),
                    requestId,
                    lockTxHash
                )
            )
        );
    }

    function _releaseDigest(uint256 requestId, bytes32 releaseTxHash) internal view returns (bytes32) {
        return _digestForStruct(
            keccak256(
                abi.encode(
                    keccak256("BridgeRelease(uint256 requestId,bytes32 releaseTxHash)"),
                    requestId,
                    releaseTxHash
                )
            )
        );
    }

    function _notReleasedDigestLocal(uint256 requestId) internal view returns (bytes32) {
        return _digestForStruct(
            keccak256(
                abi.encode(
                    keccak256("BridgeNotReleased(uint256 requestId)"),
                    requestId
                )
            )
        );
    }

    function _sig(uint256 pk, bytes32 digest) internal pure returns (bytes memory) {
        (uint8 v, bytes32 r, bytes32 s) = vm.sign(pk, digest);
        return abi.encodePacked(r, s, v);
    }

    // ---------- flow helpers ----------

    function _initiate() internal returns (uint256 requestId) {
        vm.startPrank(user);
        token.approve(address(bridge), 2000 * 10**18);
        requestId = bridge.initiateBridge(address(token), address(token), 100 * 10**18, TARGET_CHAIN, recipient);
        vm.stopPrank();
    }

    function _confirm(uint256 idx, uint256 requestId, bytes32 lockTxHash) internal {
        vm.prank(validators[idx]);
        bridge.confirmBridge(requestId, lockTxHash, _sig(validatorPks[idx], _confirmDigest(requestId, lockTxHash)));
    }

    /// Drive a fresh request to CONFIRMED: quorumFor(5) = 4 confirmations.
    function _confirmedRequest() internal returns (uint256 requestId) {
        requestId = _initiate();
        bytes32 lockTxHash = keccak256("lock-tx");
        for (uint256 i = 0; i < 4; i++) {
            _confirm(i, requestId, lockTxHash);
        }
    }

    function _markReleased(uint256 idx, uint256 requestId, bytes32 releaseTxHash) internal {
        vm.prank(validators[idx]);
        bridge.markReleased(requestId, releaseTxHash, _sig(validatorPks[idx], _releaseDigest(requestId, releaseTxHash)));
    }

    function _attestNotReleased(uint256 idx, uint256 requestId) internal {
        vm.prank(validators[idx]);
        bridge.attestNotReleased(requestId, _sig(validatorPks[idx], _notReleasedDigestLocal(requestId)));
    }

    function _status(uint256 requestId) internal view returns (CrossChainBridge.BridgeStatus) {
        (, , , , , CrossChainBridge.BridgeStatus st, , , , , , , , , , ) = bridge.getBridgeRequest(requestId);
        return st;
    }

    function _releaseHash(uint256 requestId) internal view returns (bytes32) {
        (, , , , , , , , , , , , bytes32 h, , , ) = bridge.getBridgeRequest(requestId);
        return h;
    }

    // ---------- 1. THE decisive pin: time alone never refunds ----------

    /// @dev CONFIRMED + COMPLETION_TIMEOUT elapsed + ZERO attestations ->
    /// cancelBridge must revert. Pre-fix this refunded the principal: the
    /// double-spend (any target-side release + this refund = free money).
    function test_ConfirmedExpiredNoAttestation_CancelReverts() public {
        _addValidators(5);
        uint256 requestId = _confirmedRequest();
        assertEq(uint256(_status(requestId)), uint256(CrossChainBridge.BridgeStatus.CONFIRMED));

        // Well past confirmedAt + COMPLETION_TIMEOUT (24h).
        vm.warp(block.timestamp + 25 hours);

        uint256 balBefore = token.balanceOf(user);
        vm.prank(user);
        vm.expectRevert("Not-released quorum required");
        bridge.cancelBridge(requestId, "expired");
        assertEq(token.balanceOf(user), balBefore, "refund must not happen without not-released quorum");
        assertEq(uint256(_status(requestId)), uint256(CrossChainBridge.BridgeStatus.CONFIRMED));
    }

    /// Even the owner cannot cancel on time alone — the gate is consensus,
    /// not caller identity.
    function test_ConfirmedExpiredNoAttestation_OwnerCannotCancelEither() public {
        _addValidators(5);
        uint256 requestId = _confirmedRequest();
        vm.warp(block.timestamp + 25 hours);

        vm.prank(address(bridge.owner()));
        vm.expectRevert("Not-released quorum required");
        bridge.cancelBridge(requestId, "owner attempt");
    }

    // ---------- 2. not-released quorum -> refund, principal only ----------

    function test_NotReleasedQuorum_RefundsPrincipalOnly() public {
        _addValidators(5);
        uint256 requestId = _confirmedRequest();
        uint256 amount = 100 * 10**18;
        uint256 fee = (amount * FEE_BPS) / 10_000;

        uint256 feeBefore = token.balanceOf(feeRecipient);
        uint256 bridgeBefore = token.balanceOf(address(bridge));
        assertEq(bridgeBefore, amount, "contract holds principal only (fee already forwarded)");

        // 4 not-released attestations = quorumFor(5) = 4.
        for (uint256 i = 0; i < 3; i++) _attestNotReleased(i, requestId);
        vm.expectEmit(true, false, false, true, address(bridge));
        emit BridgeNotReleasedQuorum(requestId);
        _attestNotReleased(3, requestId); // 4th vote flips the flag

        assertEq(uint256(_status(requestId)), uint256(CrossChainBridge.BridgeStatus.CONFIRMED), "flag set but still CONFIRMED until cancel");

        // Now the refund path opens — but only after the completion timeout.
        vm.warp(block.timestamp + 25 hours);
        uint256 userBefore = token.balanceOf(user);
        vm.expectEmit(true, false, false, true, address(bridge));
        emit BridgeCancelled(requestId);
        vm.prank(user);
        bridge.cancelBridge(requestId, "never released");

        assertEq(token.balanceOf(user), userBefore + amount, "principal refunded");
        assertEq(token.balanceOf(feeRecipient), feeBefore, "cancel does not move the already-collected fee");
        assertEq(token.balanceOf(address(bridge)), 0, "bridge drained by refund");
        assertEq(uint256(_status(requestId)), uint256(CrossChainBridge.BridgeStatus.CANCELLED));
        assertEq(bridge.totalBridgedAmount(), 0, "cancelled volume rolled back");
        assertEq(bridge.totalFeesCollected(), fee, "collected fee kept");
    }

    /// The flag alone is not enough — the completion timeout still applies.
    function test_NotReleasedQuorum_StillNeedsCompletionTimeout() public {
        _addValidators(5);
        uint256 requestId = _confirmedRequest();
        for (uint256 i = 0; i < 4; i++) _attestNotReleased(i, requestId);

        // Inside the window: even with the quorum flag set, no refund yet.
        vm.prank(user);
        vm.expectRevert("Confirmed request not expired");
        bridge.cancelBridge(requestId, "too early");
    }

    // ---------- 3. release quorum -> COMPLETED, principal stays locked ----------

    function test_ReleasedQuorum_Completes_PrincipalStaysLocked() public {
        _addValidators(5);
        uint256 requestId = _confirmedRequest();
        uint256 amount = 100 * 10**18;
        bytes32 releaseTxHash = keccak256("release-tx-hash");

        _markReleased(0, requestId, releaseTxHash);
        _markReleased(1, requestId, releaseTxHash);
        _markReleased(2, requestId, releaseTxHash);
        assertEq(uint256(_status(requestId)), uint256(CrossChainBridge.BridgeStatus.CONFIRMED), "3 < quorum 4");

        vm.expectEmit(true, false, false, true, address(bridge));
        emit BridgeCompleted(requestId, releaseTxHash);
        _markReleased(3, requestId, releaseTxHash); // 4th vote -> COMPLETED

        assertEq(uint256(_status(requestId)), uint256(CrossChainBridge.BridgeStatus.COMPLETED));
        assertEq(_releaseHash(requestId), releaseTxHash, "winning release hash recorded");
        // Principal stays LOCKED — it backs the minted supply on the target
        // chain; nothing is forwarded or refunded.
        assertEq(token.balanceOf(address(bridge)), amount, "principal must stay locked");
        assertEq(bridge.totalBridgedAmount(), amount, "completed volume stays counted");
        assertEq(token.balanceOf(recipient), 0, "no target-side transfer happens here");

        // Terminal: no cancel, no further attestations of either kind.
        vm.prank(user);
        vm.expectRevert("Request not pending or confirmed");
        bridge.cancelBridge(requestId, "too late");
        vm.prank(validators[4]);
        vm.expectRevert("Request not confirmed");
        bridge.attestNotReleased(requestId, _sig(V5_PK, _notReleasedDigestLocal(requestId)));
    }

    /// Per-vote events fire for every attestation; the quorum event fires
    /// exactly once when the threshold is crossed.
    function test_ReleaseAttestationEvents() public {
        _addValidators(5);
        uint256 requestId = _confirmedRequest();
        bytes32 releaseTxHash = keccak256("release-tx");

        for (uint256 i = 0; i < 3; i++) {
            vm.expectEmit(true, true, false, true, address(bridge));
            emit BridgeReleaseAttested(requestId, validators[i], releaseTxHash);
            _markReleased(i, requestId, releaseTxHash);
        }
        vm.expectEmit(true, false, false, true, address(bridge));
        emit BridgeCompleted(requestId, releaseTxHash);
        vm.expectEmit(true, true, false, true, address(bridge));
        emit BridgeReleaseAttested(requestId, validators[3], releaseTxHash);
        _markReleased(3, requestId, releaseTxHash);
    }

    // ---------- 4. mutual exclusion ----------

    /// Once the not-released quorum lands, release can NEVER complete the
    /// request — not via markReleased, not via finalizeReleased.
    function test_MutualExclusion_NotReleasedQuorumBlocksRelease() public {
        _addValidators(5);
        uint256 requestId = _confirmedRequest();
        bytes32 releaseTxHash = keccak256("release-tx");

        for (uint256 i = 0; i < 4; i++) _attestNotReleased(i, requestId);

        vm.prank(validators[4]);
        vm.expectRevert("Not-released quorum attested");
        bridge.markReleased(requestId, releaseTxHash, _sig(V5_PK, _releaseDigest(requestId, releaseTxHash)));
        vm.expectRevert("Not-released quorum attested");
        bridge.finalizeReleased(requestId);
        assertEq(uint256(_status(requestId)), uint256(CrossChainBridge.BridgeStatus.CONFIRMED));
    }

    /// Once the release quorum lands (COMPLETED), not-released attestations
    /// can never set the refund flag.
    function test_MutualExclusion_ReleaseQuorumBlocksNotReleased() public {
        _addValidators(5);
        uint256 requestId = _confirmedRequest();
        bytes32 releaseTxHash = keccak256("release-tx");

        for (uint256 i = 0; i < 4; i++) _markReleased(i, requestId, releaseTxHash);
        assertEq(uint256(_status(requestId)), uint256(CrossChainBridge.BridgeStatus.COMPLETED));

        vm.prank(validators[4]);
        vm.expectRevert("Request not confirmed");
        bridge.attestNotReleased(requestId, _sig(V5_PK, _notReleasedDigestLocal(requestId)));
        vm.expectRevert("Request not confirmed");
        bridge.finalizeNotReleased(requestId);
    }

    /// A validator cannot attest BOTH sides of the same request — one
    /// attestation per validator per request keeps the two tallies disjoint.
    function test_PerValidatorCannotVoteBothSides() public {
        _addValidators(5);
        uint256 requestId = _confirmedRequest();
        bytes32 releaseTxHash = keccak256("release-tx");

        _attestNotReleased(0, requestId);
        vm.prank(validators[0]);
        vm.expectRevert("Conflicting attestation");
        bridge.markReleased(requestId, releaseTxHash, _sig(V1_PK, _releaseDigest(requestId, releaseTxHash)));

        // ...and the mirror direction on a second request.
        uint256 requestId2 = _confirmedRequest();
        _markReleased(0, requestId2, releaseTxHash);
        vm.prank(validators[0]);
        vm.expectRevert("Conflicting attestation");
        bridge.attestNotReleased(requestId2, _sig(V1_PK, _notReleasedDigestLocal(requestId2)));
    }

    // ---------- 5. markReleased input validation ----------

    function test_MarkReleased_RequiresConfirmed() public {
        _addValidators(5);
        uint256 requestId = _initiate(); // PENDING
        bytes32 releaseTxHash = keccak256("release-tx");

        vm.prank(validators[0]);
        vm.expectRevert("Request not confirmed");
        bridge.markReleased(requestId, releaseTxHash, _sig(V1_PK, _releaseDigest(requestId, releaseTxHash)));
    }

    function test_MarkReleased_PerValidatorReplay() public {
        _addValidators(5);
        uint256 requestId = _confirmedRequest();
        bytes32 releaseTxHash = keccak256("release-tx");

        _markReleased(0, requestId, releaseTxHash);
        vm.prank(validators[0]);
        vm.expectRevert("Release already attested");
        bridge.markReleased(requestId, releaseTxHash, _sig(V1_PK, _releaseDigest(requestId, releaseTxHash)));
    }

    function test_MarkReleased_WrongSignature() public {
        _addValidators(5);
        uint256 requestId = _confirmedRequest();
        bytes32 releaseTxHash = keccak256("release-tx");

        // Signature by a non-validator key submitted by a validator.
        uint256 randoPk = 0xDEAD;
        vm.prank(validators[0]);
        vm.expectRevert("Invalid signature");
        bridge.markReleased(requestId, releaseTxHash, _sig(randoPk, _releaseDigest(requestId, releaseTxHash)));

        // Garbage signature.
        vm.prank(validators[0]);
        vm.expectRevert();
        bridge.markReleased(requestId, releaseTxHash, hex"deadbeef");
    }

    /// The release digest binds (requestId, releaseTxHash): a signature for
    /// one pair cannot attest another request or another release hash.
    function test_MarkReleased_SignatureBindsRequestAndHash() public {
        _addValidators(5);
        uint256 requestId = _confirmedRequest();
        uint256 requestId2 = _confirmedRequest();
        bytes32 releaseTxHash = keccak256("release-tx");

        bytes memory sig = _sig(V1_PK, _releaseDigest(requestId, releaseTxHash));

        // Replay requestId's signature against requestId2.
        vm.prank(validators[0]);
        vm.expectRevert("Invalid signature");
        bridge.markReleased(requestId2, releaseTxHash, sig);

        // Same request, different releaseTxHash.
        vm.prank(validators[0]);
        vm.expectRevert("Invalid signature");
        bridge.markReleased(requestId, keccak256("other-release"), sig);
    }

    /// attestNotReleased binds requestId only — same replay rules.
    function test_AttestNotReleased_SignatureBindsRequest() public {
        _addValidators(5);
        uint256 requestId = _confirmedRequest();
        uint256 requestId2 = _confirmedRequest();

        bytes memory sig = _sig(V1_PK, _notReleasedDigestLocal(requestId));
        vm.prank(validators[0]);
        vm.expectRevert("Invalid signature");
        bridge.attestNotReleased(requestId2, sig);
    }

    function test_AttestNotReleased_RequiresConfirmedAndNoReplay() public {
        _addValidators(5);
        uint256 pendingId = _initiate();
        vm.prank(validators[0]);
        vm.expectRevert("Request not confirmed");
        bridge.attestNotReleased(pendingId, _sig(V1_PK, _notReleasedDigestLocal(pendingId)));

        uint256 requestId = _confirmedRequest();
        _attestNotReleased(0, requestId);
        vm.prank(validators[0]);
        vm.expectRevert("Not-released already attested");
        bridge.attestNotReleased(requestId, _sig(V1_PK, _notReleasedDigestLocal(requestId)));
    }

    // ---------- 6. domain separation across attestation kinds ----------

    /// The three attestation kinds sign three DIFFERENT digests — a
    /// signature minted for one can never verify as another (#3565/#1463).
    function test_DigestDomainSeparation() public {
        _addValidators(5);
        uint256 requestId = _confirmedRequest();
        bytes32 h = keccak256("shared-field");

        bytes32 confirmDigest = bridge.confirmationDigest(requestId, h);
        bytes32 releaseDigestView = bridge.releaseDigest(requestId, h);
        bytes32 notReleasedDigestView = bridge.notReleasedDigest(requestId);

        assertTrue(confirmDigest != releaseDigestView, "confirm and release digests must differ");
        assertTrue(confirmDigest != notReleasedDigestView, "confirm and not-released digests must differ");
        assertTrue(releaseDigestView != notReleasedDigestView, "release and not-released digests must differ");

        // And the local constructions match the contract's own views.
        assertEq(_confirmDigest(requestId, h), confirmDigest);
        assertEq(_releaseDigest(requestId, h), releaseDigestView);
        assertEq(_notReleasedDigestLocal(requestId), notReleasedDigestView);
    }

    /// A not-released signature cannot be replayed as a release vote and
    /// vice versa — pinned end-to-end through the contract.
    function test_CrossKindSignatureReplayRejected() public {
        _addValidators(5);
        uint256 requestId = _confirmedRequest();
        bytes32 releaseTxHash = keccak256("release-tx");

        // not-released sig used as a release vote -> invalid
        bytes memory nrSig = _sig(V1_PK, _notReleasedDigestLocal(requestId));
        vm.prank(validators[0]);
        vm.expectRevert("Invalid signature");
        bridge.markReleased(requestId, releaseTxHash, nrSig);

        // release sig used as a not-released vote -> invalid
        bytes memory relSig = _sig(V1_PK, _releaseDigest(requestId, releaseTxHash));
        vm.prank(validators[0]);
        vm.expectRevert("Invalid signature");
        bridge.attestNotReleased(requestId, relSig);
    }

    // ---------- 7. permissionless finalizers ----------

    /// finalizeReleased: quorum reachable only after validator-set changes
    /// shrink the live set onto the recorded votes — no markReleased call
    /// is needed (or possible from the removed voter).
    function test_FinalizeReleased_WorksWhenQuorumReachable() public {
        _addValidators(5); // quorum 4
        uint256 requestId = _confirmedRequest();
        bytes32 releaseTxHash = keccak256("release-tx");

        _markReleased(0, requestId, releaseTxHash);
        _markReleased(1, requestId, releaseTxHash);
        _markReleased(2, requestId, releaseTxHash); // 3 < 4 -> still CONFIRMED

        // Remove the two non-voting validators: live 5 -> 3,
        // threshold min(4,3) = 3, and all 3 remaining active validators
        // voted -> quorum reachable with no further markReleased call.
        bridge.removeValidator(validators[3]);
        bridge.removeValidator(validators[4]);

        vm.prank(outsider); // permissionless — not a validator, not the owner
        bridge.finalizeReleased(requestId);

        assertEq(uint256(_status(requestId)), uint256(CrossChainBridge.BridgeStatus.COMPLETED));
        assertEq(_releaseHash(requestId), releaseTxHash);
    }

    /// finalizeNotReleased: same stuck case on the refund side.
    function test_FinalizeNotReleased_WorksWhenQuorumReachable() public {
        _addValidators(5);
        uint256 requestId = _confirmedRequest();

        _attestNotReleased(0, requestId);
        _attestNotReleased(1, requestId);
        _attestNotReleased(2, requestId); // 3 < 4

        bridge.removeValidator(validators[3]);
        bridge.removeValidator(validators[4]); // live 3, threshold 3 -> met

        vm.prank(outsider); // permissionless
        bridge.finalizeNotReleased(requestId);

        // Refund path now open after the completion timeout.
        vm.warp(block.timestamp + 25 hours);
        uint256 userBefore = token.balanceOf(user);
        vm.prank(user);
        bridge.cancelBridge(requestId, "never released");
        assertEq(token.balanceOf(user), userBefore + 100 * 10**18);
    }

    function test_FinalizeReleased_RevertsWhenQuorumNotMet() public {
        _addValidators(5);
        uint256 requestId = _confirmedRequest();
        bytes32 releaseTxHash = keccak256("release-tx");
        _markReleased(0, requestId, releaseTxHash); // 1 vote only

        vm.expectRevert("Release quorum not met");
        bridge.finalizeReleased(requestId);
        vm.expectRevert("Not-released quorum not met");
        bridge.finalizeNotReleased(requestId);
    }

    // ---------- 8. per-hash release tally (mirrors #3566) ----------

    /// Release votes are tallied PER releaseTxHash: a junk-hash racer adds
    /// one vote to a losing tally instead of pinning the request — the hash
    /// with the most active-validator votes wins and is recorded.
    function test_ReleasePerHashTally_JunkVoteCannotPin() public {
        _addValidators(5); // quorum 4
        uint256 requestId = _confirmedRequest();
        bytes32 junkHash = keccak256("junk-release-tx");
        bytes32 realHash = keccak256("real-release-tx");

        _markReleased(0, requestId, junkHash); // racer first — one junk vote
        _markReleased(1, requestId, realHash);
        _markReleased(2, requestId, realHash);
        _markReleased(3, requestId, realHash); // realHash 3 < 4 -> CONFIRMED
        assertEq(uint256(_status(requestId)), uint256(CrossChainBridge.BridgeStatus.CONFIRMED));

        vm.expectEmit(true, false, false, true, address(bridge));
        emit BridgeCompleted(requestId, realHash);
        _markReleased(4, requestId, realHash); // 4th real vote -> quorum, realHash wins

        assertEq(uint256(_status(requestId)), uint256(CrossChainBridge.BridgeStatus.COMPLETED));
        assertEq(_releaseHash(requestId), realHash, "winning tally hash recorded, not the junk vote");
    }

    /// A split release vote with no quorum stays CONFIRMED — and the refund
    /// still needs the not-released quorum on top of the timeout.
    function test_ReleaseSplitVote_NoQuorum_StaysConfirmed() public {
        _addValidators(5);
        uint256 requestId = _confirmedRequest();
        bytes32 hashA = keccak256("release-A");
        bytes32 hashB = keccak256("release-B");

        _markReleased(0, requestId, hashA);
        _markReleased(1, requestId, hashA);
        _markReleased(2, requestId, hashB);
        _markReleased(3, requestId, hashB); // 2-2 split, threshold 4
        assertEq(uint256(_status(requestId)), uint256(CrossChainBridge.BridgeStatus.CONFIRMED));

        vm.expectRevert("Release quorum not met");
        bridge.finalizeReleased(requestId);

        // Even past the timeout, no refund without not-released quorum.
        vm.warp(block.timestamp + 25 hours);
        vm.prank(user);
        vm.expectRevert("Not-released quorum required");
        bridge.cancelBridge(requestId, "split vote");
    }

    /// A validator removed AFTER release-voting stops counting — their vote
    /// is dropped from every tally, so the request can fall back below
    /// quorum and finalizeReleased must refuse.
    function test_RemovedReleaseVoter_VoteStopsCounting() public {
        _addValidators(5);
        uint256 requestId = _confirmedRequest();
        bytes32 releaseTxHash = keccak256("release-tx");

        _markReleased(0, requestId, releaseTxHash);
        _markReleased(1, requestId, releaseTxHash);
        _markReleased(2, requestId, releaseTxHash); // 3 < 4

        // Remove a release voter: live 5 -> 4, threshold min(4,4)=4,
        // active release votes drop to 2 -> quorum unreachable.
        bridge.removeValidator(validators[0]);
        vm.expectRevert("Release quorum not met");
        bridge.finalizeReleased(requestId);
    }

    /// Same live-set rule on the not-released side: a removed attester's
    /// vote stops counting toward the refund gate.
    function test_RemovedNotReleasedVoter_VoteStopsCounting() public {
        _addValidators(5);
        uint256 requestId = _confirmedRequest();

        _attestNotReleased(0, requestId);
        _attestNotReleased(1, requestId);
        _attestNotReleased(2, requestId); // 3 < 4

        bridge.removeValidator(validators[0]); // active not-released votes -> 2
        vm.warp(block.timestamp + 25 hours);
        vm.prank(user);
        vm.expectRevert("Not-released quorum required");
        bridge.cancelBridge(requestId, "removed voter");
    }

    // ---------- 9. untouched paths ----------

    /// PENDING-expiry cancel still needs NO attestation — nothing was ever
    /// confirmed, so there is nothing a releaser could key on.
    function test_PendingExpiryCancel_NeedsNoAttestation() public {
        _addValidators(5);
        uint256 requestId = _initiate(); // stays PENDING

        vm.warp(block.timestamp + bridge.BRIDGE_TIMEOUT() + 1);
        uint256 userBefore = token.balanceOf(user);
        vm.prank(user);
        bridge.cancelBridge(requestId, "never confirmed");
        assertEq(token.balanceOf(user), userBefore + 100 * 10**18);
        assertEq(uint256(_status(requestId)), uint256(CrossChainBridge.BridgeStatus.CANCELLED));
    }

    /// getAttestationState exposes the tally/flag state for monitors.
    function test_GetAttestationState() public {
        _addValidators(5);
        uint256 requestId = _confirmedRequest();
        bytes32 releaseTxHash = keccak256("release-tx");

        _markReleased(0, requestId, releaseTxHash);
        _markReleased(1, requestId, releaseTxHash);
        _attestNotReleased(2, requestId);

        (bytes32 winHash, uint256 relVotes, uint256 nrVotes, bool nrQuorum, bool relMet) =
            bridge.getAttestationState(requestId);
        assertEq(winHash, releaseTxHash);
        assertEq(relVotes, 2);
        assertEq(nrVotes, 1);
        assertFalse(nrQuorum);
        assertFalse(relMet); // 2 < 4

        _markReleased(3, requestId, releaseTxHash);
        _markReleased(4, requestId, releaseTxHash); // votes 0,1,3,4 -> 4 = quorum

        (bytes32 winHash2, uint256 relVotes2, uint256 nrVotes2, bool nrQuorum2, bool relMet2) =
            bridge.getAttestationState(requestId);
        assertEq(uint256(_status(requestId)), uint256(CrossChainBridge.BridgeStatus.COMPLETED));
        assertEq(relVotes2, 4);
        assertEq(nrVotes2, 1);
        assertTrue(relMet2, "tally still reports quorum met post-completion");
        assertFalse(nrQuorum2);
        assertEq(winHash2, releaseTxHash);
    }

    // ---------- #3792: pause gates the attestation finalizers ----------

    /// @dev The four #3565 attestation paths mutate CONFIRMED-request state
    /// with no whenNotPaused — a paused bridge could still be driven to
    /// release-completion or not-released-quorum. Same rule #3578 applied
    /// to confirmBridge/finalizeConfirmed: every state transition gates,
    /// cancelBridge stays open as the user exit.

    function test_PauseBlocksMarkReleased() public {
        _addValidators(5);
        uint256 requestId = _confirmedRequest();
        bytes32 releaseTxHash = keccak256("release-tx");

        bridge.pause();
        vm.expectRevert("Pausable: paused");
        _markReleased(0, requestId, releaseTxHash);

        bridge.unpause();
        _markReleased(0, requestId, releaseTxHash);
        (, uint256 relVotes,,,) = bridge.getAttestationState(requestId);
        assertEq(relVotes, 1);
    }

    function test_PauseBlocksAttestNotReleased() public {
        _addValidators(5);
        uint256 requestId = _confirmedRequest();

        bridge.pause();
        vm.expectRevert("Pausable: paused");
        _attestNotReleased(0, requestId);

        bridge.unpause();
        _attestNotReleased(0, requestId);
        (,, uint256 nrVotes,,) = bridge.getAttestationState(requestId);
        assertEq(nrVotes, 1);
    }

    function test_PauseBlocksFinalizeReleased() public {
        _addValidators(5);
        uint256 requestId = _confirmedRequest();

        bridge.pause();
        vm.expectRevert("Pausable: paused");
        bridge.finalizeReleased(requestId);

        bridge.unpause();
        // Still reverts on quorum — the pause gate let it through.
        vm.expectRevert("Release quorum not met");
        bridge.finalizeReleased(requestId);
    }

    function test_PauseBlocksFinalizeNotReleased() public {
        _addValidators(5);
        uint256 requestId = _confirmedRequest();

        bridge.pause();
        vm.expectRevert("Pausable: paused");
        bridge.finalizeNotReleased(requestId);

        bridge.unpause();
        vm.expectRevert("Not-released quorum not met");
        bridge.finalizeNotReleased(requestId);
    }

    /// @dev cancelBridge is deliberately ungated — the user exit must stay
    /// open during a pause (same ruling as #3533/#3578).
    function test_PauseKeepsCancelBridgeOpen() public {
        _addValidators(5);
        uint256 requestId = _initiate();
        vm.warp(block.timestamp + bridge.BRIDGE_TIMEOUT() + 1);

        bridge.pause();
        vm.prank(user);
        bridge.cancelBridge(requestId, "user exit during pause");
        assertEq(uint256(_status(requestId)), uint256(CrossChainBridge.BridgeStatus.CANCELLED));
    }
}
