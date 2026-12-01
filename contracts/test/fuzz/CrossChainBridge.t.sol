// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../../contracts/CrossChainBridge.sol";
import "@openzeppelin/contracts/token/ERC20/ERC20.sol";

contract MockToken is ERC20 {
    constructor() ERC20("Mock Token", "MTK") {
        _mint(msg.sender, 1_000_000 * 10**18);
    }
}

contract CrossChainBridgeFuzzTest is Test {
    uint256 internal constant V1_PK = 0x1001;
    uint256 internal constant V2_PK = 0x1002;
    uint256 internal constant V3_PK = 0x1003;
    uint256 internal constant TARGET_CHAIN = 1; // added by constructor as Ethereum

    CrossChainBridge public bridge;
    MockToken public sourceToken;
    MockToken public targetToken;
    address public owner;
    address public feeRecipient;
    address public user;
    address public recipient;
    address public validator1;
    address public validator2;
    address public validator3;

    function setUp() public {
        owner = address(this);
        feeRecipient = address(0x10);
        user = address(0x20);
        recipient = address(0x30);
        validator1 = vm.addr(V1_PK);
        validator2 = vm.addr(V2_PK);
        validator3 = vm.addr(V3_PK);

        sourceToken = new MockToken();
        targetToken = new MockToken();
        bridge = new CrossChainBridge(feeRecipient);

        bridge.addSupportedToken(address(sourceToken), 500_000 * 10**18, 0, false);
        bridge.addValidator(validator1, 1);
        bridge.addValidator(validator2, 1);
        bridge.addValidator(validator3, 1);

        sourceToken.transfer(user, 400_000 * 10**18);
        targetToken.transfer(address(bridge), 400_000 * 10**18);
    }

    /// #1463: validators sign the EIP-712 digest -- domain separator binds
    /// chainid + address(this). Computed locally (not via
    /// bridge.confirmationDigest) because these helpers run inside
    /// vm.prank(...) argument lists, where an external call would consume
    /// the prank. The pre-#1463 personal-sign format is pinned as rejected
    /// in CrossChainBridgeOwnerSafe.t.sol.
    function _sign(uint256 pk, uint256 requestId, bytes32 lockTxHash) internal view returns (bytes memory) {
        bytes32 digest = _eip712Digest(requestId, lockTxHash);
        (uint8 v, bytes32 r, bytes32 s) = vm.sign(pk, digest);
        return abi.encodePacked(r, s, v);
    }

    /// Local copy of the contract's EIP-712 digest: OZ EIP712("CrossChainBridge","1")
    /// domain + BridgeConfirmation(uint256 requestId,bytes32 lockTxHash).
    function _eip712Digest(uint256 requestId, bytes32 lockTxHash) internal view returns (bytes32) {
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

    /// #3565: release attestation digest — same domain, distinct
    /// BridgeRelease struct type (a confirm signature cannot replay here).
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

    /// #3565: not-released attestation digest — binds requestId only.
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

    function _digestForStruct(bytes32 structHash) internal view returns (bytes32) {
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
        return keccak256(abi.encodePacked("\x19\x01", domainSeparator, structHash));
    }

    function _signRelease(uint256 pk, uint256 requestId, bytes32 releaseTxHash) internal view returns (bytes memory) {
        (uint8 v, bytes32 r, bytes32 s) = vm.sign(pk, _releaseDigest(requestId, releaseTxHash));
        return abi.encodePacked(r, s, v);
    }

    function _signNotReleased(uint256 pk, uint256 requestId) internal view returns (bytes memory) {
        (uint8 v, bytes32 r, bytes32 s) = vm.sign(pk, _notReleasedDigestLocal(requestId));
        return abi.encodePacked(r, s, v);
    }

    function _validatorAt(uint256 idx) internal view returns (address, uint256) {
        if (idx == 0) return (validator1, V1_PK);
        if (idx == 1) return (validator2, V2_PK);
        return (validator3, V3_PK);
    }

    function _markReleased(uint256 idx, uint256 requestId, bytes32 releaseTxHash) internal {
        (address v, uint256 pk) = _validatorAt(idx);
        vm.prank(v);
        bridge.markReleased(requestId, releaseTxHash, _signRelease(pk, requestId, releaseTxHash));
    }

    function _attestNotReleased(uint256 idx, uint256 requestId) internal {
        (address v, uint256 pk) = _validatorAt(idx);
        vm.prank(v);
        bridge.attestNotReleased(requestId, _signNotReleased(pk, requestId));
    }

    function _initiate(uint256 amount) internal returns (uint256 requestId) {
        vm.startPrank(user);
        sourceToken.approve(address(bridge), amount);
        requestId = bridge.initiateBridge(address(sourceToken), address(targetToken), amount, TARGET_CHAIN, recipient);
        vm.stopPrank();
    }

    function _initiateAndConfirm(uint256 amount) internal returns (uint256 requestId) {
        requestId = _initiate(amount);
        bytes32 lockTxHash = keccak256("lock-tx");
        vm.prank(validator1);
        bridge.confirmBridge(requestId, lockTxHash, _sign(V1_PK, requestId, lockTxHash));
        vm.prank(validator2);
        bridge.confirmBridge(requestId, lockTxHash, _sign(V2_PK, requestId, lockTxHash));
        vm.prank(validator3);
        bridge.confirmBridge(requestId, lockTxHash, _sign(V3_PK, requestId, lockTxHash));
    }

    // ---------- admin ----------

    function testFuzz_AddSupportedToken(address token, uint256 limit, uint256 fee) public {
        vm.assume(token != address(0));
        fee = bound(fee, 0, 500);

        bridge.addSupportedToken(token, limit, fee, false);
        (address tokenAddress, bool isActive, uint256 bridgeLimit, uint256 feePercentage, ) =
            bridge.supportedTokens(token);
        assertEq(tokenAddress, token);
        assertTrue(isActive);
        assertEq(bridgeLimit, limit);
        assertEq(feePercentage, fee);
    }

    function testFuzz_AddSupportedTokenRejectsHighFee(uint256 fee) public {
        vm.assume(fee > 500 && fee <= type(uint64).max);

        vm.expectRevert("Fee too high");
        bridge.addSupportedToken(address(0x99), 1000, fee, false);
    }

    function testFuzz_AddSupportedTokenRejectsZero() public {
        vm.expectRevert("Invalid token address");
        bridge.addSupportedToken(address(0), 1000, 0, false);
    }

    function testFuzz_AddSupportedTokenOnlyOwner(address caller) public {
        vm.assume(caller != owner);

        vm.prank(caller);
        vm.expectRevert("Ownable: caller is not the owner");
        bridge.addSupportedToken(address(0x99), 1000, 0, false);
    }

    function testFuzz_AddSupportedChain(uint256 chainId, string calldata name) public {
        vm.assume(chainId > 0);
        vm.assume(chainId != block.chainid);
        vm.assume(bytes(name).length <= 64);

        bridge.addSupportedChain(chainId, CrossChainBridge.ChainType.POLYGON, name, address(0), 12);
        (, , , bool isActive, , ) = bridge.supportedChains(chainId);
        assertTrue(isActive);
    }

    function testFuzz_AddSupportedChainRejectsCurrent() public {
        vm.expectRevert("Cannot add current chain");
        bridge.addSupportedChain(block.chainid, CrossChainBridge.ChainType.ETHEREUM, "self", address(0), 12);
    }

    function testFuzz_AddValidatorOnlyOwner(address caller, address newValidator) public {
        vm.assume(caller != owner);
        vm.assume(newValidator != address(0));

        vm.prank(caller);
        vm.expectRevert("Ownable: caller is not the owner");
        bridge.addValidator(newValidator, 1);
    }

    function testFuzz_AddValidatorRejectsDuplicate() public {
        vm.expectRevert("Validator already exists");
        bridge.addValidator(validator1, 1);
    }

    function testFuzz_RemoveValidator(address newValidator) public {
        vm.assume(newValidator != address(0));
        vm.assume(newValidator != validator1 && newValidator != validator2 && newValidator != validator3);

        bridge.addValidator(newValidator, 1);
        bridge.removeValidator(newValidator);

        (, bool isActive, , , ) = bridge.validators(newValidator);
        assertFalse(isActive);
    }

    function testFuzz_RemoveValidatorRejectsInactive(address notValidator) public {
        vm.assume(notValidator != validator1 && notValidator != validator2 && notValidator != validator3);

        vm.expectRevert("Validator not active");
        bridge.removeValidator(notValidator);
    }

    function testFuzz_SetFeeRecipient(address newRecipient) public {
        vm.assume(newRecipient != address(0));

        bridge.setFeeRecipient(newRecipient);
        assertEq(bridge.feeRecipient(), newRecipient);
    }

    function testFuzz_SetFeeRecipientRejectsZero() public {
        vm.expectRevert("Invalid address");
        bridge.setFeeRecipient(address(0));
    }

    // ---------- initiate ----------

    function testFuzz_InitiateBridge(uint256 amount) public {
        amount = bound(amount, 1, 400_000 * 10**18);

        uint256 requestId = _initiate(amount);

        assertEq(requestId, 1);
        (uint256 srcChain, uint256 tgtChain, address srcToken, uint256 amt, address rcp, CrossChainBridge.BridgeStatus st, , , , , , , , , , ) = bridge.getBridgeRequest(requestId);
        assertEq(srcChain, block.chainid);
        assertEq(tgtChain, TARGET_CHAIN);
        assertEq(srcToken, address(sourceToken));
        assertEq(amt, amount);
        assertEq(rcp, recipient);
        assertEq(uint256(st), uint256(CrossChainBridge.BridgeStatus.PENDING));
        assertEq(bridge.totalBridgedAmount(), amount);

        uint256[] memory history = bridge.getUserBridgeHistory(user);
        assertEq(history.length, 1);
        assertEq(history[0], requestId);
    }

    function testFuzz_InitiateBridgeCollectsFee(uint256 amount, uint256 feePct) public {
        amount = bound(amount, 1, 100_000 * 10**18);
        feePct = bound(feePct, 1, 500);
        uint256 fee = (amount * feePct) / 10000;
        vm.assume(fee > 0);

        bridge.addSupportedToken(address(sourceToken), 500_000 * 10**18, feePct, false);

        vm.startPrank(user);
        sourceToken.approve(address(bridge), amount + fee);
        bridge.initiateBridge(address(sourceToken), address(targetToken), amount, TARGET_CHAIN, recipient);
        vm.stopPrank();

        assertEq(sourceToken.balanceOf(feeRecipient), fee);
        assertEq(bridge.totalFeesCollected(), fee);
    }

    function testFuzz_InitiateRejectsUnsupportedToken(address token) public {
        vm.assume(token != address(sourceToken));

        vm.expectRevert("Token not supported");
        bridge.initiateBridge(token, address(targetToken), 1, TARGET_CHAIN, recipient);
    }

    function testFuzz_InitiateRejectsUnsupportedChain(uint256 chainId) public {
        vm.assume(chainId != TARGET_CHAIN);
        vm.assume(chainId != block.chainid);

        vm.expectRevert("Chain not supported");
        bridge.initiateBridge(address(sourceToken), address(targetToken), 1, chainId, recipient);
    }

    function testFuzz_InitiateRejectsOverLimit(uint256 amount) public {
        amount = bound(amount, 500_000 * 10**18 + 1, type(uint96).max);

        vm.expectRevert("Amount exceeds bridge limit");
        bridge.initiateBridge(address(sourceToken), address(targetToken), amount, TARGET_CHAIN, recipient);
    }

    function testFuzz_InitiateRejectsZeroRecipient(uint256 amount) public {
        amount = bound(amount, 1, 1000);

        vm.expectRevert("Invalid recipient");
        bridge.initiateBridge(address(sourceToken), address(targetToken), amount, TARGET_CHAIN, address(0));
    }

    function testFuzz_InitiateRejectsZeroAmount() public {
        vm.expectRevert("Amount must be greater than 0");
        bridge.initiateBridge(address(sourceToken), address(targetToken), 0, TARGET_CHAIN, recipient);
    }

    function testFuzz_InitiateRevertsWhenPaused(uint256 amount) public {
        amount = bound(amount, 1, 1000);

        bridge.pause();
        vm.expectRevert("Pausable: paused");
        bridge.initiateBridge(address(sourceToken), address(targetToken), amount, TARGET_CHAIN, recipient);
        bridge.unpause();
    }

    // ---------- confirm ----------

    function testFuzz_ConfirmBridgeThreeValidators(uint256 amount) public {
        amount = bound(amount, 1, 100_000 * 10**18);

        uint256 requestId = _initiateAndConfirm(amount);

        (, , , , , CrossChainBridge.BridgeStatus st, , , , , , , , , , ) = bridge.getBridgeRequest(requestId);
        assertEq(uint256(st), uint256(CrossChainBridge.BridgeStatus.CONFIRMED));
    }

    function testFuzz_ConfirmBridgePartialStaysPending(uint256 amount) public {
        amount = bound(amount, 1, 100_000 * 10**18);
        uint256 requestId = _initiate(amount);

        bytes32 lockTxHash = keccak256("lock-tx");
        vm.prank(validator1);
        bridge.confirmBridge(requestId, lockTxHash, _sign(V1_PK, requestId, lockTxHash));

        (, , , , , CrossChainBridge.BridgeStatus st, , , , , , , , , , ) = bridge.getBridgeRequest(requestId);
        assertEq(uint256(st), uint256(CrossChainBridge.BridgeStatus.PENDING));
    }

    function testFuzz_ConfirmBridgeRejectsDoubleConfirm(uint256 amount) public {
        amount = bound(amount, 1, 100_000 * 10**18);
        uint256 requestId = _initiate(amount);

        bytes32 lockTxHash = keccak256("lock-tx");
        vm.startPrank(validator1);
        bridge.confirmBridge(requestId, lockTxHash, _sign(V1_PK, requestId, lockTxHash));
        vm.expectRevert("Already confirmed");
        bridge.confirmBridge(requestId, lockTxHash, _sign(V1_PK, requestId, lockTxHash));
        vm.stopPrank();
    }

    function testFuzz_ConfirmBridgeRejectsNonValidator(address caller, uint256 amount) public {
        vm.assume(caller != validator1 && caller != validator2 && caller != validator3);
        amount = bound(amount, 1, 100_000 * 10**18);
        uint256 requestId = _initiate(amount);

        vm.prank(caller);
        vm.expectRevert("Not an active validator");
        bridge.confirmBridge(requestId, keccak256("x"), "");
    }

    function testFuzz_ConfirmBridgeRejectsBadSignature(uint256 amount, uint256 badPk) public {
        amount = bound(amount, 1, 100_000 * 10**18);
        badPk = bound(badPk, 1, type(uint160).max);
        address badSigner = vm.addr(badPk);
        vm.assume(badSigner != validator1 && badSigner != validator2 && badSigner != validator3);

        uint256 requestId = _initiate(amount);
        bytes32 lockTxHash = keccak256("lock-tx");

        vm.prank(validator1);
        vm.expectRevert("Invalid signature");
        bridge.confirmBridge(requestId, lockTxHash, _sign(badPk, requestId, lockTxHash));
    }

    function testFuzz_ConfirmBridgeRevertsAfterTimeout(uint256 amount) public {
        amount = bound(amount, 1, 100_000 * 10**18);
        uint256 requestId = _initiate(amount);

        vm.warp(block.timestamp + 24 hours + 1);
        bytes32 lockTxHash = keccak256("lock-tx");
        vm.prank(validator1);
        vm.expectRevert("Bridge request expired");
        bridge.confirmBridge(requestId, lockTxHash, _sign(V1_PK, requestId, lockTxHash));
    }

    function testFuzz_ValidateBridgeRequest(uint256 amount) public {
        amount = bound(amount, 1, 100_000 * 10**18);
        uint256 requestId = _initiate(amount);

        bytes32 lockTxHash = keccak256("lock-tx");
        assertTrue(bridge.validateBridgeRequest(requestId, lockTxHash, _sign(V1_PK, requestId, lockTxHash)));
        assertFalse(bridge.validateBridgeRequest(requestId, lockTxHash, _sign(0x9999, requestId, lockTxHash)));
    }

    // ---------- release attestation (#3565) ----------
    // The old target-side completeBridge was unreachable on every
    // deployment; completion is now a source-side quorum-attested
    // markReleased. These fuzzes exercise the real flow.

    function testFuzz_MarkReleasedQuorumCompletes(uint256 amount) public {
        amount = bound(amount, 1, 100_000 * 10**18);
        uint256 requestId = _initiateAndConfirm(amount);

        bytes32 releaseTxHash = keccak256("release-tx");
        _markReleased(0, requestId, releaseTxHash);
        _markReleased(1, requestId, releaseTxHash);
        // 2 of 3 votes — still CONFIRMED, principal still locked.
        (, , , , , CrossChainBridge.BridgeStatus st, , , , , , , , , , ) = bridge.getBridgeRequest(requestId);
        assertEq(uint256(st), uint256(CrossChainBridge.BridgeStatus.CONFIRMED));

        _markReleased(2, requestId, releaseTxHash); // quorum 3 -> COMPLETED

        (, , , , , CrossChainBridge.BridgeStatus stDone, , , , , , , bytes32 relHash, , , ) =
            bridge.getBridgeRequest(requestId);
        assertEq(uint256(stDone), uint256(CrossChainBridge.BridgeStatus.COMPLETED));
        assertEq(relHash, releaseTxHash);
        // Principal stays locked — it backs the minted supply.
        assertEq(sourceToken.balanceOf(address(bridge)), amount);
        assertEq(bridge.totalBridgedAmount(), amount);

        // A completed request can never be cancelled or re-attested.
        vm.prank(user);
        vm.expectRevert("Request not pending or confirmed");
        bridge.cancelBridge(requestId, "too late");
        vm.prank(validator1);
        vm.expectRevert("Request not confirmed");
        bridge.attestNotReleased(requestId, _signNotReleased(V1_PK, requestId));
    }

    function testFuzz_MarkReleasedRequiresConfirmed(uint256 amount) public {
        amount = bound(amount, 1, 100_000 * 10**18);
        uint256 requestId = _initiate(amount); // PENDING — never confirmed

        vm.prank(validator1);
        vm.expectRevert("Request not confirmed");
        bridge.markReleased(requestId, keccak256("release-tx"), _signRelease(V1_PK, requestId, keccak256("release-tx")));
    }

    function testFuzz_MarkReleasedRejectsBadSignature(uint256 amount, uint256 badPk) public {
        amount = bound(amount, 1, 100_000 * 10**18);
        badPk = bound(badPk, 1, type(uint160).max);
        address badSigner = vm.addr(badPk);
        vm.assume(badSigner != validator1 && badSigner != validator2 && badSigner != validator3);
        uint256 requestId = _initiateAndConfirm(amount);

        bytes32 releaseTxHash = keccak256("release-tx");
        vm.prank(validator1);
        vm.expectRevert("Invalid signature");
        bridge.markReleased(requestId, releaseTxHash, _signRelease(badPk, requestId, releaseTxHash));
    }

    function testFuzz_MarkReleasedRejectsDoubleVote(uint256 amount) public {
        amount = bound(amount, 1, 100_000 * 10**18);
        uint256 requestId = _initiateAndConfirm(amount);

        bytes32 releaseTxHash = keccak256("release-tx");
        _markReleased(0, requestId, releaseTxHash);
        vm.prank(validator1);
        vm.expectRevert("Release already attested");
        bridge.markReleased(requestId, releaseTxHash, _signRelease(V1_PK, requestId, releaseTxHash));
    }

    /// A confirmation signature must never verify as a release attestation —
    /// the EIP-712 struct types are domain-separated (#3565).
    function testFuzz_ConfirmSigCannotReplayAsRelease(uint256 amount) public {
        amount = bound(amount, 1, 100_000 * 10**18);
        uint256 requestId = _initiateAndConfirm(amount);

        bytes32 shared = keccak256("shared-hash");
        // A perfectly valid CONFIRMATION signature over (requestId, shared)
        // — replayed as a release vote it must fail: the BridgeRelease
        // typehash produces a different digest.
        bytes memory confirmSig = _sign(V1_PK, requestId, shared);
        vm.prank(validator1);
        vm.expectRevert("Invalid signature");
        bridge.markReleased(requestId, shared, confirmSig);
    }

    /// The release digest binds (requestId, releaseTxHash): a signature for
    /// one request/hash pair cannot attest another.
    function testFuzz_ReleaseSigBindsRequestAndHash(uint256 amount) public {
        amount = bound(amount, 1, 100_000 * 10**18);
        uint256 requestId = _initiateAndConfirm(amount);
        uint256 requestId2 = _initiateAndConfirm(amount); // second CONFIRMED request
        assertGt(requestId2, requestId);

        bytes32 releaseTxHash = keccak256("release-tx");
        bytes memory sig = _signRelease(V1_PK, requestId, releaseTxHash);

        // Replay requestId's signature against requestId2 — different
        // requestId in the struct -> different digest -> invalid.
        vm.prank(validator1);
        vm.expectRevert("Invalid signature");
        bridge.markReleased(requestId2, releaseTxHash, sig);

        // Same requestId but a different releaseTxHash -> invalid too.
        vm.prank(validator1);
        vm.expectRevert("Invalid signature");
        bridge.markReleased(requestId, keccak256("other-release"), sig);
    }

    // ---------- not-released attestation + gated refund (#3565) ----------

    /// The decisive pin: a CONFIRMED request past COMPLETION_TIMEOUT with
    /// NO attestations can NEVER be refunded — time alone is not enough.
    /// Pre-fix this refunded the principal (the double-spend).
    function testFuzz_CancelConfirmedNoAttestationReverts(uint256 amount) public {
        amount = bound(amount, 1, 100_000 * 10**18);
        uint256 requestId = _initiateAndConfirm(amount);

        vm.warp(block.timestamp + 25 hours); // past confirmedAt + 24h
        uint256 balBefore = sourceToken.balanceOf(user);
        vm.prank(user);
        vm.expectRevert("Not-released quorum required");
        bridge.cancelBridge(requestId, "expired");
        assertEq(sourceToken.balanceOf(user), balBefore);
    }

    /// not-released quorum -> the CONFIRMED-expiry refund opens; release is
    /// permanently blocked for the request.
    function testFuzz_NotReleasedQuorumEnablesRefund(uint256 amount) public {
        amount = bound(amount, 1, 100_000 * 10**18);
        uint256 requestId = _initiateAndConfirm(amount);

        _attestNotReleased(0, requestId);
        _attestNotReleased(1, requestId);
        _attestNotReleased(2, requestId); // quorum 3 -> flag set

        vm.warp(block.timestamp + 25 hours);
        uint256 balBefore = sourceToken.balanceOf(user);
        vm.prank(user);
        bridge.cancelBridge(requestId, "never released");
        assertEq(sourceToken.balanceOf(user), balBefore + amount);
        (, , , , , CrossChainBridge.BridgeStatus st, , , , , , , , , , ) = bridge.getBridgeRequest(requestId);
        assertEq(uint256(st), uint256(CrossChainBridge.BridgeStatus.CANCELLED));
    }

    /// Once the not-released quorum lands, markReleased and
    /// finalizeReleased can never complete the request — mutual exclusion.
    function testFuzz_NotReleasedQuorumBlocksRelease(uint256 amount) public {
        amount = bound(amount, 1, 100_000 * 10**18);
        uint256 requestId = _initiateAndConfirm(amount);

        _attestNotReleased(0, requestId);
        _attestNotReleased(1, requestId);
        _attestNotReleased(2, requestId);

        bytes32 releaseTxHash = keccak256("release-tx");
        vm.prank(validator1);
        vm.expectRevert("Not-released quorum attested");
        bridge.markReleased(requestId, releaseTxHash, _signRelease(V1_PK, requestId, releaseTxHash));
        vm.expectRevert("Not-released quorum attested");
        bridge.finalizeReleased(requestId);
    }

    /// finalizeReleased covers the stuck case: release votes reach quorum
    /// only after validator removals shrink the live set — no further
    /// markReleased call is needed (or possible from removed voters).
    function testFuzz_FinalizeReleasedAfterSetShrink(uint256 amount) public {
        amount = bound(amount, 1, 100_000 * 10**18);
        uint256 requestId = _initiateAndConfirm(amount);

        bytes32 releaseTxHash = keccak256("release-tx");
        _markReleased(0, requestId, releaseTxHash);
        _markReleased(1, requestId, releaseTxHash); // 2 < quorum 3

        // Remove the non-voting validator3: live 3 -> 2, threshold
        // min(requiredAtCreation=3, live=2) = 2, and both remaining active
        // validators already voted -> quorum reachable with no further
        // markReleased call (validator3 could not have supplied one anyway).
        bridge.removeValidator(validator3);

        vm.prank(address(0x99)); // permissionless
        bridge.finalizeReleased(requestId);

        (, , , , , CrossChainBridge.BridgeStatus st, , , , , , , , , , ) = bridge.getBridgeRequest(requestId);
        assertEq(uint256(st), uint256(CrossChainBridge.BridgeStatus.COMPLETED));
    }

    /// ---------- cancel ----------

    function testFuzz_CancelBridgeRefunds(uint256 amount) public {
        amount = bound(amount, 1, 100_000 * 10**18);
        uint256 requestId = _initiate(amount); // token registered with fee = 0 in setUp

        uint256 before = sourceToken.balanceOf(user);
        vm.warp(block.timestamp + 24 hours + 1);
        vm.prank(user);
        bridge.cancelBridge(requestId, "timed out");

        assertEq(sourceToken.balanceOf(user), before + amount);
        (, , , , , CrossChainBridge.BridgeStatus st, , , , , , , , , , ) = bridge.getBridgeRequest(requestId);
        assertEq(uint256(st), uint256(CrossChainBridge.BridgeStatus.CANCELLED));
    }

    function testFuzz_CancelBridgeRevertsBeforeTimeout(uint256 amount) public {
        amount = bound(amount, 1, 100_000 * 10**18);
        uint256 requestId = _initiate(amount);

        vm.prank(user);
        vm.expectRevert("Bridge not expired");
        bridge.cancelBridge(requestId, "too early");
    }

    function testFuzz_CancelBridgeOnlySenderOrOwner(address caller, uint256 amount) public {
        vm.assume(caller != user && caller != owner);
        amount = bound(amount, 1, 100_000 * 10**18);
        uint256 requestId = _initiate(amount);

        vm.warp(block.timestamp + 24 hours + 1);
        vm.prank(caller);
        vm.expectRevert("Not authorized to cancel");
        bridge.cancelBridge(requestId, "nope");
    }

    /**
     * @dev Regression test: when a fee was charged, initiateBridge already forwarded
     *      it to feeRecipient, so cancelBridge must refund only `amount` (the
     *      previously written `amount + fee` always reverted on insufficient balance).
     */
    function testFuzz_CancelBridgeWithFeeRefundsAmount(uint256 amount, uint256 feePct) public {
        amount = bound(amount, 10_000, 100_000 * 10**18);
        feePct = bound(feePct, 1, 500);
        uint256 fee = (amount * feePct) / 10000;
        vm.assume(fee > 0);

        bridge.addSupportedToken(address(sourceToken), 500_000 * 10**18, feePct, false);

        vm.startPrank(user);
        sourceToken.approve(address(bridge), amount + fee);
        uint256 requestId = bridge.initiateBridge(
            address(sourceToken), address(targetToken), amount, TARGET_CHAIN, recipient
        );
        vm.stopPrank();

        uint256 before = sourceToken.balanceOf(user);
        vm.warp(block.timestamp + 24 hours + 1);
        vm.prank(user);
        bridge.cancelBridge(requestId, "timed out");

        assertEq(sourceToken.balanceOf(user), before + amount);
        (, , , , , CrossChainBridge.BridgeStatus st, , , , , , , , , , ) = bridge.getBridgeRequest(requestId);
        assertEq(uint256(st), uint256(CrossChainBridge.BridgeStatus.CANCELLED));
    }

    // ---------- misc ----------

    function testFuzz_GetBridgeRequestRejectsInvalidId(uint256 requestId) public {
        vm.assume(requestId == 0 || requestId > bridge.requestCounter());

        vm.expectRevert("Invalid request ID");
        bridge.getBridgeRequest(requestId);
    }

    function testFuzz_EmergencyWithdraw(uint256 amount) public {
        amount = bound(amount, 1, 100_000 * 10**18);
        _initiate(amount);

        uint256 before = sourceToken.balanceOf(owner);
        bridge.emergencyWithdraw(address(sourceToken), amount);
        assertEq(sourceToken.balanceOf(owner), before + amount);
    }

    function testFuzz_EmergencyWithdrawOnlyOwner(address caller, uint256 amount) public {
        vm.assume(caller != owner);
        amount = bound(amount, 1, 1000);

        vm.prank(caller);
        vm.expectRevert("Ownable: caller is not the owner");
        bridge.emergencyWithdraw(address(sourceToken), amount);
    }

    // ---------- boundary & replay coverage ----------

    function testFuzz_InitiateRejectsSameChain(uint256 amount) public {
        amount = bound(amount, 1, 1000);
        // The same-chain check only fires when the current chain is itself
        // supported — the constructor registers TARGET_CHAIN (Ethereum).
        vm.chainId(TARGET_CHAIN);
        vm.startPrank(user);
        sourceToken.approve(address(bridge), amount);
        vm.expectRevert("Same chain bridging not allowed");
        bridge.initiateBridge(address(sourceToken), address(targetToken), amount, TARGET_CHAIN, recipient);
        vm.stopPrank();
    }

    /// #3565: once the release quorum lands the request is COMPLETED — a
    /// second markReleased reverts on status, and cancelBridge can never
    /// refund it (the principal stays locked backing the minted supply).
    function testFuzz_ReleaseRejectsReplay(uint256 amount) public {
        amount = bound(amount, 1, 100_000 * 10**18);
        uint256 requestId = _initiateAndConfirm(amount);

        bytes32 releaseTxHash = keccak256("release-tx");
        _markReleased(0, requestId, releaseTxHash);
        _markReleased(1, requestId, releaseTxHash);
        _markReleased(2, requestId, releaseTxHash); // quorum -> COMPLETED

        vm.prank(validator1);
        vm.expectRevert("Request not confirmed");
        bridge.markReleased(requestId, releaseTxHash, _signRelease(V1_PK, requestId, releaseTxHash));
        vm.prank(user);
        vm.expectRevert("Request not pending or confirmed");
        bridge.cancelBridge(requestId, "replay");
    }

    function testFuzz_ConfirmRejectsCancelledRequest(uint256 amount) public {
        amount = bound(amount, 1, 1000);
        uint256 requestId = _initiate(amount);

        vm.warp(block.timestamp + 25 hours);
        vm.prank(user);
        bridge.cancelBridge(requestId, "timed out");

        bytes32 lockTxHash = keccak256("lock-tx");
        vm.prank(validator1);
        vm.expectRevert("Request not pending");
        bridge.confirmBridge(requestId, lockTxHash, _sign(V1_PK, requestId, lockTxHash));
    }

    function testFuzz_CancelRejectsConfirmedBeforeCompletionTimeout(uint256 amount) public {
        amount = bound(amount, 1, 1000);
        uint256 requestId = _initiateAndConfirm(amount);

        // confirmed but inside the completion window — still locked (#795)
        vm.warp(block.timestamp + 23 hours);
        vm.prank(user);
        vm.expectRevert("Confirmed request not expired");
        bridge.cancelBridge(requestId, "too early");
    }

    /// #3565: the CONFIRMED-expiry refund now requires a not-released
    /// quorum — validators attest the target-side release never happened,
    /// then the sender exits on the source chain and gets the principal
    /// back — never the fee (2C). Time alone no longer suffices (pinned by
    /// testFuzz_CancelConfirmedNoAttestationReverts).
    function testFuzz_CancelConfirmedAfterExpiryRefundsPrincipalOnly(uint256 amount) public {
        amount = bound(amount, 1, 1000);
        uint256 requestId = _initiateAndConfirm(amount);

        _attestNotReleased(0, requestId);
        _attestNotReleased(1, requestId);
        _attestNotReleased(2, requestId); // quorum -> refund path opens

        vm.warp(block.timestamp + 25 hours); // past confirmedAt + COMPLETION_TIMEOUT
        uint256 balBefore = sourceToken.balanceOf(user);
        vm.prank(user);
        bridge.cancelBridge(requestId, "expired");

        (, , , uint256 amt, , CrossChainBridge.BridgeStatus st, , , , , , , , , , ) = bridge.getBridgeRequest(requestId);
        assertTrue(st == CrossChainBridge.BridgeStatus.CANCELLED);
        assertEq(sourceToken.balanceOf(user), balBefore + amt);
    }

    function test_GetUserBridgeHistory() public {
        uint256 requestId = _initiate(1000);
        uint256 requestId2 = _initiate(2000);

        uint256[] memory history = bridge.getUserBridgeHistory(user);
        assertEq(history.length, 2);
        assertEq(history[0], requestId);
        assertEq(history[1], requestId2);
    }

    function testFuzz_EmergencyPauseUnpause(uint256 amount) public {
        amount = bound(amount, 1, 1000);
        bridge.emergencyPause();

        vm.startPrank(user);
        sourceToken.approve(address(bridge), amount);
        vm.expectRevert("Pausable: paused");
        bridge.initiateBridge(address(sourceToken), address(targetToken), amount, TARGET_CHAIN, recipient);
        vm.stopPrank();

        bridge.unpause();
        uint256 requestId = _initiate(amount);
        assertGt(requestId, 0);
    }

    function test_AddSupportedChainRejectsZeroId() public {
        vm.expectRevert("Invalid chain ID");
        bridge.addSupportedChain(0, CrossChainBridge.ChainType.POLYGON, "x", address(0), 12);
    }

    function test_RemoveValidatorMiddleCompacts() public {
        // Removing the middle validator must not leave an active gap in the
        // activeValidators array used for confirmation thresholds.
        bridge.removeValidator(validator2);

        (, bool stillActive, ,,) = bridge.validators(validator2);
        assertFalse(stillActive);
        assertEq(bridge.activeValidators(0), validator1);
        assertEq(bridge.activeValidators(1), validator3);
    }
}
