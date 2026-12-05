// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "@openzeppelin/contracts/access/Ownable.sol";
import "@openzeppelin/contracts/security/ReentrancyGuard.sol";
import "@openzeppelin/contracts/security/Pausable.sol";
import "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import "./PerformanceVerifier.sol";
import "./AIToken.sol";

/**
 * @title Agent Bounty System
 * @dev Bounty board for AI agent capabilities with verifier-attested scoring
 * @notice Creators post token-backed bounties; submissions are scored by
 * authorized verifiers (owner or authorizedVerifiers, e.g. BountyIntegration).
 * There is NO on-chain ZK-proof verification: ``zkProof`` is an opaque blob
 * recorded for the verifier's off-chain checks (#3645).
 */
contract AgentBounty is Ownable, ReentrancyGuard, Pausable {

    // State variables
    IERC20 public paymentToken;
    PerformanceVerifier public performanceVerifier;

    uint256 public bountyCounter;
    uint256 public submissionCounter;
    uint256 public creationFeePercentage = 50; // 0.5% in basis points
    uint256 public successFeePercentage = 200; // 2% in basis points
    uint256 public disputeFeePercentage = 10; // 0.1% in basis points
    uint256 public platformFeePercentage = 100; // 1% in basis points
    // #3625: a verified winner's payout is held for this challenge period
    // (measured from verification time) so a dispute can still target it.
    uint256 public challengePeriod = 86400; // 24 hours

    /// @dev Recipient of platform fees (creation + success/platform). Kept
    /// separate from ``owner()`` so fee payout never depends on the owner
    /// key remaining non-zero, and so ownership can move to an operational
    /// contract without trapping accrued fees (#3627, same pattern as
    /// AIPowerRental #3070).
    address public feeRecipient;

    // Bounty tiers
    enum BountyTier { BRONZE, SILVER, GOLD, PLATINUM }

    // Bounty status
    enum BountyStatus { CREATED, ACTIVE, SUBMITTED, VERIFIED, COMPLETED, EXPIRED, DISPUTED }

    // Submission status
    enum SubmissionStatus { PENDING, VERIFIED, REJECTED, DISPUTED }

    // Structs
    struct Bounty {
        uint256 bountyId;
        string title;
        string description;
        uint256 rewardAmount;
        address creator;
        BountyTier tier;
        BountyStatus status;
        bytes32 performanceCriteria; // Hash of performance requirements
        uint256 minAccuracy;
        uint256 deadline;
        uint256 creationTime;
        uint256 maxSubmissions;
        uint256 submissionCount;
        address winningSubmission;
        bool requiresZKProof;
        // #3626: success/platform fee rates snapshotted at creation —
        // updateFees must not retroactively change what an
        // already-funded bounty pays its winner.
        uint256 successFeeBps;
        uint256 platformFeeBps;
        mapping(address => bool) authorizedSubmitters;
    }

    struct Submission {
        uint256 submissionId;
        uint256 bountyId;
        address submitter;
        bytes zkProof;
        bytes32 performanceHash;
        uint256 accuracy;
        uint256 responseTime;
        uint256 submissionTime;
        SubmissionStatus status;
        string disputeReason;
        address verifier;
    }

    struct BountyStats {
        uint256 totalBounties;
        uint256 activeBounties;
        uint256 completedBounties;
        uint256 totalValueLocked;
        uint256 averageReward;
        uint256 successRate;
    }

    // Mappings
    // internal: the flattened auto-getter exceeds the ABI encoder stack
    // (>=14 return values) without the optimizer; use getBounty().
    mapping(uint256 => Bounty) internal bounties;
    mapping(uint256 => Submission) public submissions;
    mapping(uint256 => uint256[]) public bountySubmissions;
    mapping(address => uint256[]) public userSubmissions;
    mapping(address => uint256[]) public creatorBounties;
    mapping(BountyTier => uint256) public tierRequirements;
    mapping(uint256 => mapping(address => bool)) public hasSubmitted;
    // #1469: records who filed a dispute so resolveDispute can refund the
    // dispute fee to the disputer rather than to the resolving owner.
    mapping(uint256 => address) public submissionDisputer;
    // #3625: submissionId -> timestamp at which its held payout becomes
    // claimable. Non-zero means a winner payout is pending for that
    // submission and the bounty sits in VERIFIED until claimBountyPayout
    // or a dispute resolves it.
    mapping(uint256 => uint256) public payoutChallengeDeadline;
    // #4220: wall-clock deadlines keep running while the contract is
    // paused, but disputeSubmission/claimBountyPayout are whenNotPaused —
    // a pause longer than the remaining challenge window ended
    // disputability silently and the winner became claimable the moment
    // the contract unpaused. Track cumulative paused time plus a per-
    // payout baseline so the challenge window measures unpaused time.
    uint256 public totalPausedDuration;
    uint256 public pauseStartedAt;
    mapping(uint256 => uint256) public payoutPausedBaseline;
    // #4222: bountyId -> count of submissions still awaiting a verdict.
    // expireBounty must check this in O(1): scanning bountySubmissions
    // made expiry cost grow with every reject-resubmit cycle (the array
    // only ever grows — _freeSubmissionSlot never removes entries), so a
    // few thousand junk submissions pushed expireBounty past the block
    // gas limit and trapped the creator refund.
    mapping(uint256 => uint256) public pendingSubmissionCount;
    // Verifiers allowed to settle submissions: the owner and any address the
    // owner authorizes (e.g. the BountyIntegration contract).
    mapping(address => bool) public authorizedVerifiers;

    // Arrays
    uint256[] public activeBountyIds;
    address[] public authorizedCreators;

    // Running statistics, maintained on every status transition (SC-12).
    //
    // getBountyStats used to derive these by looping over every bounty ever created. That
    // loop grows without bound and eventually exceeds the block gas limit -- and since it
    // is a `view`, another contract calling it on-chain fails with it. Counters make the
    // getter O(1). _setBountyStatus below is the only writer, so they cannot drift from
    // the bounty states they summarise.
    uint256 public activeBountyCount;
    uint256 public completedBountyCount;
    uint256 public trackedBountyValue;

    // Events
    event BountyCreated(
        uint256 indexed bountyId,
        string title,
        uint256 rewardAmount,
        address indexed creator,
        BountyTier tier,
        uint256 deadline
    );

    event BountySubmitted(
        uint256 indexed bountyId,
        uint256 indexed submissionId,
        address indexed submitter,
        bytes32 performanceHash,
        uint256 accuracy
    );

    event BountyVerified(
        uint256 indexed bountyId,
        uint256 indexed submissionId,
        address indexed submitter,
        bool success,
        uint256 rewardAmount
    );

    event BountyCompleted(
        uint256 indexed bountyId,
        address indexed winner,
        uint256 rewardAmount,
        uint256 completionTime
    );

    event BountyExpired(
        uint256 indexed bountyId,
        uint256 refundAmount
    );

    event BountyDisputed(
        uint256 indexed bountyId,
        uint256 indexed submissionId,
        address indexed disputer,
        string reason
    );

    event BountyPayoutPending(
        uint256 indexed bountyId,
        uint256 indexed submissionId,
        uint256 claimableAt
    );

    event PlatformFeeCollected(
        uint256 indexed bountyId,
        uint256 feeAmount,
        address indexed collector
    );

    event VerifierAuthorized(address indexed verifier);
    event VerifierRevoked(address indexed verifier);

    // #3645: admin mutations were silent — indexers could not track
    // creator/verifier/fee/tier/challenge-period/fee-recipient changes.
    event CreatorAuthorized(address indexed creator);
    event CreatorRevoked(address indexed creator);
    event FeesUpdated(uint256 creationFeeBps, uint256 successFeeBps, uint256 platformFeeBps);
    event ChallengePeriodUpdated(uint256 challengePeriod);
    event TierRequirementUpdated(BountyTier indexed tier, uint256 minimumReward);
    event FeeRecipientUpdated(address indexed feeRecipient);

    // #3618: submissions may be made up to `deadline`, but a verifier still
    // needs time to act on them. Without a grace window the creator (or
    // anyone) could expire the bounty one second after the deadline and
    // refund the reward while a qualifying submission sits PENDING.
    uint256 public constant VERIFICATION_GRACE_PERIOD = 1 days;

    // Modifiers
    modifier bountyExists(uint256 _bountyId) {
        require(_bountyId < bountyCounter, "Bounty does not exist");
        _;
    }

    modifier onlyAuthorizedCreator() {
        require(isAuthorizedCreator(msg.sender), "Not authorized to create bounties");
        _;
    }

    modifier validBountyStatus(uint256 _bountyId, BountyStatus _requiredStatus) {
        require(bounties[_bountyId].status == _requiredStatus, "Invalid bounty status");
        _;
    }

    modifier beforeDeadline(uint256 _deadline) {
        require(block.timestamp <= _deadline, "Deadline passed");
        _;
    }

    modifier sufficientBalance(uint256 _amount) {
        require(paymentToken.balanceOf(msg.sender) >= _amount, "Insufficient balance");
        _;
    }

    constructor(address _paymentToken, address _performanceVerifier) {
        // Immutable contract: a zero address from a deploy-script typo cannot be corrected
        // afterwards and silently breaks every reward transfer.
        require(_paymentToken != address(0), "payment token cannot be zero address");
        require(_performanceVerifier != address(0), "performance verifier cannot be zero address");
        paymentToken = IERC20(_paymentToken);
        performanceVerifier = PerformanceVerifier(_performanceVerifier);
        feeRecipient = msg.sender;

        // Set tier requirements (minimum reward amounts)
        tierRequirements[BountyTier.BRONZE] = 100 * 10**18;   // 100 AITBC
        tierRequirements[BountyTier.SILVER] = 500 * 10**18;   // 500 AITBC
        tierRequirements[BountyTier.GOLD] = 1000 * 10**18;   // 1000 AITBC
        tierRequirements[BountyTier.PLATINUM] = 5000 * 10**18; // 5000 AITBC
    }

    /**
     * @dev Creates a new bounty
     * @param _title Bounty title
     * @param _description Detailed description
     * @param _rewardAmount Reward amount in AITBC tokens
     * @param _tier Bounty tier
     * @param _performanceCriteria Hash of performance requirements
     * @param _minAccuracy Minimum accuracy required
     * @param _deadline Bounty deadline
     * @param _maxSubmissions Maximum number of submissions allowed
     * @param _requiresZKProof Whether a non-empty proof blob is required
     *        (recorded only — no on-chain ZK verification exists, #3645)
     */
    function createBounty(
        string memory _title,
        string memory _description,
        uint256 _rewardAmount,
        BountyTier _tier,
        bytes32 _performanceCriteria,
        uint256 _minAccuracy,
        uint256 _deadline,
        uint256 _maxSubmissions,
        bool _requiresZKProof
    ) external
        onlyAuthorizedCreator
        sufficientBalance(_rewardAmount)
        beforeDeadline(_deadline)
        whenNotPaused
        nonReentrant
        returns (uint256)
    {
        require(_rewardAmount >= tierRequirements[_tier], "Reward below tier minimum");
        require(_minAccuracy <= 100, "Invalid accuracy");
        require(_maxSubmissions > 0, "Invalid max submissions");
        require(_deadline > block.timestamp, "Invalid deadline");

        uint256 bountyId = bountyCounter++;

        Bounty storage bounty = bounties[bountyId];
        bounty.bountyId = bountyId;
        bounty.title = _title;
        bounty.description = _description;
        bounty.rewardAmount = _rewardAmount;
        bounty.creator = msg.sender;
        bounty.tier = _tier;
        bounty.status = BountyStatus.CREATED;
        bounty.performanceCriteria = _performanceCriteria;
        bounty.minAccuracy = _minAccuracy;
        bounty.deadline = _deadline;
        bounty.creationTime = block.timestamp;
        bounty.maxSubmissions = _maxSubmissions;
        bounty.submissionCount = 0;
        bounty.requiresZKProof = _requiresZKProof;
        bounty.successFeeBps = successFeePercentage;
        bounty.platformFeeBps = platformFeePercentage;

        // Calculate and collect creation fee
        uint256 creationFee = (_rewardAmount * creationFeePercentage) / 10000;
        uint256 totalRequired = _rewardAmount + creationFee;

        require(paymentToken.balanceOf(msg.sender) >= totalRequired, "Insufficient total amount");

        // Transfer tokens to contract
        require(paymentToken.transferFrom(msg.sender, address(this), totalRequired), "Transfer failed");

        // Transfer creation fee to the fee recipient
        if (creationFee > 0) {
            require(paymentToken.transfer(feeRecipient, creationFee), "Fee transfer failed");
            emit PlatformFeeCollected(bountyId, creationFee, feeRecipient);
        }

        // Update tracking arrays
        activeBountyIds.push(bountyId);
        creatorBounties[msg.sender].push(bountyId);

        // Activate bounty
        _setBountyStatus(bounty, BountyStatus.ACTIVE);

        emit BountyCreated(bountyId, _title, _rewardAmount, msg.sender, _tier, _deadline);

        return bountyId;
    }

    /**
     * @dev Submits a solution to a bounty
     * @param _bountyId Bounty ID
     * @param _zkProof Opaque proof blob recorded for the verifier — never
     *        verified on-chain (#3645; requiresZKProof only forces it non-empty)
     * @param _performanceHash Hash of performance metrics
     * @param _accuracy Achieved accuracy
     * @param _responseTime Response time in milliseconds
     */
    function submitBountySolution(
        uint256 _bountyId,
        bytes memory _zkProof,
        bytes32 _performanceHash,
        uint256 _accuracy,
        uint256 _responseTime
    ) external
        bountyExists(_bountyId)
        validBountyStatus(_bountyId, BountyStatus.ACTIVE)
        beforeDeadline(bounties[_bountyId].deadline)
        whenNotPaused
        nonReentrant
        returns (uint256)
    {
        Bounty storage bounty = bounties[_bountyId];

        require(!hasSubmitted[_bountyId][msg.sender], "Already submitted");
        require(bounty.submissionCount < bounty.maxSubmissions, "Max submissions reached");

        if (bounty.requiresZKProof) {
            require(_zkProof.length > 0, "ZK-proof required");
        }

        // Global counter: a per-bounty count would collide in the shared
        // `submissions` mapping (submission 0 of bounty 1 overwrote bounty 0's).
        uint256 submissionId = submissionCounter++;

        Submission storage submission = submissions[submissionId];
        submission.submissionId = submissionId;
        submission.bountyId = _bountyId;
        submission.submitter = msg.sender;
        submission.zkProof = _zkProof;
        submission.performanceHash = _performanceHash;
        submission.accuracy = _accuracy;
        submission.responseTime = _responseTime;
        submission.submissionTime = block.timestamp;
        submission.status = SubmissionStatus.PENDING;

        // Update tracking
        bounty.submissionCount++;
        pendingSubmissionCount[_bountyId]++;
        hasSubmitted[_bountyId][msg.sender] = true;
        bountySubmissions[_bountyId].push(submissionId);
        userSubmissions[msg.sender].push(submissionId);

        // No auto-verify on non-empty zkProof: the proof path runs through
        // the same authorized-verifier check as everything else — the stub
        // performance verifier auto-accepted any bytes, so auto-verify paid
        // rewards on self-submitted junk (#1099 residual).
        emit BountySubmitted(_bountyId, submissionId, msg.sender, _performanceHash, _accuracy);

        return submissionId;
    }

    /**
     * @dev Manually verifies a submission (oracle or automated)
     * @param _bountyId Bounty ID
     * @param _submissionId Submission ID
     * @param _verified Whether the submission is verified
     * @param _verifier Address of the verifier
     */
    function verifySubmission(
        uint256 _bountyId,
        uint256 _submissionId,
        bool _verified,
        address _verifier
    ) external
        bountyExists(_bountyId)
        whenNotPaused
        nonReentrant
    {
        Bounty storage bounty = bounties[_bountyId];
        // #3645: without an existence check a phantom id reads as a blank
        // Submission — status PENDING(0), bountyId 0, accuracy 0 — which
        // passes every gate below and gets marked VERIFIED.
        require(_submissionId < submissionCounter, "Submission does not exist");
        Submission storage submission = submissions[_submissionId];

        require(msg.sender == owner() || authorizedVerifiers[msg.sender], "Not an authorized verifier");
        require(
            msg.sender != submission.submitter && msg.sender != bounty.creator,
            "Submitter or creator cannot verify"
        );
        require(submission.status == SubmissionStatus.PENDING, "Submission not pending");
        require(submission.bountyId == _bountyId, "Submission bounty mismatch");

        // #4222: this is the only PENDING -> terminal transition, so the
        // per-bounty pending count stays exact for expireBounty's O(1) check.
        pendingSubmissionCount[_bountyId]--;
        submission.status = _verified ? SubmissionStatus.VERIFIED : SubmissionStatus.REJECTED;
        _verifier; // kept for ABI compatibility; the recorded verifier is the caller
        submission.verifier = msg.sender;

        if (!_verified) {
            // #3620: a rejected submission must not burn its slot forever —
            // otherwise a sybil set fills maxSubmissions with junk and locks
            // every honest rival out. Free the count and let the submitter
            // resubmit.
            _freeSubmissionSlot(bounty, submission);
        }

        if (_verified) {
            // Check if this meets the bounty requirements. #3625: the
            // payout is not sent here — it is held for challengePeriod
            // from verification time so disputeSubmission can still
            // target a real payout (previously only non-paying
            // sub-threshold verifications were disputable, so a dispute
            // could never change what the winner receives).
            if (submission.accuracy >= bounty.minAccuracy) {
                // Same gate _completeBounty enforced: verifying a winning
                // submission on a bounty that is not open (DISPUTED,
                // VERIFIED-pending, COMPLETED, ...) reverts rather than
                // stranding the submission VERIFIED with no payout path.
                require(
                    bounty.status == BountyStatus.ACTIVE || bounty.status == BountyStatus.SUBMITTED,
                    "Bounty not completable"
                );
                payoutChallengeDeadline[_submissionId] = block.timestamp + challengePeriod;
                payoutPausedBaseline[_submissionId] = _pausedSeconds();
                _setBountyStatus(bounty, BountyStatus.VERIFIED);
                emit BountyPayoutPending(_bountyId, _submissionId, payoutChallengeDeadline[_submissionId]);
            }
        }

        emit BountyVerified(_bountyId, _submissionId, submission.submitter, _verified, bounty.rewardAmount);
    }

    /**
     * @dev #4222: rejects a PENDING submission that has outlived its
     * verdict window, and — unlike verifySubmission — is NOT gated by
     * whenNotPaused. pause() freezes verifySubmission, so a single
     * unjudged submission used to trap expireBounty (and therefore the
     * creator refund) for the whole pause, contradicting the documented
     * "a pause can never trap creator refunds". This path moves no value
     * (reject never pays), so running it under pause is safe; the
     * staleness bound keeps it from pre-empting a verdict the verifier
     * could still legitimately give.
     * @param _bountyId Bounty ID
     * @param _submissionId Submission ID
     */
    function rejectStalePendingSubmission(
        uint256 _bountyId,
        uint256 _submissionId
    ) external
        bountyExists(_bountyId)
        nonReentrant
    {
        Bounty storage bounty = bounties[_bountyId];
        require(_submissionId < submissionCounter, "Submission does not exist");
        Submission storage submission = submissions[_submissionId];

        require(msg.sender == owner() || authorizedVerifiers[msg.sender], "Not an authorized verifier");
        require(
            msg.sender != submission.submitter && msg.sender != bounty.creator,
            "Submitter or creator cannot verify"
        );
        require(submission.status == SubmissionStatus.PENDING, "Submission not pending");
        require(submission.bountyId == _bountyId, "Submission bounty mismatch");
        require(
            block.timestamp > bounty.deadline + VERIFICATION_GRACE_PERIOD,
            "Submission verdict window still open"
        );

        pendingSubmissionCount[_bountyId]--;
        submission.status = SubmissionStatus.REJECTED;
        submission.verifier = msg.sender;
        _freeSubmissionSlot(bounty, submission);

        emit BountyVerified(_bountyId, _submissionId, submission.submitter, false, bounty.rewardAmount);
    }

    /**
     * @dev Disputes a submission
     * @param _bountyId Bounty ID
     * @param _submissionId Submission ID
     * @param _reason Reason for dispute
     */
    function disputeSubmission(
        uint256 _bountyId,
        uint256 _submissionId,
        string memory _reason
    ) external
        bountyExists(_bountyId)
        whenNotPaused
        nonReentrant
    {
        Bounty storage bounty = bounties[_bountyId];
        Submission storage submission = submissions[_submissionId];

        // #3617: bind the submission to THIS bounty. Without it a verified
        // submission from bounty A could be disputed against bounty B — the
        // participant gate then passes on submission.submitter while the
        // dispute fee and the frozen escrow are bounty B's.
        require(_submissionId < submissionCounter, "Submission does not exist");
        require(submission.bountyId == _bountyId, "Submission bounty mismatch");

        require(submission.status == SubmissionStatus.VERIFIED, "Can only dispute verified submissions");

        // #1469: only bounty participants may dispute — the permissionless
        // version let any address freeze a verified payout for the price of
        // the dispute fee. Mirrors PaymentProcessor.initiateDispute, which
        // likewise restricts disputes to the payment's two parties.
        require(
            msg.sender == bounty.creator || msg.sender == submission.submitter,
            "Only bounty participants can dispute"
        );
        // #3625: two disputable shapes. A submission holding a pending
        // payout (bounty VERIFIED) is disputable until its challenge
        // deadline; a verified sub-threshold submission on an still-open
        // bounty keeps the legacy 24 h window from submission time.
        uint256 challengeDeadline = payoutChallengeDeadline[_submissionId];
        if (challengeDeadline != 0) {
            require(bounty.status == BountyStatus.VERIFIED, "Bounty not disputable");
            require(block.timestamp <= _effectiveChallengeDeadline(_submissionId), "Challenge period over");
        } else {
            require(bounty.status == BountyStatus.ACTIVE, "Bounty not disputable");
            require(block.timestamp - submission.submissionTime <= 86400, "Dispute window expired"); // 24 hours
        }

        submission.status = SubmissionStatus.DISPUTED;
        submission.disputeReason = _reason;
        submissionDisputer[_submissionId] = msg.sender;
        _setBountyStatus(bounty, BountyStatus.DISPUTED);

        // Collect dispute fee
        uint256 disputeFee = (bounty.rewardAmount * disputeFeePercentage) / 10000;
        if (disputeFee > 0) {
            require(paymentToken.transferFrom(msg.sender, address(this), disputeFee), "Dispute fee transfer failed");
        }

        emit BountyDisputed(_bountyId, _submissionId, msg.sender, _reason);
    }

    /**
     * @dev Resolves a dispute
     * @param _bountyId Bounty ID
     * @param _submissionId Submission ID
     * @param _upholdDispute Whether to uphold the dispute
     */
    function resolveDispute(
        uint256 _bountyId,
        uint256 _submissionId,
        bool _upholdDispute
    ) external onlyOwner bountyExists(_bountyId) nonReentrant {
        Bounty storage bounty = bounties[_bountyId];
        Submission storage submission = submissions[_submissionId];

        // #3617: same binding as disputeSubmission — a resolution must act on
        // a submission that actually belongs to this bounty.
        require(_submissionId < submissionCounter, "Submission does not exist");
        require(submission.bountyId == _bountyId, "Submission bounty mismatch");

        require(bounty.status == BountyStatus.DISPUTED, "No dispute to resolve");
        require(submission.status == SubmissionStatus.DISPUTED, "Submission not disputed");

        if (_upholdDispute) {
            // Reject the submission — any held payout for it is forfeit.
            submission.status = SubmissionStatus.REJECTED;
            _freeSubmissionSlot(bounty, submission);
            delete payoutChallengeDeadline[_submissionId];
            delete payoutPausedBaseline[_submissionId];
            _setBountyStatus(bounty, BountyStatus.ACTIVE);

            // Return dispute fee to the recorded disputer — the owner who
            // resolves the dispute is not necessarily the one who paid it
            // (#1469).
            address disputer = submissionDisputer[_submissionId];
            require(disputer != address(0), "No disputer recorded");
            uint256 disputeFee = (bounty.rewardAmount * disputeFeePercentage) / 10000;
            if (disputeFee > 0) {
                require(paymentToken.transfer(disputer, disputeFee), "Dispute fee return failed");
            }
        } else {
            // Reject the dispute: the submission stands. #3625: a
            // submission that meets minAccuracy gets the same
            // challenge-period hold as a fresh verification — a rejected
            // dispute re-arms the payout instead of paying instantly.
            // Sub-threshold verifications restore ACTIVE as before.
            submission.status = SubmissionStatus.VERIFIED;
            // #3624: a rejected dispute still consumed the fee — pay it to
            // the treasury/fee recipient like PaymentProcessor.resolveDispute
            // (#1103) instead of stranding it in the contract forever.
            uint256 disputeFee = (bounty.rewardAmount * disputeFeePercentage) / 10000;
            if (disputeFee > 0) {
                require(paymentToken.transfer(feeRecipient, disputeFee), "Dispute fee payout failed");
            }
            if (payoutChallengeDeadline[_submissionId] != 0) {
                // Pending payout survives — claimable at its original
                // deadline, not restarted by the dispute round.
                _setBountyStatus(bounty, BountyStatus.VERIFIED);
            } else if (submission.accuracy >= bounty.minAccuracy) {
                payoutChallengeDeadline[_submissionId] = block.timestamp + challengePeriod;
                payoutPausedBaseline[_submissionId] = _pausedSeconds();
                _setBountyStatus(bounty, BountyStatus.VERIFIED);
                emit BountyPayoutPending(_bountyId, _submissionId, payoutChallengeDeadline[_submissionId]);
            } else {
                _setBountyStatus(bounty, BountyStatus.ACTIVE);
            }
        }
    }

    /**
     * @dev Pays out a verified winner once its challenge period has ended.
     * Permissionless: anyone may trigger the payout after the deadline so
     * a winner cannot be frozen by an unclaimed balance.
     * @param _bountyId Bounty ID
     * @param _submissionId Submission ID holding the pending payout
     */
    function claimBountyPayout(uint256 _bountyId, uint256 _submissionId) external
        bountyExists(_bountyId)
        whenNotPaused
        nonReentrant
    {
        Bounty storage bounty = bounties[_bountyId];
        Submission storage submission = submissions[_submissionId];

        require(_submissionId < submissionCounter, "Submission does not exist");
        require(submission.bountyId == _bountyId, "Submission bounty mismatch");
        require(bounty.status == BountyStatus.VERIFIED, "No payout pending");
        require(submission.status == SubmissionStatus.VERIFIED, "Submission not verified");

        uint256 claimableAt = _effectiveChallengeDeadline(_submissionId);
        require(claimableAt != 0, "No payout pending");
        require(block.timestamp >= claimableAt, "Challenge period not over");

        delete payoutChallengeDeadline[_submissionId];
        delete payoutPausedBaseline[_submissionId];
        _completeBounty(_bountyId, _submissionId);
    }

    /**
     * @dev Expires a bounty and returns funds to creator
     * @param _bountyId Bounty ID
     */
    function expireBounty(uint256 _bountyId) external bountyExists(_bountyId) nonReentrant {
        Bounty storage bounty = bounties[_bountyId];

        require(bounty.status == BountyStatus.ACTIVE, "Bounty not active");
        require(
            block.timestamp > bounty.deadline + VERIFICATION_GRACE_PERIOD,
            "Verification grace not passed"
        );

        // #3618: never expire while a submission is still awaiting a verdict —
        // expiry refunds the creator and strands the pending entry forever.
        // A verifier can always reject the pending submission to unblock.
        // #4222: O(1) counter check — the bountySubmissions array only
        // grows (rejected submitters resubmit), so scanning it let a few
        // thousand junk entries push this call past the block gas limit.
        require(pendingSubmissionCount[_bountyId] == 0, "Pending submissions exist");

        _setBountyStatus(bounty, BountyStatus.EXPIRED);

        // Return funds to creator
        uint256 refundAmount = bounty.rewardAmount;
        require(paymentToken.transfer(bounty.creator, refundAmount), "Refund transfer failed");

        // Remove from active bounties
        _removeFromActiveBounties(_bountyId);

        emit BountyExpired(_bountyId, refundAmount);
    }

    /**
     * @dev Authorizes a creator to create bounties
     * @param _creator Address to authorize
     */
    function authorizeCreator(address _creator) external onlyOwner {
        require(_creator != address(0), "Invalid address");
        require(!isAuthorizedCreator(_creator), "Already authorized");

        authorizedCreators.push(_creator);
        bounties[0].authorizedSubmitters[_creator] = true; // Use bounty 0 as storage
        emit CreatorAuthorized(_creator);
    }

    /**
     * @dev Revokes creator authorization
     * @param _creator Address to revoke
     */
    function revokeCreator(address _creator) external onlyOwner {
        require(isAuthorizedCreator(_creator), "Not authorized");

        bounties[0].authorizedSubmitters[_creator] = false; // Use bounty 0 as storage

        // Remove from array
        for (uint256 i = 0; i < authorizedCreators.length; i++) {
            if (authorizedCreators[i] == _creator) {
                authorizedCreators[i] = authorizedCreators[authorizedCreators.length - 1];
                authorizedCreators.pop();
                break;
            }
        }
        emit CreatorRevoked(_creator);
    }

    /**
     * @dev Authorizes an address to verify submissions
     * @param _verifier Address to authorize (EOA oracle or a contract like BountyIntegration)
     */
    function authorizeVerifier(address _verifier) external onlyOwner {
        require(_verifier != address(0), "Invalid address");
        require(!authorizedVerifiers[_verifier], "Already authorized");
        authorizedVerifiers[_verifier] = true;
        emit VerifierAuthorized(_verifier);
    }

    /**
     * @dev Revokes a verifier's authorization
     * @param _verifier Address to revoke
     */
    function revokeVerifier(address _verifier) external onlyOwner {
        require(authorizedVerifiers[_verifier], "Not authorized");
        authorizedVerifiers[_verifier] = false;
        emit VerifierRevoked(_verifier);
    }

    /**
     * @dev Updates fee percentages
     * @param _creationFee New creation fee percentage
     * @param _successFee New success fee percentage
     * @param _platformFee New platform fee percentage
     */
    function updateFees(
        uint256 _creationFee,
        uint256 _successFee,
        uint256 _platformFee
    ) external onlyOwner {
        require(_creationFee <= 500, "Creation fee too high"); // Max 5%
        require(_successFee <= 500, "Success fee too high"); // Max 5%
        require(_platformFee <= 500, "Platform fee too high"); // Max 5%

        creationFeePercentage = _creationFee;
        successFeePercentage = _successFee;
        platformFeePercentage = _platformFee;
        emit FeesUpdated(_creationFee, _successFee, _platformFee);
    }

    /**
     * @dev Sets the winner-payout challenge period (#3625). Bounded so a
     * misconfiguration cannot freeze payouts indefinitely or make the
     * window meaningless.
     * @param _challengePeriod New challenge period in seconds
     */
    function setChallengePeriod(uint256 _challengePeriod) external onlyOwner {
        require(_challengePeriod >= 1 hours && _challengePeriod <= 30 days, "Invalid challenge period");
        challengePeriod = _challengePeriod;
        emit ChallengePeriodUpdated(_challengePeriod);
    }

    /**
     * @dev Updates tier requirements
     * @param _tier Bounty tier
     * @param _minimumReward New minimum reward
     */
    function updateTierRequirement(BountyTier _tier, uint256 _minimumReward) external onlyOwner {
        tierRequirements[_tier] = _minimumReward;
        emit TierRequirementUpdated(_tier, _minimumReward);
    }

    // View functions

    /**
     * @dev Gets bounty details
     * @param _bountyId Bounty ID
     */
    function getBounty(uint256 _bountyId) external view bountyExists(_bountyId) returns (
        string memory title,
        string memory description,
        uint256 rewardAmount,
        address creator,
        BountyTier tier,
        BountyStatus status,
        bytes32 performanceCriteria,
        uint256 minAccuracy,
        uint256 deadline,
        uint256 creationTime,
        uint256 maxSubmissions,
        uint256 submissionCount,
        bool requiresZKProof
    ) {
        Bounty storage bounty = bounties[_bountyId];
        return (
            bounty.title,
            bounty.description,
            bounty.rewardAmount,
            bounty.creator,
            bounty.tier,
            bounty.status,
            bounty.performanceCriteria,
            bounty.minAccuracy,
            bounty.deadline,
            bounty.creationTime,
            bounty.maxSubmissions,
            bounty.submissionCount,
            bounty.requiresZKProof
        );
    }

    /**
     * @dev Gets submission details
     * @param _submissionId Submission ID
     */
    function getSubmission(uint256 _submissionId) external view returns (
        uint256 bountyId,
        address submitter,
        bytes32 performanceHash,
        uint256 accuracy,
        uint256 responseTime,
        uint256 submissionTime,
        SubmissionStatus status,
        address verifier
    ) {
        Submission storage submission = submissions[_submissionId];
        return (
            submission.bountyId,
            submission.submitter,
            submission.performanceHash,
            submission.accuracy,
            submission.responseTime,
            submission.submissionTime,
            submission.status,
            submission.verifier
        );
    }

    /**
     * @dev Gets all submissions for a bounty
     * @param _bountyId Bounty ID
     */
    function getBountySubmissions(uint256 _bountyId) external view bountyExists(_bountyId) returns (uint256[] memory) {
        return bountySubmissions[_bountyId];
    }

    /**
     * @dev Gets all bounties created by a user
     * @param _creator Creator address
     */
    function getCreatorBounties(address _creator) external view returns (uint256[] memory) {
        return creatorBounties[_creator];
    }

    /**
     * @dev Gets all submissions by a user
     * @param _submitter Submitter address
     */
    function getUserSubmissions(address _submitter) external view returns (uint256[] memory) {
        return userSubmissions[_submitter];
    }

    /**
     * @dev Gets the winning submitter's address for a completed bounty
     * (#3645). ``Bounty.winningSubmission`` stores the winner ADDRESS
     * (despite the name) and was write-only before this getter.
     * @param _bountyId Bounty ID
     * @return Winner address, or address(0) while no winner is recorded
     */
    function getBountyWinner(uint256 _bountyId) external view bountyExists(_bountyId) returns (address) {
        return bounties[_bountyId].winningSubmission;
    }

    /**
     * @dev Gets all active bounty IDs
     */
    function getActiveBounties() external view returns (uint256[] memory) {
        return activeBountyIds;
    }

    /**
     * @dev Transitions a bounty's status, keeping the running statistics in step.
     *
     * The single writer for activeBountyCount, completedBountyCount and
     * trackedBountyValue. Every status change must go through here, or the counters and
     * the bounty states they summarise drift apart.
     */
    function _setBountyStatus(Bounty storage _bounty, BountyStatus _newStatus) internal {
        BountyStatus previous = _bounty.status;
        if (previous == _newStatus) {
            return;
        }

        // trackedBountyValue is the escrowed TVL: the reward stays in the
        // contract while the bounty is open (ACTIVE/SUBMITTED/VERIFIED —
        // a VERIFIED bounty still holds the pending payout) or frozen in
        // DISPUTED. COMPLETED paid the winner out and EXPIRED refunded the
        // creator, so neither contributes (#3645: it used to count
        // COMPLETED, i.e. money that already left).
        if (_isEscrowedStatus(previous)) {
            trackedBountyValue -= _bounty.rewardAmount;
        }
        if (_isEscrowedStatus(_newStatus)) {
            trackedBountyValue += _bounty.rewardAmount;
        }

        _bounty.status = _newStatus;

        // Withdraw/re-apply the open-bounty counters under their own rules.
        if (previous == BountyStatus.ACTIVE) {
            activeBountyCount--;
        } else if (previous == BountyStatus.COMPLETED) {
            completedBountyCount--;
        }
        if (_newStatus == BountyStatus.ACTIVE) {
            activeBountyCount++;
        } else if (_newStatus == BountyStatus.COMPLETED) {
            completedBountyCount++;
        }
    }

    /// @dev Statuses whose rewardAmount is still escrowed in this contract.
    function _isEscrowedStatus(BountyStatus _status) internal pure returns (bool) {
        return _status == BountyStatus.ACTIVE
            || _status == BountyStatus.SUBMITTED
            || _status == BountyStatus.VERIFIED
            || _status == BountyStatus.DISPUTED;
    }

    /**
     * @dev Gets bounty statistics
     *
     * O(1): reads the counters maintained by _setBountyStatus rather than scanning every
     * bounty ever created.
     */
    function getBountyStats() external view returns (BountyStats memory) {
        uint256 avgReward = bountyCounter > 0 ? trackedBountyValue / bountyCounter : 0;
        uint256 successRate = bountyCounter > 0 ? (completedBountyCount * 100) / bountyCounter : 0;

        return BountyStats({
            totalBounties: bountyCounter,
            activeBounties: activeBountyCount,
            completedBounties: completedBountyCount,
            totalValueLocked: trackedBountyValue,
            averageReward: avgReward,
            successRate: successRate
        });
    }

    /**
     * @dev Checks if an address is authorized to create bounties
     * @param _creator Address to check
     */
    function isAuthorizedCreator(address _creator) public view returns (bool) {
        return bounties[0].authorizedSubmitters[_creator]; // Use bounty 0 as storage
    }

    // Internal functions

    function _completeBounty(uint256 _bountyId, uint256 _submissionId) internal {
        Bounty storage bounty = bounties[_bountyId];
        Submission storage submission = submissions[_submissionId];

        // VERIFIED: a pending payout claimed via claimBountyPayout (#3625).
        require(
            bounty.status == BountyStatus.ACTIVE || bounty.status == BountyStatus.SUBMITTED || bounty.status == BountyStatus.VERIFIED,
            "Bounty not active"
        );

        _setBountyStatus(bounty, BountyStatus.COMPLETED);
        bounty.winningSubmission = submission.submitter;

        // Calculate fees — the bounty-local snapshot, not the live
        // globals, so an owner fee change cannot retroactively shrink an
        // already-funded payout (#3626).
        uint256 successFee = (bounty.rewardAmount * bounty.successFeeBps) / 10000;
        uint256 platformFee = (bounty.rewardAmount * bounty.platformFeeBps) / 10000;
        uint256 totalFees = successFee + platformFee;
        uint256 winnerReward = bounty.rewardAmount - totalFees;

        // Transfer reward to winner
        if (winnerReward > 0) {
            require(paymentToken.transfer(submission.submitter, winnerReward), "Reward transfer failed");
        }

        // Transfer fees to the fee recipient
        if (totalFees > 0) {
            require(paymentToken.transfer(feeRecipient, totalFees), "Fee transfer failed");
            emit PlatformFeeCollected(_bountyId, totalFees, feeRecipient);
        }

        // Remove from active bounties
        _removeFromActiveBounties(_bountyId);

        emit BountyCompleted(_bountyId, submission.submitter, winnerReward, block.timestamp);
    }

    /**
     * @dev Frees a submission's slot when it is rejected (#3620).
     *
     * ``submissionCount`` gates ``submitBountySolution`` and
     * ``hasSubmitted`` blocks the same submitter — both were permanent, so
     * rejected submissions (verifier reject or upheld dispute) burned slots
     * forever and a sybil set could fill ``maxSubmissions`` and lock every
     * rival out. The status machine makes each submission rejectable at
     * most once, so the decrement cannot underflow.
     */
    function _freeSubmissionSlot(Bounty storage _bounty, Submission storage _submission) internal {
        _bounty.submissionCount--;
        hasSubmitted[_bounty.bountyId][_submission.submitter] = false;
    }

    function _removeFromActiveBounties(uint256 _bountyId) internal {
        for (uint256 i = 0; i < activeBountyIds.length; i++) {
            if (activeBountyIds[i] == _bountyId) {
                activeBountyIds[i] = activeBountyIds[activeBountyIds.length - 1];
                activeBountyIds.pop();
                break;
            }
        }
    }

    /**
     * @dev Emergency pause function. Gates new bounties, submissions,
     * verifications and disputes; expireBounty and resolveDispute stay open
     * so a pause can never trap creator refunds or in-flight dispute escrow.
     */
    function pause() external onlyOwner {
        _pause();
    }

    /// @dev Wall-clock seconds the contract has spent paused, including a
    ///      pause in progress right now (#4220).
    function _pausedSeconds() internal view returns (uint256) {
        return totalPausedDuration + (paused() ? block.timestamp - pauseStartedAt : 0);
    }

    /// @dev The stored deadline is wall-clock (arm time + challengePeriod);
    ///      this adds the paused time accrued AFTER the payout was armed —
    ///      the baseline pins _pausedSeconds() at arm time so pauses that
    ///      predate the payout (or overlap its arming inside a pause, via
    ///      the unpaused resolveDispute path) do not extend it.
    function _effectiveChallengeDeadline(uint256 _submissionId) internal view returns (uint256) {
        uint256 deadline = payoutChallengeDeadline[_submissionId];
        if (deadline == 0) return 0;
        return deadline + (_pausedSeconds() - payoutPausedBaseline[_submissionId]);
    }

    function _pause() internal override {
        pauseStartedAt = block.timestamp;
        super._pause();
    }

    function _unpause() internal override {
        if (pauseStartedAt != 0) {
            totalPausedDuration += block.timestamp - pauseStartedAt;
            pauseStartedAt = 0;
        }
        super._unpause();
    }

    /**
     * @dev Unpause function
     */
    function unpause() external onlyOwner {
        _unpause();
    }

    /**
     * @dev Ownership renunciation is disabled (#3627). ``renounceOwnership``
     * is a supported OZ end state, but here every fee used to pay
     * ``owner()`` — after renouncement a zero ``owner()`` makes every
     * fee-bearing ``createBounty``/``_completeBounty`` revert on the
     * ERC-20 zero-address transfer and DISPUTED escrow can never resolve
     * (``resolveDispute``/``expireBounty`` stay onlyOwner-gated). Transfer
     * ownership deliberately instead; it is visible on-chain.
     */
    function renounceOwnership() public view override onlyOwner {
        revert("AgentBounty: renounceOwnership disabled; transfer ownership instead");
    }

    /**
     * @dev Sets the platform-fee recipient. Separate from owner() so fee
     * payout never depends on the owner key remaining non-zero (#3627).
     * @param _feeRecipient New fee recipient (non-zero)
     */
    function setFeeRecipient(address _feeRecipient) external onlyOwner {
        require(_feeRecipient != address(0), "Fee recipient cannot be zero address");
        feeRecipient = _feeRecipient;
        emit FeeRecipientUpdated(_feeRecipient);
    }
}
