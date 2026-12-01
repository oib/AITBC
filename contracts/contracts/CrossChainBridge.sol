// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";
import "@openzeppelin/contracts/access/Ownable.sol";
import "@openzeppelin/contracts/security/ReentrancyGuard.sol";
import "@openzeppelin/contracts/security/Pausable.sol";
import "@openzeppelin/contracts/utils/cryptography/ECDSA.sol";
import "@openzeppelin/contracts/utils/cryptography/EIP712.sol";

/**
 * @title CrossChainBridge
 * @dev Secure cross-chain asset transfer protocol with validator-quorum
 *      attestation
 * @notice Enables bridging of assets between different blockchain networks.
 *         Lock is attested by a validator quorum (confirmBridge); the
 *         target-side release and the not-released refund gate are likewise
 *         quorum-attested on the source chain (#3565) — the old
 *         target-chain completeBridge/Merkle flow was unreachable on every
 *         deployment and has been removed.
 */
contract CrossChainBridge is Ownable, ReentrancyGuard, Pausable, EIP712 {
    using SafeERC20 for IERC20;
    using ECDSA for bytes32;

    // Constants
    uint256 public constant BRIDGE_FEE_PERCENTAGE = 50; // 0.5% bridge fee
    uint256 public constant BASIS_POINTS = 10000;
    uint256 public constant MAX_FEE = 500; // Maximum 5% fee
    // Quorum floor (#795): a bridge request can never require fewer than
    // MIN_QUORUM active confirmations, and removeValidator cannot shrink the
    // live set below it, so the floor is reachable by construction.
    uint256 public constant MIN_QUORUM = 2;
    // Cap on the validator set: confirm/finalize loop over activeValidators,
    // so the set size bounds their gas.
    uint256 public constant MAX_VALIDATORS = 16;
    uint256 public constant BRIDGE_TIMEOUT = 24 hours;
    uint256 public constant COMPLETION_TIMEOUT = 24 hours;
    uint256 public constant MAX_BRIDGE_AMOUNT = 1000000 * 1e18; // Max 1M tokens per bridge

    // EIP-712 typehash for validator bridge confirmations (#1463). The signed
    // struct binds requestId + lockTxHash; the domain separator binds the
    // digest to this chain (chainid) and this deployment (verifyingContract =
    // address(this)). The previous scheme hashed
    // keccak256(abi.encodePacked(requestId, lockTxHash, block.chainid)) under
    // an "Ethereum Signed Message" prefix -- it carried chainid but NOT the
    // contract address, so a validator signature minted for one bridge
    // deployment replayed on any other deployment of the same contract on the
    // same chain (requestIds are per-contract counters starting at 1, so
    // collisions are trivial -- e.g. across the #795 redeploys).
    //
    // DEPLOYMENT NOTE: this changes the signed digest format. Every existing
    // deployment (e.g. the live Sepolia bridge) keeps verifying the OLD format
    // until it is replaced; validators must sign the EIP-712 digest produced
    // by confirmationDigest() and the new bytecode must be deployed for the
    // change to take effect. Signatures in the old format are rejected.
    bytes32 private constant CONFIRMATION_TYPEHASH = keccak256(
        "BridgeConfirmation(uint256 requestId,bytes32 lockTxHash)"
    );

    // EIP-712 typehashes for the release-side attestations (#3565). They
    // share the confirmation domain separator (name/version/chainid/
    // verifyingContract) but carry DISTINCT struct types, so a signature
    // minted for one attestation kind can never be replayed as another:
    // a BridgeConfirmation signature does not verify as a BridgeRelease or
    // BridgeNotReleased vote, and vice versa.
    //
    // DEPLOYMENT NOTE (same as #1463): off-chain validators must sign the
    // EIP-712 digests exposed by releaseDigest() / notReleasedDigest() —
    // sign the 32-byte digest directly, no EIP-191 prefix.
    bytes32 private constant RELEASE_TYPEHASH = keccak256(
        "BridgeRelease(uint256 requestId,bytes32 releaseTxHash)"
    );
    bytes32 private constant NOT_RELEASED_TYPEHASH = keccak256(
        "BridgeNotReleased(uint256 requestId)"
    );

    // Enums
    enum BridgeStatus { PENDING, CONFIRMED, COMPLETED, FAILED, CANCELLED }
    enum ChainType { ETHEREUM, POLYGON, BSC, ARBITRUM, OPTIMISM, AVALANCHE }

    // Structs
    struct BridgeRequest {
        uint256 requestId;
        address sourceToken;
        address targetToken;
        uint256 amount;
        uint256 sourceChainId;
        uint256 targetChainId;
        address recipient;
        address sender;
        uint256 fee;
        bytes32 lockTxHash;
        // Winning release-tx tally once validators attest the target-side
        // release (#3565) — repurposed from the dead target-chain
        // "unlockTxHash" slot of the unreachable completeBridge flow.
        bytes32 releaseTxHash;
        BridgeStatus status;
        uint256 createdAt;
        uint256 confirmedAt;
        uint256 completedAt;
        uint256 confirmations;
        // Quorum snapshot taken at initiation (#795): later validator-set or
        // policy changes never rewrite an in-flight request's threshold.
        uint256 requiredAtCreation;
        mapping(address => bool) hasConfirmed;
        // Which lockTxHash each validator actually signed (#3566). Quorum is
        // tallied per hash across the live validator set, so the first
        // confirmer can no longer pin request.lockTxHash for everyone else.
        mapping(address => bytes32) confirmedHash;
        // Release-side attestations (#3565), mirroring the confirmation
        // pair above: hasReleased/releasedHash tally per releaseTxHash so a
        // racer cannot pin a junk release hash, and hasNotReleased records
        // the quorum-signed "funds were NOT released" votes that gate the
        // CONFIRMED-expiry refund in cancelBridge.
        mapping(address => bool) hasReleased;
        mapping(address => bytes32) releasedHash;
        mapping(address => bool) hasNotReleased;
        // Set once a quorum of active validators attests the request was
        // never released — terminal for the release path, and the ONLY
        // thing that unlocks the CONFIRMED-expiry refund.
        bool notReleasedQuorum;
    }

    struct SupportedToken {
        address tokenAddress;
        bool isActive;
        uint256 bridgeLimit;
        uint256 feePercentage;
        bool requiresWhitelist;
    }

    struct ChainConfig {
        uint256 chainId;
        ChainType chainType;
        string name;
        bool isActive;
        address bridgeContract;
        uint256 avgBlockTime;
    }

    struct Validator {
        address validatorAddress;
        bool isActive;
        // Reserved for a future weighted-quorum design (#795 residual):
        // stored and emitted but deliberately unused in confirmation
        // counting — confirmBridge tallies one vote per validator. Kept in
        // the API (param + ValidatorAdded event) for tooling stability; do
        // not read it as a live weight until weighted quorum ships.
        uint256 weight;
        uint256 lastValidation;
        uint256 totalValidations;
    }

    // State variables
    uint256 public requestCounter;
    uint256 public totalBridgedAmount;
    uint256 public totalFeesCollected;
    address public feeRecipient;

    // Mappings
    // internal: the flattened auto-getter exceeds the ABI encoder stack
    // (>=14 return values) without the optimizer; use getBridgeRequest().
    mapping(uint256 => BridgeRequest) internal bridgeRequests;
    mapping(address => SupportedToken) public supportedTokens;
    mapping(uint256 => ChainConfig) public supportedChains;
    mapping(address => Validator) public validators;
    mapping(uint256 => address[]) public chainValidators;
    mapping(address => uint256[]) public userBridgeHistory;
    // #3576: per-token sender allowlist enforced by initiateBridge when the
    // token's requiresWhitelist flag is set (previously stored, never read).
    mapping(address => mapping(address => bool)) public tokenWhitelist;

    // Arrays
    address[] public activeValidators;
    uint256[] public supportedChainIds;
    address[] public supportedTokenAddresses;

    // Events
    event BridgeInitiated(
        uint256 indexed requestId,
        address indexed sender,
        address indexed recipient,
        address sourceToken,
        uint256 amount,
        uint256 sourceChainId,
        uint256 targetChainId
    );
    event BridgeConfirmed(uint256 indexed requestId, address indexed validator, bytes32 lockTxHash);
    // releaseTxHash is the winning release tally's hash — the observable
    // record of which target-side release transaction the quorum attested
    // (#3565). Fires when the release quorum lands (markReleased or
    // finalizeReleased); the principal stays locked in the contract.
    event BridgeCompleted(uint256 indexed requestId, bytes32 releaseTxHash);
    event BridgeCancelled(uint256 indexed requestId);
    // lockTxHash is the winning tally's hash — the observable record of
    // which lock transaction the quorum actually attested (#3566).
    event BridgeFinalized(uint256 indexed requestId, bytes32 lockTxHash);
    // Release-side attestation events (#3565): one per validator vote, and
    // BridgeNotReleasedQuorum when that side's quorum lands (the flag that
    // gates the CONFIRMED-expiry refund). A release quorum has no separate
    // event — it emits BridgeCompleted directly.
    event BridgeReleaseAttested(uint256 indexed requestId, address indexed validator, bytes32 releaseTxHash);
    event BridgeNotReleasedAttested(uint256 indexed requestId, address indexed validator);
    event BridgeNotReleasedQuorum(uint256 indexed requestId);
    event ValidatorAdded(address indexed validator, uint256 weight);
    event ValidatorRemoved(address indexed validator);
    event TokenSupported(address indexed token, uint256 bridgeLimit, uint256 fee);
    event ChainSupported(uint256 indexed chainId, string name, ChainType chainType);
    // #3577: per-token/chain deactivation — only a whole-bridge pause could
    // stop deposits to a dead target before.
    event TokenActiveChanged(address indexed token, bool active);
    event ChainActiveChanged(uint256 indexed chainId, bool active);
    event TokenWhitelistUpdated(address indexed token, address indexed account, bool allowed);

    // Modifiers
    modifier onlyActiveValidator() {
        require(validators[msg.sender].isActive, "Not an active validator");
        _;
    }

    modifier validRequest(uint256 requestId) {
        require(requestId > 0 && requestId <= requestCounter, "Invalid request ID");
        _;
    }

    modifier supportedToken(address token) {
        require(supportedTokens[token].isActive, "Token not supported");
        _;
    }

    modifier supportedChain(uint256 chainId) {
        require(supportedChains[chainId].isActive, "Chain not supported");
        _;
    }

    modifier withinBridgeLimit(address token, uint256 amount) {
        require(amount <= supportedTokens[token].bridgeLimit, "Amount exceeds bridge limit");
        _;
    }

    constructor(address _feeRecipient) EIP712("CrossChainBridge", "1") {
        // A zero recipient would revert every fee-bearing deposit at the
        // fee forward; reject it at deployment instead of discovering it
        // on the first bridge (#3579).
        require(_feeRecipient != address(0), "Invalid fee recipient");
        feeRecipient = _feeRecipient;

        // Initialize with Ethereum mainnet
        _addChain(1, ChainType.ETHEREUM, "Ethereum", true, address(0), 12);
    }

    /**
     * @dev Initiates a cross-chain bridge transfer
     * @param sourceToken Address of the source token
     * @param targetToken Address of the target token
     * @param amount Amount to bridge
     * @param targetChainId Target chain ID
     * @param recipient Recipient address on target chain
     * @return requestId The bridge request ID
     */
    function initiateBridge(
        address sourceToken,
        address targetToken,
        uint256 amount,
        uint256 targetChainId,
        address recipient
    )
        external
        nonReentrant
        whenNotPaused
        supportedToken(sourceToken)
        supportedChain(targetChainId)
        withinBridgeLimit(sourceToken, amount)
        returns (uint256 requestId)
    {
        require(sourceToken != address(0), "Invalid source token");
        require(targetToken != address(0), "Invalid target token");
        require(recipient != address(0), "Invalid recipient");
        require(amount > 0, "Amount must be greater than 0");
        require(amount <= MAX_BRIDGE_AMOUNT, "Amount exceeds max bridge amount");
        require(targetChainId != block.chainid, "Same chain bridging not allowed");
        // The floor guard keeps quorumFor(n) >= MIN_QUORUM satisfiable: with
        // fewer than MIN_QUORUM active validators no request could ever reach
        // quorum, so bridging is disabled rather than silently bricked.
        require(activeValidators.length >= MIN_QUORUM, "Not enough active validators");
        // #3576: requiresWhitelist was stored by addSupportedToken but never
        // enforced — any address could bridge a token configured as
        // whitelist-only. An empty whitelist fails closed.
        require(
            !supportedTokens[sourceToken].requiresWhitelist ||
                tokenWhitelist[sourceToken][msg.sender],
            "Sender not whitelisted for token"
        );

        // Calculate bridge fee
        uint256 fee = (amount * supportedTokens[sourceToken].feePercentage) / BASIS_POINTS;
        uint256 totalAmount = amount + fee;

        // Transfer tokens to contract
        IERC20(sourceToken).safeTransferFrom(msg.sender, address(this), totalAmount);

        // Create bridge request
        requestCounter++;
        requestId = requestCounter;

        BridgeRequest storage request = bridgeRequests[requestId];
        request.requestId = requestId;
        request.sourceToken = sourceToken;
        request.targetToken = targetToken;
        request.amount = amount;
        request.sourceChainId = block.chainid;
        request.targetChainId = targetChainId;
        request.recipient = recipient;
        request.sender = msg.sender;
        request.fee = fee;
        request.status = BridgeStatus.PENDING;
        request.createdAt = block.timestamp;
        request.requiredAtCreation = quorumFor(activeValidators.length);

        // Update statistics
        totalBridgedAmount += amount;
        totalFeesCollected += fee;
        userBridgeHistory[msg.sender].push(requestId);

        // Transfer fee to fee recipient
        if (fee > 0) {
            IERC20(sourceToken).safeTransfer(feeRecipient, fee);
        }

        emit BridgeInitiated(
            requestId,
            msg.sender,
            recipient,
            sourceToken,
            amount,
            block.chainid,
            targetChainId
        );

        return requestId;
    }

    /**
     * @dev Confirms a bridge request by a validator. #3578: gated by
     * whenNotPaused like the rest of the bridge — during an emergency pause
     * even a leaked validator key must not move PENDING requests to
     * CONFIRMED.
     * @param requestId The bridge request ID
     * @param lockTxHash The transaction hash of the lock transaction
     * @param signature Validator signature
     */
    function confirmBridge(
        uint256 requestId,
        bytes32 lockTxHash,
        bytes memory signature
    )
        external
        onlyActiveValidator
        whenNotPaused
        validRequest(requestId)
    {
        BridgeRequest storage request = bridgeRequests[requestId];

        require(request.status == BridgeStatus.PENDING, "Request not pending");
        require(!request.hasConfirmed[msg.sender], "Already confirmed");
        require(block.timestamp <= request.createdAt + BRIDGE_TIMEOUT, "Bridge request expired");

        // Verify signature. The digest is EIP-712 (#1463): the domain
        // separator binds it to this chain and this contract deployment, so
        // a signature minted for another bridge instance cannot be replayed
        // here even when requestId and lockTxHash collide.
        bytes32 digest = _confirmationDigest(requestId, lockTxHash);
        require(_verifySignature(digest, signature, msg.sender), "Invalid signature");

        // Record the vote. Votes are tallied PER lockTxHash (#3566): each
        // signature binds (requestId, lockTxHash, chainId) and
        // _winningLockHash crowns the hash with the most active-validator
        // votes, so a fast confirmer signing a junk hash adds one vote to a
        // losing tally instead of pinning the request for every later
        // confirmer (the old first-confirmer agreement rule let one racer
        // force honest validators to attest a junk hash or stall forever).
        request.hasConfirmed[msg.sender] = true;
        request.confirmedHash[msg.sender] = lockTxHash;
        request.confirmations++;
        validators[msg.sender].lastValidation = block.timestamp;
        validators[msg.sender].totalValidations++;

        // Check if quorum is met — the same check finalizeConfirmed uses, so
        // there is one definition of "quorum met" on this contract.
        if (_quorumMet(request)) {
            _setConfirmed(requestId, request);
        }

        emit BridgeConfirmed(requestId, msg.sender, lockTxHash);
    }

    /**
     * @dev Permissionlessly finalizes a PENDING request whose effective
     * confirmations already meet its snapshot quorum (#795). Covers the
     * stuck-request case: validators may stop confirming once the threshold
     * was already reachable (e.g. a validator was removed after confirming),
     * and no further confirmBridge call may ever arrive to flip the state.
     * #3578: gated by whenNotPaused — the permissionless path must not move
     * requests to CONFIRMED during an emergency pause either.
     */
    function finalizeConfirmed(uint256 requestId)
        external
        nonReentrant
        whenNotPaused
        validRequest(requestId)
    {
        BridgeRequest storage request = bridgeRequests[requestId];
        require(request.status == BridgeStatus.PENDING, "Request not pending");
        require(block.timestamp <= request.createdAt + BRIDGE_TIMEOUT, "Bridge request expired");
        require(_quorumMet(request), "Quorum not met");
        _setConfirmed(requestId, request);
    }

    /**
     * @dev Attests, as an active validator, that the target-side release of
     * a CONFIRMED request happened — one vote per validator per request,
     * tallied PER releaseTxHash across the live validator set exactly like
     * confirmBridge's per-lockTxHash tally (#3566/#3565). When the winning
     * hash reaches the request's quorum threshold the request flips to
     * COMPLETED: releaseTxHash records the winning tally and the principal
     * STAYS LOCKED in the contract — it backs the minted supply on the
     * target chain and is never forwarded or refunded here.
     *
     * This replaces the old target-side completeBridge, which was
     * unreachable on every deployment: it required
     * block.chainid == request.targetChainId on the same storage where
     * initiateBridge requires targetChainId != block.chainid (#3565). The
     * release fact is now attested on the SOURCE chain by validator
     * quorum, the same trust model confirmBridge already uses for the
     * lock.
     *
     * Mutual exclusion: reverts once a not-released quorum has been
     * attested — the first attestation quorum to land decides the
     * request's fate.
     *
     * @param requestId The bridge request ID
     * @param releaseTxHash The target-chain transaction hash that released
     *        the funds to the recipient
     * @param signature Validator EIP-712 signature over
     *        BridgeRelease(requestId, releaseTxHash)
     */
    function markReleased(
        uint256 requestId,
        bytes32 releaseTxHash,
        bytes memory signature
    )
        external
        onlyActiveValidator
        nonReentrant
        whenNotPaused
        validRequest(requestId)
    {
        BridgeRequest storage request = bridgeRequests[requestId];

        require(request.status == BridgeStatus.CONFIRMED, "Request not confirmed");
        require(!request.notReleasedQuorum, "Not-released quorum attested");
        require(!request.hasReleased[msg.sender], "Release already attested");
        require(!request.hasNotReleased[msg.sender], "Conflicting attestation");

        // EIP-712 digest, domain-separated from confirmations by the
        // struct type — a confirm signature cannot be replayed here.
        bytes32 digest = _releaseDigest(requestId, releaseTxHash);
        require(_verifySignature(digest, signature, msg.sender), "Invalid signature");

        request.hasReleased[msg.sender] = true;
        request.releasedHash[msg.sender] = releaseTxHash;
        validators[msg.sender].lastValidation = block.timestamp;
        validators[msg.sender].totalValidations++;

        if (_releaseQuorumMet(request)) {
            _setReleased(requestId, request);
        }

        emit BridgeReleaseAttested(requestId, msg.sender, releaseTxHash);
    }

    /**
     * @dev Attests, as an active validator, that the target-side release of
     * a CONFIRMED request did NOT happen — the quorum-signed counterpart
     * that gates the CONFIRMED-expiry refund in cancelBridge (#3565).
     * One vote per validator per request; when the live-set tally reaches
     * the request's quorum threshold, notReleasedQuorum is set — after
     * which markReleased/finalizeReleased can never complete the request.
     *
     * There is deliberately NO expiry check here: a late not-released
     * attestation is still valid (better late than never — the refund path
     * is what is gated, not the attestation).
     *
     * @param requestId The bridge request ID
     * @param signature Validator EIP-712 signature over
     *        BridgeNotReleased(requestId)
     */
    function attestNotReleased(uint256 requestId, bytes memory signature)
        external
        onlyActiveValidator
        nonReentrant
        whenNotPaused
        validRequest(requestId)
    {
        BridgeRequest storage request = bridgeRequests[requestId];

        require(request.status == BridgeStatus.CONFIRMED, "Request not confirmed");
        require(!request.hasNotReleased[msg.sender], "Not-released already attested");
        require(!request.hasReleased[msg.sender], "Conflicting attestation");

        bytes32 digest = _notReleasedDigest(requestId);
        require(_verifySignature(digest, signature, msg.sender), "Invalid signature");

        request.hasNotReleased[msg.sender] = true;
        validators[msg.sender].lastValidation = block.timestamp;
        validators[msg.sender].totalValidations++;

        // Idempotent flag-set: late votes after the quorum landed still
        // record (and emit their per-vote event) but must not re-emit the
        // quorum event.
        if (!request.notReleasedQuorum && _notReleasedQuorumMet(request)) {
            _setNotReleasedQuorum(requestId, request);
        }

        emit BridgeNotReleasedAttested(requestId, msg.sender);
    }

    /**
     * @dev Permissionlessly completes a CONFIRMED request whose release
     * tally already meets its quorum — the stuck-request mirror of
     * finalizeConfirmed (#795/#3565). Covers the case where quorum became
     * reachable WITHOUT a markReleased call (e.g. a validator was removed
     * after voting, shrinking the live set onto the threshold) and no
     * further markReleased may ever arrive.
     */
    function finalizeReleased(uint256 requestId)
        external
        nonReentrant
        whenNotPaused
        validRequest(requestId)
    {
        BridgeRequest storage request = bridgeRequests[requestId];
        require(request.status == BridgeStatus.CONFIRMED, "Request not confirmed");
        require(!request.notReleasedQuorum, "Not-released quorum attested");
        require(_releaseQuorumMet(request), "Release quorum not met");
        _setReleased(requestId, request);
    }

    /**
     * @dev Permissionlessly sets notReleasedQuorum on a CONFIRMED request
     * whose not-released tally already meets quorum — the symmetric
     * stuck-request finalizer. Without it, a request whose not-released
     * votes reached quorum only via validator-set changes (and whose
     * voters all already attested) could never unlock the refund path.
     */
    function finalizeNotReleased(uint256 requestId)
        external
        nonReentrant
        whenNotPaused
        validRequest(requestId)
    {
        BridgeRequest storage request = bridgeRequests[requestId];
        require(request.status == BridgeStatus.CONFIRMED, "Request not confirmed");
        require(!request.notReleasedQuorum, "Not-released quorum attested");
        require(_notReleasedQuorumMet(request), "Not-released quorum not met");
        _setNotReleasedQuorum(requestId, request);
    }

    /**
     * @dev Cancels a bridge request
     * @param requestId The bridge request ID
     * @param reason Reason for cancellation
     */
    function cancelBridge(uint256 requestId, string memory reason)
        external
        nonReentrant
        validRequest(requestId)
    {
        BridgeRequest storage request = bridgeRequests[requestId];

        // PENDING cancels once the initiation timeout passes; CONFIRMED
        // expires on the source chain once the completion timeout passes —
        // but NEVER on time alone (#3565): CONFIRMED is the only
        // "validators attested the lock" signal a target-side releaser
        // keys on, so a time-only refund is a guaranteed double-spend the
        // moment any release lands. The refund additionally requires
        // notReleasedQuorum — a quorum of active validators attesting the
        // request was never released. Caller is the request's sender or
        // the owner. The refund is the principal only (ruling 2C): the fee
        // paid for the attempt.
        if (request.status == BridgeStatus.PENDING) {
            require(block.timestamp > request.createdAt + BRIDGE_TIMEOUT, "Bridge not expired");
        } else {
            require(request.status == BridgeStatus.CONFIRMED, "Request not pending or confirmed");
            require(block.timestamp > request.confirmedAt + COMPLETION_TIMEOUT, "Confirmed request not expired");
            require(request.notReleasedQuorum, "Not-released quorum required");
        }
        require(
            msg.sender == request.sender || msg.sender == owner(),
            "Not authorized to cancel"
        );

        // Refund tokens to sender. Only request.amount is still held: the fee was
        // already forwarded to feeRecipient in initiateBridge, so refunding
        // amount + fee would always revert on insufficient balance.
        uint256 refundAmount = request.amount;
        IERC20(request.sourceToken).safeTransfer(request.sender, refundAmount);

        // Update status. Cancelled volume is not bridged volume — roll the
        // principal back out of the counters so totalBridgedAmount reflects
        // completed-or-in-flight principal only (#3579). The fee stays in
        // totalFeesCollected: it was collected and kept by feeRecipient.
        request.status = BridgeStatus.CANCELLED;
        totalBridgedAmount -= refundAmount;

        emit BridgeCancelled(requestId);
    }

    /**
     * @dev Gets bridge request details
     * @param requestId The bridge request ID
     * @return sourceChainId The source chain ID
     * @return targetChainId The destination chain ID
     * @return sourceToken The source token address
     * @return amount The amount to bridge
     * @return recipient The recipient address
     * @return status The request status
     * @return createdAt The request timestamp
     * @return requiredAtCreation The quorum snapshot taken at initiation
     * @return targetToken The destination token address
     * @return fee The bridge fee paid at initiation
     * @return sender The request's sender
     * @return lockTxHash The winning lock transaction hash (#3566)
     * @return releaseTxHash The winning release transaction hash once
     *         completed (#3565; was the dead target-chain unlockTxHash)
     * @return confirmedAt The confirmation timestamp
     * @return completedAt The completion timestamp
     * @return confirmations The number of validator confirmations
     */
    function getBridgeRequest(uint256 requestId)
        external
        view
        validRequest(requestId)
        returns (
            uint256 sourceChainId,
            uint256 targetChainId,
            address sourceToken,
            uint256 amount,
            address recipient,
            BridgeStatus status,
            uint256 createdAt,
            uint256 requiredAtCreation,
            address targetToken,
            uint256 fee,
            address sender,
            bytes32 lockTxHash,
            bytes32 releaseTxHash,
            uint256 confirmedAt,
            uint256 completedAt,
            uint256 confirmations
        )
    {
        BridgeRequest storage request = bridgeRequests[requestId];
        return (
            request.sourceChainId,
            request.targetChainId,
            request.sourceToken,
            request.amount,
            request.recipient,
            request.status,
            request.createdAt,
            request.requiredAtCreation,
            request.targetToken,
            request.fee,
            request.sender,
            request.lockTxHash,
            request.releaseTxHash,
            request.confirmedAt,
            request.completedAt,
            request.confirmations
        );
    }

    /**
     * @dev Gets user's bridge history
     * @param user The user address
     * @return requestIds Array of bridge request IDs
     */
    function getUserBridgeHistory(address user)
        external
        view
        returns (uint256[] memory requestIds)
    {
        return userBridgeHistory[user];
    }

    /**
     * @dev Validates a bridge request signature
     * @param requestId The bridge request ID
     * @param lockTxHash The lock transaction hash
     * @param signature The signature to validate
     * @return isValid Whether the signature is valid
     */
    function validateBridgeRequest(uint256 requestId, bytes32 lockTxHash, bytes memory signature)
        external
        view
        returns (bool isValid)
    {
        bytes32 digest = _confirmationDigest(requestId, lockTxHash);
        address recoveredAddress = digest.recover(signature);
        return validators[recoveredAddress].isActive;
    }

    /**
     * @dev The exact digest validators must sign to confirm a bridge request
     * (#1463). Exposed so off-chain signer tooling can compute it without
     * re-implementing the EIP-712 domain separator: sign this 32-byte digest
     * directly (eth_sign / EIP-191 is NOT applied -- the digest is already
     * the EIP-712 \x19\x01 digest).
     * @param requestId The bridge request ID
     * @param lockTxHash The lock transaction hash
     * @return The EIP-712 digest to sign
     */
    function confirmationDigest(uint256 requestId, bytes32 lockTxHash)
        external
        view
        returns (bytes32)
    {
        return _confirmationDigest(requestId, lockTxHash);
    }

    /**
     * @dev The exact digest validators must sign to attest a target-side
     * release (#3565) — same signing convention as confirmationDigest:
     * sign this 32-byte EIP-712 digest directly, no EIP-191 prefix.
     * @param requestId The bridge request ID
     * @param releaseTxHash The target-chain release transaction hash
     * @return The EIP-712 digest to sign
     */
    function releaseDigest(uint256 requestId, bytes32 releaseTxHash)
        external
        view
        returns (bytes32)
    {
        return _releaseDigest(requestId, releaseTxHash);
    }

    /**
     * @dev The exact digest validators must sign to attest that a
     * CONFIRMED request was never released (#3565) — the quorum-signed
     * gate for the CONFIRMED-expiry refund in cancelBridge.
     * @param requestId The bridge request ID
     * @return The EIP-712 digest to sign
     */
    function notReleasedDigest(uint256 requestId)
        external
        view
        returns (bytes32)
    {
        return _notReleasedDigest(requestId);
    }

    /**
     * @dev Release-side attestation state for a request (#3565): the
     * winning release-tx tally, the not-released vote count, and whether
     * the not-released quorum flag is set. Lets monitors and signer
     * tooling see refund eligibility without reconstructing events.
     * @param requestId The bridge request ID
     * @return releaseTxHash Winning release tally hash (0 if none)
     * @return releaseVotes Winning release tally count
     * @return notReleasedVotes Active-validator not-released attestations
     * @return notReleasedQuorum Whether the not-released quorum flag is set
     * @return releaseQuorumMet Whether the release tally currently meets quorum
     */
    function getAttestationState(uint256 requestId)
        external
        view
        validRequest(requestId)
        returns (
            bytes32 releaseTxHash,
            uint256 releaseVotes,
            uint256 notReleasedVotes,
            bool notReleasedQuorum,
            bool releaseQuorumMet
        )
    {
        BridgeRequest storage request = bridgeRequests[requestId];
        (releaseTxHash, releaseVotes) = _winningReleaseHash(request);
        notReleasedVotes = _notReleasedVotes(request);
        notReleasedQuorum = request.notReleasedQuorum;
        releaseQuorumMet = _releaseQuorumMet(request);
    }

    // Admin functions

    /**
     * @dev Adds support for a new token
     * @param tokenAddress The token address
     * @param bridgeLimit Maximum bridge amount
     * @param feePercentage Bridge fee percentage
     * @param requiresWhitelist Whether whitelist is required
     */
    function addSupportedToken(
        address tokenAddress,
        uint256 bridgeLimit,
        uint256 feePercentage,
        bool requiresWhitelist
    ) external onlyOwner {
        require(tokenAddress != address(0), "Invalid token address");
        require(feePercentage <= MAX_FEE, "Fee too high");

        // #3577: re-adding an already-supported token updates its config in
        // place — pushing again would duplicate the list entry.
        bool isNew = supportedTokens[tokenAddress].tokenAddress == address(0);
        supportedTokens[tokenAddress] = SupportedToken({
            tokenAddress: tokenAddress,
            isActive: true,
            bridgeLimit: bridgeLimit,
            feePercentage: feePercentage,
            requiresWhitelist: requiresWhitelist
        });

        if (isNew) {
            supportedTokenAddresses.push(tokenAddress);
        }
        emit TokenSupported(tokenAddress, bridgeLimit, feePercentage);
    }

    /**
     * @dev Adds support for a new blockchain
     * @param chainId The chain ID
     * @param chainType The chain type
     * @param name The chain name
     * @param bridgeContract The bridge contract address on that chain
     * @param avgBlockTime Average block time in seconds
     */
    function addSupportedChain(
        uint256 chainId,
        ChainType chainType,
        string memory name,
        address bridgeContract,
        uint256 avgBlockTime
    ) external onlyOwner {
        require(chainId > 0, "Invalid chain ID");
        require(chainId != block.chainid, "Cannot add current chain");

        // #3577: re-adding an already-supported chain updates its config in
        // place — pushing again would duplicate the list entry.
        bool isNew = supportedChains[chainId].chainId == 0;
        supportedChains[chainId] = ChainConfig({
            chainId: chainId,
            chainType: chainType,
            name: name,
            isActive: true,
            bridgeContract: bridgeContract,
            avgBlockTime: avgBlockTime
        });

        if (isNew) {
            supportedChainIds.push(chainId);
        }
        emit ChainSupported(chainId, name, chainType);
    }

    /**
     * @dev #3577: deactivate (or reactivate) a supported token without a
     * whole-bridge pause — e.g. a dead target or a delisted asset.
     */
    function setTokenActive(address token, bool active) external onlyOwner {
        require(supportedTokens[token].tokenAddress != address(0), "Token not supported");
        supportedTokens[token].isActive = active;
        emit TokenActiveChanged(token, active);
    }

    /**
     * @dev #3576: manage the per-token sender whitelist enforced by
     * initiateBridge when requiresWhitelist is set. An empty whitelist
     * fails closed — no sends until the owner allowlists accounts.
     */
    function setTokenWhitelisted(
        address token,
        address account,
        bool allowed
    ) external onlyOwner {
        require(supportedTokens[token].tokenAddress != address(0), "Token not supported");
        tokenWhitelist[token][account] = allowed;
        emit TokenWhitelistUpdated(token, account, allowed);
    }

    /**
     * @dev #3577: deactivate (or reactivate) a supported chain without a
     * whole-bridge pause.
     */
    function setChainActive(uint256 chainId, bool active) external onlyOwner {
        require(supportedChains[chainId].chainId != 0, "Chain not supported");
        supportedChains[chainId].isActive = active;
        emit ChainActiveChanged(chainId, active);
    }

    /**
     * @dev Adds a new validator
     * @param validatorAddress The validator address
     * @param weight The validator weight
     */
    function addValidator(address validatorAddress, uint256 weight) external onlyOwner {
        require(validatorAddress != address(0), "Invalid validator address");
        require(!validators[validatorAddress].isActive, "Validator already exists");
        // Bound the set: confirm/finalize cost grows linearly with it.
        require(activeValidators.length < MAX_VALIDATORS, "Validator cap reached");

        validators[validatorAddress] = Validator({
            validatorAddress: validatorAddress,
            isActive: true,
            weight: weight,
            lastValidation: 0,
            totalValidations: 0
        });

        activeValidators.push(validatorAddress);
        emit ValidatorAdded(validatorAddress, weight);
    }

    /**
     * @dev Removes a validator
     * @param validatorAddress The validator address
     */
    function removeValidator(address validatorAddress) external onlyOwner {
        require(validators[validatorAddress].isActive, "Validator not active");
        // Floor guard (#795): the live set can never shrink below MIN_QUORUM,
        // so quorumFor(n) >= MIN_QUORUM is always satisfiable and a request
        // can never be stranded below the floor.
        require(activeValidators.length - 1 >= MIN_QUORUM, "Validator floor reached");

        validators[validatorAddress].isActive = false;

        // Remove from active validators array
        for (uint i = 0; i < activeValidators.length; i++) {
            if (activeValidators[i] == validatorAddress) {
                activeValidators[i] = activeValidators[activeValidators.length - 1];
                activeValidators.pop();
                break;
            }
        }

        emit ValidatorRemoved(validatorAddress);
    }

    /**
     * @dev Sets the fee recipient address
     * @param newFeeRecipient The new fee recipient
     */
    function setFeeRecipient(address newFeeRecipient) external onlyOwner {
        require(newFeeRecipient != address(0), "Invalid address");
        feeRecipient = newFeeRecipient;
    }

    /**
     * @dev Quorum for a validator set of size n (#795, operator-approved
     * card 1B): exact BFT-style ⌊2n/3⌋+1 with a hard floor of MIN_QUORUM.
     * Truth table: n=2→2, 3→3, 4→3, 5→4, 6→5, 7→5, 8→6. Constants, not
     * owner-tunable — a Safe owner cannot configure below the floor, and
     * changing the policy means a redeploy (the safer failure mode).
     */
    function quorumFor(uint256 n) public pure returns (uint256) {
        uint256 q = (2 * n) / 3 + 1;
        return q > MIN_QUORUM ? q : MIN_QUORUM;
    }

    function pause() external onlyOwner {
        _pause();
    }

    function unpause() external onlyOwner {
        _unpause();
    }

    // Internal functions

    /// @dev EIP-712 struct hash + domain separator for a bridge confirmation.
    /// The domain carries name "CrossChainBridge", version "1", block.chainid
    /// and address(this), so the digest cannot be replayed on another chain
    /// or another deployment of this contract (#1463).
    function _confirmationDigest(uint256 requestId, bytes32 lockTxHash)
        internal
        view
        returns (bytes32)
    {
        bytes32 structHash = keccak256(
            abi.encode(CONFIRMATION_TYPEHASH, requestId, lockTxHash)
        );
        return _hashTypedDataV4(structHash);
    }

    /// @dev EIP-712 struct hash + domain separator for a release
    /// attestation (#3565). Same domain as confirmations; the distinct
    /// BridgeRelease typehash keeps the digest space disjoint, so a
    /// confirmation signature can never be replayed as a release vote.
    function _releaseDigest(uint256 requestId, bytes32 releaseTxHash)
        internal
        view
        returns (bytes32)
    {
        bytes32 structHash = keccak256(
            abi.encode(RELEASE_TYPEHASH, requestId, releaseTxHash)
        );
        return _hashTypedDataV4(structHash);
    }

    /// @dev EIP-712 struct hash + domain separator for a not-released
    /// attestation (#3565) — binds requestId only; the fixed struct type
    /// is the "not released" marker.
    function _notReleasedDigest(uint256 requestId)
        internal
        view
        returns (bytes32)
    {
        bytes32 structHash = keccak256(
            abi.encode(NOT_RELEASED_TYPEHASH, requestId)
        );
        return _hashTypedDataV4(structHash);
    }

    /// @dev `digest` is already the EIP-712 digest -- recover directly, with
    /// no "\x19Ethereum Signed Message" prefix (that prefix belonged to the
    /// pre-#1463 format and is what made the digest chain/contract-agnostic).
    function _verifySignature(
        bytes32 digest,
        bytes memory signature,
        address signer
    ) internal pure returns (bool) {
        return digest.recover(signature) == signer;
    }

    /// @dev Attestation threshold = the request's creation snapshot,
    /// clamped to the current live set (the floor guard keeps that >=
    /// MIN_QUORUM). Shared by all three attestation kinds — confirmations,
    /// release votes and not-released votes all decide against the same
    /// quorum (#3565). Same clamp the pre-#3566 _quorumMet applied.
    function _quorumThreshold(BridgeRequest storage request)
        internal
        view
        returns (uint256)
    {
        uint256 live = activeValidators.length;
        return request.requiredAtCreation < live ? request.requiredAtCreation : live;
    }

    /// @dev Winning tally = the hash with the most votes among CURRENTLY
    /// active validators (#3566). Shared by the confirmation and release
    /// tallies (#3565): only activeValidators are scanned, so a validator
    /// removed after voting stops counting on every hash — removing a
    /// racer unpins the request instead of preserving their vote (gap 3,
    /// #795 semantics, now per-hash). Ties go to the hash whose first vote
    /// sits earliest in activeValidators order (strictly-greater scan, so
    /// the first max encountered wins).
    function _winningVoteHash(
        mapping(address => bool) storage hasVoted,
        mapping(address => bytes32) storage votedHash
    )
        internal
        view
        returns (bytes32 winner, uint256 winnerVotes)
    {
        uint256 live = activeValidators.length;
        bytes32[] memory hashes = new bytes32[](live);
        uint256[] memory tally = new uint256[](live);
        uint256 distinct;
        for (uint256 i = 0; i < live; i++) {
            address validator = activeValidators[i];
            if (!hasVoted[validator]) continue;
            bytes32 h = votedHash[validator];
            uint256 j = 0;
            for (; j < distinct; j++) {
                if (hashes[j] == h) break;
            }
            if (j == distinct) {
                hashes[distinct] = h;
                tally[distinct] = 1;
                distinct++;
            } else {
                tally[j]++;
            }
        }
        for (uint256 i = 0; i < distinct; i++) {
            if (tally[i] > winnerVotes) {
                winner = hashes[i];
                winnerVotes = tally[i];
            }
        }
    }

    /// @dev Winning lockTxHash for the confirmation tally (#3566).
    function _winningLockHash(BridgeRequest storage request)
        internal
        view
        returns (bytes32 winner, uint256 winnerVotes)
    {
        return _winningVoteHash(request.hasConfirmed, request.confirmedHash);
    }

    /// @dev Winning releaseTxHash for the release tally (#3565) — same
    /// per-hash, live-set-only semantics as the confirmation tally.
    function _winningReleaseHash(BridgeRequest storage request)
        internal
        view
        returns (bytes32 winner, uint256 winnerVotes)
    {
        return _winningVoteHash(request.hasReleased, request.releasedHash);
    }

    /// @dev Not-released tally = count of CURRENTLY active validators who
    /// attested the request was never released (#3565). There is no hash to
    /// split on — the attestation binds requestId only — but the same
    /// live-set rule applies: a removed validator's vote stops counting.
    function _notReleasedVotes(BridgeRequest storage request)
        internal
        view
        returns (uint256 votes)
    {
        uint256 live = activeValidators.length;
        for (uint256 i = 0; i < live; i++) {
            if (request.hasNotReleased[activeValidators[i]]) votes++;
        }
    }

    /// @dev Quorum is per-lockTxHash (#3566): met when the winning hash's
    /// active-vote count reaches the threshold. A quorum can never be
    /// assembled across two hashes — the winner is a single tally.
    function _quorumMet(BridgeRequest storage request) internal view returns (bool) {
        (, uint256 votes) = _winningLockHash(request);
        return votes >= _quorumThreshold(request);
    }

    /// @dev Release quorum (#3565): same per-hash rule as confirmations —
    /// the winning releaseTxHash's active-vote count must reach the
    /// threshold; votes can never be assembled across two release hashes.
    function _releaseQuorumMet(BridgeRequest storage request) internal view returns (bool) {
        (, uint256 votes) = _winningReleaseHash(request);
        return votes >= _quorumThreshold(request);
    }

    /// @dev Not-released quorum (#3565): met when the live-set count of
    /// not-released attestations reaches the same threshold.
    function _notReleasedQuorumMet(BridgeRequest storage request) internal view returns (bool) {
        return _notReleasedVotes(request) >= _quorumThreshold(request);
    }

    function _setConfirmed(uint256 requestId, BridgeRequest storage request) internal {
        // Store the WINNING tally's hash — not any individual confirmer's —
        // and publish it so observers can see which lock tx the quorum
        // attested (#3566).
        (bytes32 winner,) = _winningLockHash(request);
        request.lockTxHash = winner;
        request.status = BridgeStatus.CONFIRMED;
        request.confirmedAt = block.timestamp;
        emit BridgeFinalized(requestId, winner);
    }

    /// @dev Release quorum landed (#3565): store the WINNING release tally's
    /// hash in releaseTxHash and flip to COMPLETED. The principal is NOT
    /// touched — it stays locked in the contract backing the minted supply
    /// on the target chain (the old completeBridge's token forward was part
    /// of the unreachable target-side design and is gone with it).
    function _setReleased(uint256 requestId, BridgeRequest storage request) internal {
        (bytes32 winner,) = _winningReleaseHash(request);
        request.releaseTxHash = winner;
        request.status = BridgeStatus.COMPLETED;
        request.completedAt = block.timestamp;
        emit BridgeCompleted(requestId, winner);
    }

    /// @dev Not-released quorum landed (#3565): set the flag that (a) makes
    /// the request permanently un-releasable and (b) unlocks the
    /// CONFIRMED-expiry refund in cancelBridge once the completion timeout
    /// has passed.
    function _setNotReleasedQuorum(uint256 requestId, BridgeRequest storage request) internal {
        request.notReleasedQuorum = true;
        emit BridgeNotReleasedQuorum(requestId);
    }

    function _addChain(
        uint256 chainId,
        ChainType chainType,
        string memory name,
        bool isActive,
        address bridgeContract,
        uint256 avgBlockTime
    ) internal {
        supportedChains[chainId] = ChainConfig({
            chainId: chainId,
            chainType: chainType,
            name: name,
            isActive: isActive,
            bridgeContract: bridgeContract,
            avgBlockTime: avgBlockTime
        });

        supportedChainIds.push(chainId);
        emit ChainSupported(chainId, name, chainType);
    }

    // Emergency functions

    function emergencyWithdraw(address token, uint256 amount) external onlyOwner {
        IERC20(token).safeTransfer(owner(), amount);
    }

    function emergencyPause() external onlyOwner {
        _pause();
    }
}
