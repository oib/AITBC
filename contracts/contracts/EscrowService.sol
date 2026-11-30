// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "@openzeppelin/contracts/access/Ownable.sol";
import "@openzeppelin/contracts/security/ReentrancyGuard.sol";
import "@openzeppelin/contracts/security/Pausable.sol";
import "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import "./AIPowerRental.sol";
import "./PaymentProcessor.sol";
import "./IEnergyPricing.sol";

/**
 * @title Escrow Service
 * @dev Advanced escrow service with multi-signature, time-locks, and conditional releases
 * @notice Secure payment holding with automated release conditions and dispute protection
 */
contract EscrowService is Ownable, ReentrancyGuard, Pausable {

    // State variables
    IERC20 public paymentToken;
    AIPowerRental public aiPowerRental;
    PaymentProcessor public paymentProcessor;
    IEnergyPricing public energyPricing;

    uint256 public escrowCounter;
    uint256 public minEscrowAmount = 1e15; // 0.001 AITBC minimum
    uint256 public maxEscrowAmount = 1e22; // 10,000 AITBC maximum
    uint256 public minTimeLock = 300; // 5 minutes minimum
    uint256 public maxTimeLock = 86400 * 30; // 30 days maximum
    uint256 public defaultReleaseDelay = 3600; // 1 hour default
    uint256 public emergencyReleaseDelay = 86400; // 24 hours for emergency
    uint256 public platformFeePercentage = 50; // 0.5% in basis points
    uint256 public constant BASIS_POINTS = 10000; // 100% in basis points

    /// @dev Bounds for the caller-supplied ``settlementUnitScale`` on
    /// createComputeEscrow (#3509). The scale denominates the energy floor in
    /// payment-token atomic units: below the token's atomic-per-token scale
    /// (1e18 for AITBC) the floor collapses and a dust escrow is recorded as
    /// a protected compute escrow; the ceiling mirrors DynamicPricing's
    /// MAX_SETTLEMENT_UNIT_SCALE. Same bounds as AIPowerRental (#3070 HIGH-2).
    uint256 public constant MIN_SETTLEMENT_UNIT_SCALE = 1e18;
    uint256 public constant MAX_SETTLEMENT_UNIT_SCALE = 1e36;

    // Multi-oracle verification state variables
    uint256 public oracleVerificationThreshold = 2; // Minimum oracles required
    uint256 public constant MAX_ORACLE_PANEL = 10; // Panel size cap (#3508)
    uint256 public oracleVerificationDelay = 1 hours; // Delay after verification before release

    // Emergency release voting threshold state variables
    uint256 public emergencyReleaseVotingThreshold = 66; // 66% approval threshold (percent — setter bounds 51..100)
    uint256 public emergencyReleaseQuorum = 3; // Minimum arbiters required to vote
    uint256 public emergencyReleaseTimelock = 1 hours; // Time lock after approval before execution

    /// @dev #3510: buyer self-cancellation of a ProtectedCompute escrow is
    /// bounded to this window after funding. Later refunds are pro-rated —
    /// the provider keeps the elapsed share of principal and the platform
    /// keeps the elapsed share of the fee — so a buyer cannot claw back 100%
    /// of principal+fee one second before the rental window ends.
    uint256 public constant COMPUTE_CANCELLATION_WINDOW = 15 minutes;

    /// @dev A freeze is a brake, not a lock (#3520): after this window the
    /// frozen escrow's release/refund paths reopen so a quiet arbiter or
    /// owner key cannot strand funds forever.
    uint256 public constant FREEZE_TIMEOUT = 30 days;

    // Structs
    struct EscrowAccount {
        uint256 escrowId;
        address depositor;
        address beneficiary;
        address arbiter;
        uint256 amount;
        uint256 platformFee;
        uint256 releaseTime;
        uint256 creationTime;
        bool isReleased;
        bool isRefunded;
        bool isFrozen;
        uint256 frozenAt;
        EscrowType escrowType;
        ReleaseCondition releaseCondition;
        bytes32 conditionHash;
        uint256 requiredSignatures;
        uint256 currentSignatures;
        mapping(address => bool) hasSigned;
    }

    struct ConditionalRelease {
        uint256 escrowId;
        bytes32 condition;
        bool conditionMet;
        address oracle;
        uint256 verificationTime;
        string conditionData;
        uint256 confidence;
        // Multi-oracle verification fields (without nested mappings)
        address[] assignedOracles;
        uint256 verificationCount;
        uint256 requiredVerifications;
        uint256 finalVerificationTime;
    }

    // Separate mappings for multi-oracle verification (to avoid nested mappings in struct)
    mapping(uint256 => mapping(address => bool)) public oracleHasVerified;
    mapping(uint256 => mapping(address => bool)) public oracleVerdict;

    struct MultiSigRelease {
        uint256 escrowId;
        address[] requiredSigners;
        uint256 signaturesRequired;
        mapping(address => bool) hasSigned;
        uint256 currentSignatures;
        uint256 deadline;
        bool isExecuted;
    }

    struct TimeLockRelease {
        uint256 escrowId;
        uint256 lockStartTime;
        uint256 lockDuration;
        uint256 releaseWindow;
        bool canEarlyRelease;
        uint256 earlyReleaseFee;
        bool isReleased;
    }

    struct EmergencyRelease {
        uint256 escrowId;
        address initiator;
        string reason;
        uint256 requestTime;
        uint256 votingDeadline;
        uint256 votesFor;
        uint256 votesAgainst;
        uint256 totalVotes;
        bool isApproved;
        bool isExecuted;
        uint256 approvalTime; // Timestamp when approval was achieved
    }

    struct ComputeEscrowTerms {
        string resourceId;
        string modelId;
        uint256 gpuCount;
        uint256 duration;
        uint256 settlementUnitScale;
        uint256 tbpWatts;
        uint256 eurPerKwh;
        uint256 aitPerEur;
        uint256 rateVersion;
        uint256 rateObservedAt;
        uint256 rateSubmittedAt;
        string rateSourceKind;
        uint256 profileRevision;
        uint256 netEnergyFloor;
        uint256 buyerMaxTotal;
        bool isProtected;
        uint256 createdAt;
        uint256 fundedAt;
    }

    // Enums
    enum EscrowType {
        Standard,
        MultiSignature,
        TimeLocked,
        Conditional,
        PerformanceBased,
        MilestoneBased,
        Emergency,
        ProtectedCompute
    }

    enum ReleaseCondition {
        Manual,
        Automatic,
        OracleVerified,
        PerformanceMet,
        TimeBased,
        MultiSignature,
        Emergency
    }

    enum EscrowStatus {
        Created,
        Funded,
        Locked,
        ConditionPending,
        Approved,
        Released,
        Refunded,
        Disputed,
        Frozen,
        Expired
    }

    // Mappings
    // internal: the flattened auto-getter exceeds the ABI encoder stack
    // (>=14 return values) without the optimizer; use getEscrowAccount().
    mapping(uint256 => EscrowAccount) internal escrowAccounts;
    mapping(uint256 => ConditionalRelease) public conditionalReleases;
    // Write-once latch for setReleaseCondition (#3506): once a condition is
    // set it can never be rewritten, so a depositor cannot wipe a cast
    // verdict (conditionMet / panel tally) during the release delay and
    // then refund. Separate mapping keeps the ConditionalRelease getter
    // tuple unchanged.
    mapping(uint256 => bool) public releaseConditionSet;
    mapping(uint256 => MultiSigRelease) public multiSigReleases;
    mapping(uint256 => TimeLockRelease) public timeLockReleases;
    mapping(uint256 => EmergencyRelease) public emergencyReleases;
    // §5.6: ComputeEscrowTerms has 18 fields; the auto-generated getter would
    // exceed the EVM stack depth in coverage mode. Use getComputeEscrowTerms().
    mapping(uint256 => ComputeEscrowTerms) internal computeEscrowTerms;
    mapping(address => uint256[]) public depositorEscrows;
    mapping(address => uint256[]) public beneficiaryEscrows;
    // #3524: keyed per escrow -- the old bytes32=>uint256 map was
    // last-writer-wins, so two escrows sharing a condition description
    // silently overwrote each other's entry.
    mapping(uint256 => bytes32) public conditionEscrows;
    mapping(address => bool) public authorizedOracles;
    mapping(address => bool) public authorizedArbiters;
    // Arbiter-set epoch: every authorize/revoke bumps arbiterEpoch and the
    // address's authorizedArbiterEpoch records when it last changed. A vote
    // on an emergency request only counts when the arbiter was authorized
    // before the request opened — a timestamp cannot order two writes inside
    // one block, a counter can (#1152: owner could otherwise authorize a
    // colluder mid-vote and force the release).
    uint256 public arbiterEpoch;
    mapping(address => uint256) public authorizedArbiterEpoch;
    // Per-request snapshots of the emergency knobs, taken when the request
    // opens: the owner can retune the globals at will, but only future
    // requests see the new values (#1152).
    mapping(uint256 => uint256) internal emergencySnapshotQuorum;
    mapping(uint256 => uint256) internal emergencySnapshotThreshold;
    mapping(uint256 => uint256) internal emergencySnapshotTimelock;
    mapping(uint256 => uint256) internal emergencySnapshotArbiterEpoch;
    // Per-escrow request round + per-round voter stamps: hasVoted was a
    // bool that could never be reset for a retry; the round counter makes
    // votes from an expired request expire with it (#1153).
    mapping(uint256 => uint256) internal emergencyRequestRound;
    mapping(uint256 => mapping(address => uint256)) internal emergencyVotedRound;

    // Arrays for tracking. activeEscrows is pruned on the terminal
    // transition (release/refund) via _removeActiveEscrow so
    // getActiveEscrows stays bounded (#3524). pendingReleases was declared
    // but never written or read -- removed.
    uint256[] public activeEscrows;
    mapping(uint256 => uint256) internal activeEscrowIndex;

    // Events
    event EscrowCreated(
        uint256 indexed escrowId,
        address indexed depositor,
        address indexed beneficiary,
        uint256 amount,
        EscrowType escrowType,
        ReleaseCondition releaseCondition
    );

    event EscrowFunded(
        uint256 indexed escrowId,
        uint256 amount,
        uint256 platformFee
    );

    event ComputeEscrowCreated(
        uint256 indexed escrowId,
        address indexed depositor,
        address indexed beneficiary,
        string resourceId,
        string modelId,
        uint256 gpuCount,
        uint256 duration,
        uint256 amount,
        uint256 platformFee,
        uint256 netEnergyFloor
    );

    event EscrowReleased(
        uint256 indexed escrowId,
        address indexed beneficiary,
        uint256 amount,
        string reason
    );

    event EscrowRefunded(
        uint256 indexed escrowId,
        address indexed depositor,
        uint256 amount,
        string reason
    );

    event ConditionSet(
        uint256 indexed escrowId,
        bytes32 indexed condition,
        address indexed oracle,
        string conditionDescription
    );

    event ConditionMet(
        uint256 indexed escrowId,
        bytes32 indexed condition,
        bool conditionMet,
        uint256 verificationTime
    );

    event MultiSignatureRequired(
        uint256 indexed escrowId,
        address[] requiredSigners,
        uint256 signaturesRequired
    );

    event SignatureSubmitted(
        uint256 indexed escrowId,
        address indexed signer,
        uint256 currentSignatures,
        uint256 requiredSignatures
    );

    event TimeLockSet(
        uint256 indexed escrowId,
        uint256 lockDuration,
        uint256 releaseWindow,
        bool canEarlyRelease
    );

    event EmergencyReleaseRequested(
        uint256 indexed escrowId,
        address indexed initiator,
        string reason,
        uint256 votingDeadline
    );

    event EmergencyReleaseApproved(
        uint256 indexed escrowId,
        uint256 votesFor,
        uint256 votesAgainst,
        bool approved
    );

    event EscrowFrozen(
        uint256 indexed escrowId,
        address indexed freezer,
        string reason
    );

    event EscrowUnfrozen(
        uint256 indexed escrowId,
        address indexed unfreezer,
        string reason
    );

    event PlatformFeeCollected(
        uint256 indexed escrowId,
        uint256 feeAmount,
        address indexed collector
    );

    // Multi-oracle verification events
    event OracleVerificationSubmitted(
        uint256 indexed escrowId,
        address indexed oracle,
        bool verdict,
        uint256 confidence
    );
    event OracleVerificationThresholdMet(
        uint256 indexed escrowId,
        uint256 verificationCount,
        uint256 requiredVerifications
    );
    event OracleAuthorized(address indexed oracle);
    event OracleRevoked(address indexed oracle);
    event ArbiterAuthorized(address indexed arbiter);
    event ArbiterRevoked(address indexed arbiter);
    event OracleVerificationThresholdUpdated(uint256 threshold);
    event OracleVerificationDelayUpdated(uint256 delay);
    event OraclesAssigned(uint256 indexed escrowId, uint256 oracleCount);
    event EmergencyReleaseVotingThresholdUpdated(uint256 threshold);
    event EmergencyReleaseQuorumUpdated(uint256 quorum);
    event EmergencyReleaseTimelockUpdated(uint256 timelock);
    event EnergyPricingUpdated(address indexed energyPricing);

    // Modifiers
    modifier onlyAuthorizedOracle() {
        require(authorizedOracles[msg.sender], "Not authorized oracle");
        _;
    }

    modifier onlyAuthorizedArbiter() {
        require(authorizedArbiters[msg.sender], "Not authorized arbiter");
        _;
    }

    modifier escrowExists(uint256 _escrowId) {
        require(_escrowId < escrowCounter, "Escrow does not exist");
        _;
    }

    modifier onlyParticipant(uint256 _escrowId) {
        require(
            msg.sender == escrowAccounts[_escrowId].depositor ||
            msg.sender == escrowAccounts[_escrowId].beneficiary ||
            msg.sender == escrowAccounts[_escrowId].arbiter,
            "Not escrow participant"
        );
        _;
    }

    modifier sufficientBalance(address _user, uint256 _amount) {
        require(paymentToken.balanceOf(_user) >= _amount, "Insufficient balance");
        _;
    }

    modifier sufficientAllowance(address _user, uint256 _amount) {
        require(paymentToken.allowance(_user, address(this)) >= _amount, "Insufficient allowance");
        _;
    }

    modifier escrowNotFrozen(uint256 _escrowId) {
        EscrowAccount storage account = escrowAccounts[_escrowId];
        require(
            !account.isFrozen || block.timestamp >= account.frozenAt + FREEZE_TIMEOUT,
            "Escrow is frozen"
        );
        _;
    }

    modifier escrowNotReleased(uint256 _escrowId) {
        require(!escrowAccounts[_escrowId].isReleased, "Escrow already released");
        _;
    }

    modifier escrowNotRefunded(uint256 _escrowId) {
        require(!escrowAccounts[_escrowId].isRefunded, "Escrow already refunded");
        _;
    }

    // Constructor
    constructor(
        address _paymentToken,
        address _aiPowerRental,
        address _paymentProcessor
    ) {
        // Immutable contract: a zero address from a deploy-script typo cannot be corrected
        // afterwards and silently breaks escrow funding and release.
        // Note the arbiter *may* legitimately be zero (see createEscrow) -- these three
        // dependencies may not.
        require(_paymentToken != address(0), "payment token cannot be zero address");
        require(_aiPowerRental != address(0), "AI power rental cannot be zero address");
        require(_paymentProcessor != address(0), "payment processor cannot be zero address");
        paymentToken = IERC20(_paymentToken);
        aiPowerRental = AIPowerRental(_aiPowerRental);
        paymentProcessor = PaymentProcessor(_paymentProcessor);
        escrowCounter = 0;
    }

    /**
     * @dev Creates a new escrow account
     * @param _beneficiary Beneficiary address
     * @param _arbiter Arbiter address (can be zero address for no arbiter)
     * @param _amount Amount to lock in escrow
     * @param _escrowType Type of escrow
     * @param _releaseCondition Release condition
     * @param _releaseTime Release time (0 for no time limit)
     * @param _conditionDescription Description of release conditions
     */
    function createEscrow(
        address _beneficiary,
        address _arbiter,
        uint256 _amount,
        EscrowType _escrowType,
        ReleaseCondition _releaseCondition,
        uint256 _releaseTime,
        string memory _conditionDescription
    )
        external
        sufficientBalance(
            msg.sender,
            _amount + ((_amount * platformFeePercentage) / 10000)
        )
        sufficientAllowance(
            msg.sender,
            _amount + ((_amount * platformFeePercentage) / 10000)
        )
        nonReentrant
        whenNotPaused
        returns (uint256)
    {
        require(_beneficiary != address(0), "Invalid beneficiary");
        require(_beneficiary != msg.sender, "Cannot be own beneficiary");
        require(_amount >= minEscrowAmount && _amount <= maxEscrowAmount, "Invalid amount");
        require(_releaseTime == 0 || _releaseTime > block.timestamp, "Invalid release time");
        _validateReleaseShape(_escrowType, _releaseCondition, _releaseTime);

        uint256 escrowId = escrowCounter++;

        // Initialize escrow account
        _initializeEscrowAccount(escrowId, _beneficiary, _arbiter, _amount, _escrowType, _releaseCondition, _conditionDescription);

        // S-4/F-5f: persist the requested release timestamp. Without this, time-based
        // release/refund checks read releaseTime as 0 and always succeed/fail incorrectly.
        escrowAccounts[escrowId].releaseTime = _releaseTime;

        // Update tracking arrays
        _updateEscrowTracking(escrowId, _beneficiary);

        // Transfer tokens to contract
        _transferTokensForEscrow(_amount);

        emit EscrowCreated(escrowId, msg.sender, _beneficiary, _amount, _escrowType, _releaseCondition);
        emit EscrowFunded(escrowId, _amount, (_amount * platformFeePercentage) / 10000);

        // Setup specific escrow type configurations
        if (_escrowType == EscrowType.TimeLocked) {
            _setupTimeLock(escrowId, _releaseTime - block.timestamp);
        } else if (_escrowType == EscrowType.MultiSignature) {
            _setupMultiSignature(escrowId);
        }

        return escrowId;
    }

    /**
     * @dev Creates a protected fixed-duration GPU compute escrow.
     * The buyer transfers principal + platform fee. The provider net principal
     * must cover the on-chain energy floor.
     * @param _beneficiary Provider address
     * @param _resourceId Registered resource identifier
     * @param _modelId GPU model as registered for the resource
     * @param _gpuCount Number of GPUs
     * @param _duration Duration in seconds
     * @param _amount Provider net principal in AITBC tokens
     * @param _buyerMaxTotal Maximum total the buyer authorizes (principal + platform fee)
     * @param _settlementUnitScale Atomic units per settlement token
     */
    function createComputeEscrow(
        address _beneficiary,
        string memory _resourceId,
        string memory _modelId,
        uint256 _gpuCount,
        uint256 _duration,
        uint256 _amount,
        uint256 _buyerMaxTotal,
        uint256 _settlementUnitScale
    )
        external
        sufficientBalance(
            msg.sender,
            _amount + ((_amount * platformFeePercentage) / 10000)
        )
        sufficientAllowance(
            msg.sender,
            _amount + ((_amount * platformFeePercentage) / 10000)
        )
        nonReentrant
        whenNotPaused
        returns (uint256)
    {
        require(_beneficiary != address(0), "Invalid beneficiary");
        require(_beneficiary != msg.sender, "Cannot be own beneficiary");
        require(address(energyPricing) != address(0), "Energy pricing not configured");
        require(_amount >= minEscrowAmount && _amount <= maxEscrowAmount, "Invalid amount");
        require(_gpuCount > 0, "Invalid GPU count");
        require(_duration > 0, "Invalid duration");
        require(_buyerMaxTotal > 0, "Invalid buyer cap");
        require(
            _settlementUnitScale >= MIN_SETTLEMENT_UNIT_SCALE &&
                _settlementUnitScale <= MAX_SETTLEMENT_UNIT_SCALE,
            "Settlement unit scale out of range"
        );

        IEnergyPricing.EnergyProfile memory profile = energyPricing.getEnergyProfile(_resourceId);
        require(profile.enabled, "Energy profile disabled");
        require(_beneficiary == profile.provider, "Provider does not match registered resource");
        require(
            keccak256(bytes(_modelId)) == keccak256(bytes(profile.modelId)),
            "Model does not match registered resource"
        );

        (uint256 netFloor, bool valid, ) = energyPricing.getEnergyFloor(
            _resourceId,
            _gpuCount,
            _duration,
            _settlementUnitScale
        );
        require(valid, "Energy floor is not valid");
        require(_amount >= netFloor, "Amount below energy floor");

        uint256 platformFee = (_amount * platformFeePercentage) / 10000;
        uint256 totalAmount = _amount + platformFee;
        require(totalAmount <= _buyerMaxTotal, "Buyer cap exceeded");

        IEnergyPricing.EnergyRate memory rate = energyPricing.getEnergyRate();
        require(rate.enabled, "Energy rate disabled");

        uint256 escrowId = escrowCounter++;

        _initializeEscrowAccount(
            escrowId,
            _beneficiary,
            address(0), // no arbiter for protected compute escrows
            _amount,
            EscrowType.ProtectedCompute,
            ReleaseCondition.TimeBased,
            ""
        );

        EscrowAccount storage escrow = escrowAccounts[escrowId];
        escrow.releaseTime = block.timestamp + _duration;

        _updateEscrowTracking(escrowId, _beneficiary);
        _transferTokensForEscrow(_amount);

        computeEscrowTerms[escrowId] = ComputeEscrowTerms({
            resourceId: _resourceId,
            modelId: _modelId,
            gpuCount: _gpuCount,
            duration: _duration,
            settlementUnitScale: _settlementUnitScale,
            tbpWatts: profile.tbpWatts,
            eurPerKwh: profile.eurPerKwh,
            aitPerEur: rate.aitPerEur,
            rateVersion: rate.version,
            rateObservedAt: rate.observedAt,
            rateSubmittedAt: rate.submittedAt,
            rateSourceKind: rate.sourceKind,
            profileRevision: profile.revision,
            netEnergyFloor: netFloor,
            buyerMaxTotal: _buyerMaxTotal,
            isProtected: true,
            createdAt: block.timestamp,
            fundedAt: block.timestamp
        });

        emit EscrowCreated(
            escrowId,
            msg.sender,
            _beneficiary,
            _amount,
            EscrowType.ProtectedCompute,
            ReleaseCondition.TimeBased
        );
        emit EscrowFunded(escrowId, _amount, platformFee);
        emit ComputeEscrowCreated(
            escrowId,
            msg.sender,
            _beneficiary,
            _resourceId,
            _modelId,
            _gpuCount,
            _duration,
            _amount,
            platformFee,
            netFloor
        );

        return escrowId;
    }

    function _initializeEscrowAccount(
        uint256 _escrowId,
        address _beneficiary,
        address _arbiter,
        uint256 _amount,
        EscrowType _escrowType,
        ReleaseCondition _releaseCondition,
        string memory _conditionDescription
    ) internal {
        uint256 platformFee = (_amount * platformFeePercentage) / 10000;

        escrowAccounts[_escrowId].escrowId = _escrowId;
        escrowAccounts[_escrowId].depositor = msg.sender;
        escrowAccounts[_escrowId].beneficiary = _beneficiary;
        escrowAccounts[_escrowId].arbiter = _arbiter;
        escrowAccounts[_escrowId].amount = _amount;
        escrowAccounts[_escrowId].platformFee = platformFee;
        escrowAccounts[_escrowId].creationTime = block.timestamp;
        escrowAccounts[_escrowId].escrowType = _escrowType;
        escrowAccounts[_escrowId].releaseCondition = _releaseCondition;
    }

    function _updateEscrowTracking(uint256 _escrowId, address _beneficiary) internal {
        depositorEscrows[msg.sender].push(_escrowId);
        beneficiaryEscrows[_beneficiary].push(_escrowId);
        activeEscrowIndex[_escrowId] = activeEscrows.length;
        activeEscrows.push(_escrowId);
    }

    /**
     * @dev Swap-removes an escrow from activeEscrows on its terminal
     * transition (#3524). O(1) via activeEscrowIndex; escrows created before
     * the index existed fall back to a one-time scan so legacy entries still
     * prune.
     */
    function _removeActiveEscrow(uint256 _escrowId) internal {
        uint256[] storage list = activeEscrows;
        uint256 idx = activeEscrowIndex[_escrowId];
        if (idx >= list.length || list[idx] != _escrowId) {
            idx = list.length;
            for (uint256 i = 0; i < list.length; i++) {
                if (list[i] == _escrowId) {
                    idx = i;
                    break;
                }
            }
            if (idx == list.length) {
                return;
            }
        }
        uint256 lastIdx = list.length - 1;
        uint256 movedId = list[lastIdx];
        list[idx] = movedId;
        activeEscrowIndex[movedId] = idx;
        list.pop();
        delete activeEscrowIndex[_escrowId];
    }

    /// #3511: rejects escrow shapes whose release condition is vacuous —
    /// TimeBased with releaseTime 0 (instant release, unrefundable) and a
    /// MultiSignature condition on a non-MultiSignature escrow
    /// (requiredSignatures stays 0, so 0 >= 0 passes at release).
    function _validateReleaseShape(
        EscrowType _escrowType,
        ReleaseCondition _releaseCondition,
        uint256 _releaseTime
    ) internal pure {
        require(
            _releaseCondition != ReleaseCondition.TimeBased || _releaseTime != 0,
            "TimeBased escrow requires a release time"
        );
        require(
            _releaseCondition != ReleaseCondition.MultiSignature ||
                _escrowType == EscrowType.MultiSignature,
            "MultiSignature condition requires MultiSignature escrow"
        );
        // #3521: createEscrow must not mint types with their own guarded
        // entry points. ProtectedCompute created here skips every energy
        // check in createComputeEscrow (floor, profile match, buyer cap)
        // and leaves computeEscrowTerms zeroed, so _releaseEscrow's
        // netEnergyFloor check passes vacuously. TimeLocked only records
        // timeLockReleases — nothing enforces the lock unless the release
        // condition is TimeBased with a real releaseTime (which also keeps
        // _releaseTime - block.timestamp in _setupTimeLock from
        // underflowing on releaseTime == 0).
        require(
            _escrowType != EscrowType.ProtectedCompute,
            "ProtectedCompute escrows must use createComputeEscrow"
        );
        require(
            _escrowType != EscrowType.TimeLocked ||
                _releaseCondition == ReleaseCondition.TimeBased,
            "TimeLocked escrow requires TimeBased release condition"
        );
    }

    function _transferTokensForEscrow(uint256 _amount) internal {
        uint256 platformFee = (_amount * platformFeePercentage) / 10000;
        uint256 totalAmount = _amount + platformFee;

        require(
            paymentToken.transferFrom(msg.sender, address(this), totalAmount),
            "Escrow funding failed"
        );
    }

    /**
     * @dev Sets release condition for escrow
     * @param _escrowId ID of the escrow
     * @param _condition Condition hash
     * @param _oracle Oracle address for verification
     * @param _conditionData Condition data
     */
    function setReleaseCondition(
        uint256 _escrowId,
        bytes32 _condition,
        address _oracle,
        string memory _conditionData
    ) external escrowExists(_escrowId) escrowNotFrozen(_escrowId) escrowNotReleased(_escrowId) escrowNotRefunded(_escrowId) {
        // Depositor-only and write-once (#3506): the condition may be set
        // exactly once, before any verdict. A second call would reset
        // conditionMet / verificationCount / finalVerificationTime and let
        // the depositor refund an escrow whose oracle panel already voted
        // "met" — paying the beneficiary nothing.
        require(msg.sender == escrowAccounts[_escrowId].depositor, "Only depositor sets release condition");
        require(!releaseConditionSet[_escrowId], "Release condition already set");
        require(authorizedOracles[_oracle] || _oracle == address(0), "Invalid oracle");

        ConditionalRelease storage condRelease = conditionalReleases[_escrowId];
        // The owner may pre-assign a panel via assignMultipleOracles, and
        // verifyCondition does not require the condition to be set — so
        // verdicts can already be in flight. This write-once call must not
        // reset a started tally (#3508).
        require(condRelease.verificationCount == 0, "Verdicts already cast");

        EscrowAccount storage escrow = escrowAccounts[_escrowId];
        escrow.conditionHash = _condition;

        // Initialize ConditionalRelease with multi-oracle support
        condRelease.escrowId = _escrowId;
        condRelease.condition = _condition;
        condRelease.conditionMet = false;
        condRelease.oracle = _oracle;
        condRelease.verificationTime = 0;
        condRelease.conditionData = _conditionData;
        condRelease.confidence = 0;
        // Initialize multi-oracle fields
        condRelease.verificationCount = 0;
        condRelease.finalVerificationTime = 0;

        // Panel handling (#3508): an owner-assigned panel is fixed for
        // participants — the depositor's oracle hint may only name a panel
        // member (or nobody), never extend or replace it. On an unassigned
        // escrow the hint seeds a single-oracle panel.
        uint256 panelSize = condRelease.assignedOracles.length;
        if (panelSize > 0) {
            if (_oracle != address(0)) {
                bool onPanel;
                for (uint256 i = 0; i < panelSize; i++) {
                    if (condRelease.assignedOracles[i] == _oracle) {
                        onPanel = true;
                        break;
                    }
                }
                require(onPanel, "Oracle panel already assigned");
            }
        } else if (_oracle != address(0)) {
            condRelease.assignedOracles.push(_oracle);
        }
        // Required verifications tracks the actual panel size — a
        // threshold larger than the panel would make the escrow
        // unverifiable, a smaller one would be meaningless.
        uint256 finalPanel = condRelease.assignedOracles.length;
        condRelease.requiredVerifications = finalPanel >= oracleVerificationThreshold
            ? oracleVerificationThreshold
            : finalPanel;

        conditionEscrows[_escrowId] = _condition;
        releaseConditionSet[_escrowId] = true;

        emit ConditionSet(_escrowId, _condition, _oracle, _conditionData);
    }

    /**
     * @dev Verifies and meets release condition
     * @param _escrowId ID of the escrow
     * @param _conditionMet Whether condition is met
     * @param _confidence Confidence level (0-100)
     */
    function verifyCondition(
        uint256 _escrowId,
        bool _conditionMet,
        uint256 _confidence
    ) external onlyAuthorizedOracle escrowExists(_escrowId) escrowNotFrozen(_escrowId) escrowNotReleased(_escrowId) escrowNotRefunded(_escrowId) {
        ConditionalRelease storage condRelease = conditionalReleases[_escrowId];

        // Check if oracle is assigned (for backward compatibility with single oracle mode)
        if (condRelease.assignedOracles.length == 0) {
            require(condRelease.oracle == msg.sender, "Not assigned oracle");

            condRelease.conditionMet = _conditionMet;
            condRelease.verificationTime = block.timestamp;
            condRelease.confidence = _confidence;

            emit ConditionMet(_escrowId, condRelease.condition, _conditionMet, block.timestamp);

            if (_conditionMet) {
                // Stamp the verification and let releaseEscrow enforce
                // oracleVerificationDelay — the same deferred-release
                // semantics as the multi-oracle path — instead of paying
                // the beneficiary instantly (#1470). Stamp once: this
                // branch has no per-oracle hasVerified latch, so repeated
                // calls must not push the release time out indefinitely.
                if (condRelease.finalVerificationTime == 0) {
                    condRelease.finalVerificationTime = block.timestamp;
                }
                if (block.timestamp >= condRelease.finalVerificationTime + oracleVerificationDelay) {
                    _releaseEscrow(_escrowId, "Condition verified and met");
                }
            }
            return;
        }

        // Multi-oracle verification mode: only oracles assigned to this
        // escrow may cast a verdict. An authorized-but-unassigned oracle
        // could otherwise keep calling verifyCondition and push
        // verificationCount to requiredVerifications, breaking the
        // "N assigned oracles verified" threshold semantics (#1470).
        bool isAssignedOracle = false;
        for (uint256 i = 0; i < condRelease.assignedOracles.length; i++) {
            if (condRelease.assignedOracles[i] == msg.sender) {
                isAssignedOracle = true;
                break;
            }
        }
        require(isAssignedOracle, "Not assigned oracle");

        require(!oracleHasVerified[_escrowId][msg.sender], "Oracle already verified");

        oracleHasVerified[_escrowId][msg.sender] = true;
        oracleVerdict[_escrowId][msg.sender] = _conditionMet;
        condRelease.verificationCount++;

        emit OracleVerificationSubmitted(_escrowId, msg.sender, _conditionMet, _confidence);

        // Check if threshold is met. #3517: the met latch gates the whole
        // block — without it every late panel vote re-evaluated the majority
        // and re-stamped finalVerificationTime, pushing the beneficiary's
        // release out by up to the full oracleVerificationDelay per vote.
        // Verdicts still record above; only the first met verdict stamps.
        if (condRelease.verificationCount >= condRelease.requiredVerifications && !condRelease.conditionMet) {
            // Count positive verdicts
            uint256 positiveVotes = 0;
            for (uint256 i = 0; i < condRelease.assignedOracles.length; i++) {
                if (oracleVerdict[_escrowId][condRelease.assignedOracles[i]]) {
                    positiveVotes++;
                }
            }

            // Check if majority approves
            if (positiveVotes > condRelease.assignedOracles.length / 2) {
                condRelease.conditionMet = true;
                condRelease.finalVerificationTime = block.timestamp;

                emit OracleVerificationThresholdMet(_escrowId, condRelease.verificationCount, condRelease.requiredVerifications);

                // Apply time delay before release
                if (block.timestamp >= condRelease.finalVerificationTime + oracleVerificationDelay) {
                    _releaseEscrow(_escrowId, "Multi-oracle verification completed");
                }
            }
        }
    }

    /**
     * @dev Submits signature for multi-signature release
     * @param _escrowId ID of the escrow
     */
    function submitSignature(uint256 _escrowId)
        external
        escrowExists(_escrowId)
        onlyParticipant(_escrowId)
        escrowNotFrozen(_escrowId)
        escrowNotReleased(_escrowId)
        escrowNotRefunded(_escrowId)
    {
        EscrowAccount storage escrow = escrowAccounts[_escrowId];
        MultiSigRelease storage multiSig = multiSigReleases[_escrowId];

        // #3518: only the stored signer set may sign — onlyParticipant
        // alone let the arbiter (or either side) reach the threshold
        // without the depositor's signature.
        require(_isRequiredMultisigSigner(multiSig, escrow, msg.sender), "Not a required signer");
        require(!escrow.hasSigned[msg.sender], "Already signed");
        require(escrow.requiredSignatures > 0, "Multi-signature not setup");

        escrow.hasSigned[msg.sender] = true;
        escrow.currentSignatures++;
        // Keep the MultiSigRelease record live — getMultiSigRelease read
        // it and previously reported 0 signatures forever (#3518).
        multiSig.currentSignatures = escrow.currentSignatures;

        emit SignatureSubmitted(_escrowId, msg.sender, escrow.currentSignatures, escrow.requiredSignatures);

        if (escrow.currentSignatures >= escrow.requiredSignatures) {
            multiSig.isExecuted = true;
            _releaseEscrow(_escrowId, "Multi-signature requirement met");
        }
    }

    /**
     * @dev #3518: membership check against the stored signer set. Records
     * written before the set was persisted have an empty requiredSigners —
     * _setupMultiSignature always meant depositor + beneficiary, so the
     * legacy fallback is that implicit pair, never the whole participant
     * set (the arbiter must not sign).
     */
    function _isRequiredMultisigSigner(
        MultiSigRelease storage multiSig,
        EscrowAccount storage escrow,
        address signer
    ) internal view returns (bool) {
        if (multiSig.requiredSigners.length == 0) {
            return signer == escrow.depositor || signer == escrow.beneficiary;
        }
        for (uint256 i = 0; i < multiSig.requiredSigners.length; i++) {
            if (multiSig.requiredSigners[i] == signer) {
                return true;
            }
        }
        return false;
    }

    /**
     * @dev Releases escrow to beneficiary
     * @param _escrowId ID of the escrow
     * @param _reason Reason for release
     */
    function releaseEscrow(uint256 _escrowId, string memory _reason)
        external
        escrowExists(_escrowId)
        escrowNotFrozen(_escrowId)
        escrowNotReleased(_escrowId)
        escrowNotRefunded(_escrowId)
        nonReentrant
    {
        EscrowAccount storage escrow = escrowAccounts[_escrowId];

        require(
            msg.sender == escrow.depositor ||
            msg.sender == escrow.beneficiary ||
            msg.sender == escrow.arbiter ||
            msg.sender == owner(),
            "Not authorized to release"
        );

        // Check release conditions
        if (escrow.releaseCondition == ReleaseCondition.Manual) {
            require(msg.sender == escrow.depositor || msg.sender == escrow.arbiter, "Manual release requires depositor or arbiter");
        } else if (escrow.releaseCondition == ReleaseCondition.TimeBased) {
            require(block.timestamp >= escrow.releaseTime, "Release time not reached");
        } else if (escrow.releaseCondition == ReleaseCondition.OracleVerified) {
            ConditionalRelease storage condRelease = conditionalReleases[_escrowId];
            require(condRelease.conditionMet, "Condition not met");
            // A multi-oracle verification stamps finalVerificationTime; the
            // post-verification delay must hold for a manual release too, not
            // just for the never-reached in-call release inside verifyCondition.
            if (condRelease.finalVerificationTime != 0) {
                require(
                    block.timestamp >= condRelease.finalVerificationTime + oracleVerificationDelay,
                    "Oracle verification delay not elapsed"
                );
            }
        } else if (escrow.releaseCondition == ReleaseCondition.PerformanceMet) {
            // EscrowService has no dedicated performance-proof store;
            // performance is proven through the same oracle-verified
            // condition path as OracleVerified (setReleaseCondition +
            // verifyCondition), so it inherits that check including the
            // post-verification delay (#1471). Without this the beneficiary
            // could self-release a 'performance' escrow with no proof.
            ConditionalRelease storage condRelease = conditionalReleases[_escrowId];
            require(condRelease.conditionMet, "Performance condition not met");
            if (condRelease.finalVerificationTime != 0) {
                require(
                    block.timestamp >= condRelease.finalVerificationTime + oracleVerificationDelay,
                    "Oracle verification delay not elapsed"
                );
            }
        } else if (escrow.releaseCondition == ReleaseCondition.Automatic) {
            // 'Automatic' still needs an authorized trigger hand: mirror the
            // Manual caller set so the beneficiary cannot self-release
            // (#1471).
            require(msg.sender == escrow.depositor || msg.sender == escrow.arbiter, "Automatic release requires depositor or arbiter");
        } else if (escrow.releaseCondition == ReleaseCondition.MultiSignature) {
            // #3511: requiredSignatures must be positive — a condition set
            // without _setupMultiSignature leaves it 0 and 0 >= 0 is vacuous.
            require(
                escrow.requiredSignatures > 0 &&
                    escrow.currentSignatures >= escrow.requiredSignatures,
                "Insufficient signatures"
            );
        } else if (escrow.releaseCondition == ReleaseCondition.Emergency) {
            // Emergency escrows release only through the quorum + timelock
            // path (requestEmergencyRelease -> voteEmergencyRelease ->
            // executeEmergencyRelease). releaseEscrow must never shortcut
            // it (#1471).
            revert("Emergency release requires executeEmergencyRelease");
        }

        _releaseEscrow(_escrowId, _reason);
    }

    /**
     * @dev Refunds escrow to depositor
     * @param _escrowId ID of the escrow
     * @param _reason Reason for refund
     */
    function refundEscrow(uint256 _escrowId, string memory _reason)
        external
        escrowExists(_escrowId)
        escrowNotFrozen(_escrowId)
        escrowNotReleased(_escrowId)
        escrowNotRefunded(_escrowId)
        nonReentrant
    {
        EscrowAccount storage escrow = escrowAccounts[_escrowId];

        require(
            msg.sender == escrow.depositor ||
            msg.sender == escrow.arbiter ||
            msg.sender == owner(),
            "Not authorized to refund"
        );

        // Check refund conditions
        if (escrow.releaseCondition == ReleaseCondition.TimeBased) {
            require(block.timestamp < escrow.releaseTime, "Release time passed, cannot refund");
        } else if (
            escrow.releaseCondition == ReleaseCondition.OracleVerified ||
            escrow.releaseCondition == ReleaseCondition.PerformanceMet
        ) {
            // PerformanceMet shares the ConditionalRelease verdict store
            // with OracleVerified — a verified "met" verdict is a payout in
            // flight (modulo oracleVerificationDelay); refunding during the
            // delay would kill the beneficiary's verified release (#3507).
            require(!conditionalReleases[_escrowId].conditionMet, "Condition met, cannot refund");
        }

        // An approved-but-unexecuted emergency release is a payout in
        // flight: refunding now would void the beneficiary's
        // arbiter-approved release during the timelock. Applies to every
        // escrow type — emergency requests are per-escrow, not limited to
        // Emergency-condition escrows. Expired unfinalized requests
        // (isApproved == false) may still be refunded; executed ones are
        // already blocked by escrowNotReleased.
        EmergencyRelease storage emergency = emergencyReleases[_escrowId];
        require(
            !emergency.isApproved || emergency.isExecuted,
            "Emergency release approved, cannot refund"
        );

        escrow.isRefunded = true;
        _removeActiveEscrow(_escrowId);

        uint256 refundAmount;
        if (
            escrow.escrowType == EscrowType.ProtectedCompute &&
            block.timestamp >= escrow.creationTime + COMPUTE_CANCELLATION_WINDOW
        ) {
            // #3510: past the cancellation window the escrow is pro-rated by
            // elapsed delivery time. window == duration > 0 by construction
            // and elapsed < window because the TimeBased check above already
            // required block.timestamp < releaseTime.
            // Raw mul/div is safe here: escrow.amount is capped at
            // maxEscrowAmount (1e22) and elapsed is real elapsed time, so the
            // product cannot approach 2^256.
            uint256 window = escrow.releaseTime - escrow.creationTime;
            uint256 elapsed = block.timestamp - escrow.creationTime;
            uint256 providerShare = (escrow.amount * elapsed) / window;
            uint256 feeShare = (escrow.platformFee * elapsed) / window;

            if (providerShare > 0) {
                _payout(escrow.beneficiary, providerShare);
            }
            if (feeShare > 0) {
                _payout(owner(), feeShare);
                emit PlatformFeeCollected(_escrowId, feeShare, owner());
            }
            refundAmount = (escrow.amount - providerShare) + (escrow.platformFee - feeShare);
        } else {
            // The depositor paid amount + platformFee in for every escrow type
            // (_transferTokensForEscrow), so a refund must return both — not only
            // for ProtectedCompute — or the fee stays stranded in the contract.
            refundAmount = escrow.amount + escrow.platformFee;
        }

        _payout(escrow.depositor, refundAmount);

        emit EscrowRefunded(_escrowId, escrow.depositor, refundAmount, _reason);
    }

    /**
     * @dev Requests emergency release
     * @param _escrowId ID of the escrow
     * @param _reason Reason for emergency release
     */
    function requestEmergencyRelease(uint256 _escrowId, string memory _reason)
        external
        escrowExists(_escrowId)
        onlyParticipant(_escrowId)
        escrowNotFrozen(_escrowId)
        escrowNotReleased(_escrowId)
        escrowNotRefunded(_escrowId)
    {
        EscrowAccount storage escrow = escrowAccounts[_escrowId];

        EmergencyRelease storage emergency = emergencyReleases[_escrowId];
        // A request whose vote expired unfinalized can be retried (#1153):
        // an approved or executed request is final and can never reopen.
        require(
            emergency.requestTime == 0 ||
                (block.timestamp > emergency.votingDeadline && !emergency.isApproved && !emergency.isExecuted),
            "Emergency release already requested"
        );

        // Initialize emergency release without nested mapping. On a
        // re-request the round counter bumps and every tally resets — old
        // votes cannot carry into the new request (#1153).
        emergencyRequestRound[_escrowId]++;
        emergencyReleases[_escrowId].escrowId = _escrowId;
        emergencyReleases[_escrowId].initiator = msg.sender;
        emergencyReleases[_escrowId].reason = _reason;
        emergencyReleases[_escrowId].requestTime = block.timestamp;
        emergencyReleases[_escrowId].votingDeadline = block.timestamp + emergencyReleaseDelay;
        emergencyReleases[_escrowId].votesFor = 0;
        emergencyReleases[_escrowId].votesAgainst = 0;
        emergencyReleases[_escrowId].totalVotes = 0;
        emergencyReleases[_escrowId].isApproved = false;
        emergencyReleases[_escrowId].isExecuted = false;
        emergencyReleases[_escrowId].approvalTime = 0;

        // Freeze the emergency parameters for this request (#1152): quorum,
        // threshold and timelock changes by the owner apply to future
        // requests only — an open vote is evaluated under the rules it
        // started with.
        emergencySnapshotQuorum[_escrowId] = emergencyReleaseQuorum;
        emergencySnapshotThreshold[_escrowId] = emergencyReleaseVotingThreshold;
        emergencySnapshotTimelock[_escrowId] = emergencyReleaseTimelock;
        emergencySnapshotArbiterEpoch[_escrowId] = arbiterEpoch;

        emit EmergencyReleaseRequested(_escrowId, msg.sender, _reason, block.timestamp + emergencyReleaseDelay);
    }

    /**
     * @dev Votes on emergency release
     * @param _escrowId ID of the escrow
     * @param _vote True to approve, false to reject
     */
    function voteEmergencyRelease(uint256 _escrowId, bool _vote)
        external
        escrowExists(_escrowId)
        onlyAuthorizedArbiter
    {
        EmergencyRelease storage emergency = emergencyReleases[_escrowId];

        require(emergency.requestTime > 0, "No emergency release requested");
        // The arbiter set is frozen at the request: a vote only counts when
        // the caller was authorized before the request opened — otherwise the
        // owner could authorize a colluder mid-vote and force approval (#1152).
        require(
            authorizedArbiterEpoch[msg.sender] != 0 &&
                authorizedArbiterEpoch[msg.sender] <= emergencySnapshotArbiterEpoch[_escrowId],
            "Arbiter not authorized before request"
        );
        require(block.timestamp <= emergency.votingDeadline, "Voting deadline passed");
        // Votes are keyed to the request round, not a resettable flag —
        // an arbiter who voted on an expired request may vote again on the
        // retry, but only once per round (#1153).
        require(
            emergencyVotedRound[_escrowId][msg.sender] != emergencyRequestRound[_escrowId],
            "Already voted"
        );
        // Once quorum+threshold is reached the decision is final: further
        // votes could only re-stamp approvalTime (delaying the timelock) or
        // flip the tally below threshold while isApproved stayed true.
        require(!emergency.isApproved, "Emergency release already approved");

        emergencyVotedRound[_escrowId][msg.sender] = emergencyRequestRound[_escrowId];
        emergency.totalVotes++;

        if (_vote) {
            emergency.votesFor++;
        } else {
            emergency.votesAgainst++;
        }

        // Check if voting is complete and approved — evaluated under the
        // quorum/threshold snapshot frozen when the request opened (#1152).
        if (emergency.totalVotes >= emergencySnapshotQuorum[_escrowId]) {
            // Threshold is a percent (setter bounds 51..100): the tally must
            // be computed on the same scale. Basis points here made any
            // for-vote pass once quorum was reached (#3505).
            uint256 approvalPercentage = (emergency.votesFor * 100) / emergency.totalVotes;

            if (approvalPercentage >= emergencySnapshotThreshold[_escrowId]) {
                // Latch: approvalTime is stamped once, at the first vote that
                // reaches quorum+threshold. isApproved can never be unset here.
                if (!emergency.isApproved) {
                    emergency.isApproved = true;
                    emergency.approvalTime = block.timestamp;
                    emit EmergencyReleaseApproved(_escrowId, emergency.votesFor, emergency.votesAgainst, true);
                }
            }
        }
    }

    /**
     * @dev Executes an approved emergency release once its timelock has
     * elapsed. The approval itself cannot release: approvalTime is stamped in
     * the same call that reaches quorum, so the timelock check must live in a
     * separate executor. Anyone may trigger it once the delay has passed.
     * @param _escrowId ID of the escrow
     */
    function executeEmergencyRelease(uint256 _escrowId)
        external
        escrowExists(_escrowId)
        escrowNotFrozen(_escrowId)
        escrowNotReleased(_escrowId)
        escrowNotRefunded(_escrowId)
        nonReentrant
    {
        EmergencyRelease storage emergency = emergencyReleases[_escrowId];

        require(emergency.isApproved, "Emergency release not approved");
        require(!emergency.isExecuted, "Emergency release already executed");
        require(
            block.timestamp >= emergency.approvalTime + emergencySnapshotTimelock[_escrowId],
            "Emergency release timelock not elapsed"
        );

        emergency.isExecuted = true;

        _releaseEscrow(_escrowId, "Emergency release approved and timelock elapsed");
    }

    /**
     * @dev Freezes an escrow account
     * @param _escrowId ID of the escrow
     * @param _reason Reason for freezing
     */
    function freezeEscrow(uint256 _escrowId, string memory _reason)
        external
        escrowExists(_escrowId)
    {
        // Strict check, not escrowNotFrozen: the timeout-aware modifier
        // would let a still-frozen escrow be re-frozen post-timeout and
        // reset frozenAt, turning the brake back into an indefinite lock.
        require(!escrowAccounts[_escrowId].isFrozen, "Escrow is frozen");
        require(
            msg.sender == escrowAccounts[_escrowId].arbiter ||
            msg.sender == owner(),
            "Not authorized to freeze"
        );

        escrowAccounts[_escrowId].isFrozen = true;
        escrowAccounts[_escrowId].frozenAt = block.timestamp;

        emit EscrowFrozen(_escrowId, msg.sender, _reason);
    }

    /**
     * @dev Unfreezes an escrow account
     * @param _escrowId ID of the escrow
     * @param _reason Reason for unfreezing
     */
    function unfreezeEscrow(uint256 _escrowId, string memory _reason)
        external
        escrowExists(_escrowId)
    {
        require(
            msg.sender == escrowAccounts[_escrowId].arbiter ||
            msg.sender == owner(),
            "Not authorized to unfreeze"
        );

        escrowAccounts[_escrowId].isFrozen = false;
        escrowAccounts[_escrowId].frozenAt = 0;

        emit EscrowUnfrozen(_escrowId, msg.sender, _reason);
    }

    /**
     * @dev Authorizes an oracle
     * @param _oracle Address of the oracle
     */
    function authorizeOracle(address _oracle) external onlyOwner {
        require(_oracle != address(0), "Invalid oracle address");
        authorizedOracles[_oracle] = true;
        emit OracleAuthorized(_oracle);
    }

    /**
     * @dev Revokes oracle authorization
     * @param _oracle Address of the oracle
     */
    function revokeOracle(address _oracle) external onlyOwner {
        authorizedOracles[_oracle] = false;
        emit OracleRevoked(_oracle);
    }

    /**
     * @dev Sets the oracle verification threshold
     * @param newThreshold Minimum oracles required for verification
     */
    function setOracleVerificationThreshold(uint256 newThreshold) external onlyOwner {
        require(newThreshold >= 1, "Threshold must be at least 1");
        require(newThreshold <= 10, "Threshold too high");
        oracleVerificationThreshold = newThreshold;
        emit OracleVerificationThresholdUpdated(newThreshold);
    }

    /**
     * @dev Sets the oracle verification delay
     * @param newDelay Delay after verification before release
     */
    function setOracleVerificationDelay(uint256 newDelay) external onlyOwner {
        require(newDelay >= 0, "Delay cannot be negative");
        require(newDelay <= 24 hours, "Delay too long");
        oracleVerificationDelay = newDelay;
        emit OracleVerificationDelayUpdated(newDelay);
    }

    /**
     * @dev Assigns multiple oracles to a conditional release
     * @param _escrowId ID of the escrow
     * @param _oracles Array of oracle addresses
     */
    function assignMultipleOracles(uint256 _escrowId, address[] memory _oracles) external onlyOwner escrowExists(_escrowId) {
        ConditionalRelease storage condRelease = conditionalReleases[_escrowId];

        // Validate the whole panel before touching state so a bad address
        // cannot leave the escrow half-reset. #3508: duplicates let one
        // oracle's single verdict count once per array slot in the
        // positiveVotes tally — a fake majority — and the panel is capped
        // like every other bounded list on this contract.
        require(_oracles.length <= MAX_ORACLE_PANEL, "Oracle panel too large");
        for (uint256 i = 0; i < _oracles.length; i++) {
            require(authorizedOracles[_oracles[i]], "Unauthorized oracle");
            for (uint256 j = 0; j < i; j++) {
                require(_oracles[j] != _oracles[i], "Duplicate oracle");
            }
        }

        // Rotate the panel cleanly (#1470): verdicts, per-oracle stamps and
        // the met flag from the previous oracle set must not carry into the
        // new one. Clear the stamps for both the outgoing and the incoming
        // panel — an oracle present in both sets must be able to vote on
        // the new panel.
        uint256 oldPanelSize = condRelease.assignedOracles.length;
        for (uint256 i = 0; i < oldPanelSize; i++) {
            address oldOracle = condRelease.assignedOracles[i];
            delete oracleHasVerified[_escrowId][oldOracle];
            delete oracleVerdict[_escrowId][oldOracle];
        }
        for (uint256 i = 0; i < _oracles.length; i++) {
            delete oracleHasVerified[_escrowId][_oracles[i]];
            delete oracleVerdict[_escrowId][_oracles[i]];
        }

        // Clear existing assigned oracles
        delete condRelease.assignedOracles;

        // Assign new oracles
        for (uint256 i = 0; i < _oracles.length; i++) {
            condRelease.assignedOracles.push(_oracles[i]);
        }

        // Reset the tally and verdict state — stale votes from the previous
        // panel would otherwise satisfy the new panel's threshold.
        condRelease.verificationCount = 0;
        condRelease.conditionMet = false;
        condRelease.verificationTime = 0;
        condRelease.finalVerificationTime = 0;
        condRelease.confidence = 0;

        // Update required verifications based on oracle count
        condRelease.requiredVerifications = _oracles.length >= oracleVerificationThreshold
            ? oracleVerificationThreshold
            : _oracles.length;

        emit OraclesAssigned(_escrowId, _oracles.length);
    }

    /**
     * @dev Sets the emergency release voting threshold
     * @param newThreshold Percentage threshold (in basis points)
     */
    function setEmergencyReleaseVotingThreshold(uint256 newThreshold) external onlyOwner {
        require(newThreshold >= 51, "Threshold must be at least 51%");
        require(newThreshold <= 100, "Threshold cannot exceed 100%");
        emergencyReleaseVotingThreshold = newThreshold;
        emit EmergencyReleaseVotingThresholdUpdated(newThreshold);
    }

    /**
     * @dev Sets the emergency release quorum
     * @param newQuorum Minimum arbiters required to vote
     */
    function setEmergencyReleaseQuorum(uint256 newQuorum) external onlyOwner {
        require(newQuorum >= 1, "Quorum must be at least 1");
        require(newQuorum <= 10, "Quorum too high");
        emergencyReleaseQuorum = newQuorum;
        emit EmergencyReleaseQuorumUpdated(newQuorum);
    }

    /**
     * @dev Sets the emergency release timelock
     * @param newTimelock Time lock after approval before execution
     */
    function setEmergencyReleaseTimelock(uint256 newTimelock) external onlyOwner {
        require(newTimelock > 0, "Timelock must be positive");
        require(newTimelock <= 24 hours, "Timelock too long");
        emergencyReleaseTimelock = newTimelock;
        emit EmergencyReleaseTimelockUpdated(newTimelock);
    }

    /**
     * @dev Authorizes an arbiter
     * @param _arbiter Address of the arbiter
     */
    function authorizeArbiter(address _arbiter) external onlyOwner {
        require(_arbiter != address(0), "Invalid arbiter address");
        authorizedArbiters[_arbiter] = true;
        authorizedArbiterEpoch[_arbiter] = ++arbiterEpoch;
        emit ArbiterAuthorized(_arbiter);
    }

    /**
     * @dev Revokes arbiter authorization
     * @param _arbiter Address of the arbiter
     */
    function revokeArbiter(address _arbiter) external onlyOwner {
        authorizedArbiters[_arbiter] = false;
        authorizedArbiterEpoch[_arbiter] = 0;
        arbiterEpoch++;
        emit ArbiterRevoked(_arbiter);
    }

    // Internal functions

    function _setupTimeLock(uint256 _escrowId, uint256 _duration) internal {
        require(_duration >= minTimeLock && _duration <= maxTimeLock, "Invalid duration");

        timeLockReleases[_escrowId] = TimeLockRelease({
            escrowId: _escrowId,
            lockStartTime: block.timestamp,
            lockDuration: _duration,
            releaseWindow: _duration / 10, // 10% of lock duration as release window
            canEarlyRelease: false,
            earlyReleaseFee: 1000, // 10% fee for early release
            isReleased: false
        });

        emit TimeLockSet(_escrowId, _duration, _duration / 10, false);
    }

    function _setupMultiSignature(uint256 _escrowId) internal {
        EscrowAccount storage escrow = escrowAccounts[_escrowId];

        // Default to requiring depositor + beneficiary signatures
        address[] memory requiredSigners = new address[](2);
        requiredSigners[0] = escrow.depositor;
        requiredSigners[1] = escrow.beneficiary;

        // Initialize multi-sig release without nested mapping
        multiSigReleases[_escrowId].escrowId = _escrowId;
        multiSigReleases[_escrowId].signaturesRequired = 2;
        multiSigReleases[_escrowId].currentSignatures = 0;
        multiSigReleases[_escrowId].deadline = block.timestamp + 7 days;
        multiSigReleases[_escrowId].isExecuted = false;
        // #3518: persist the signer set — it lived only in this memory
        // array, so submitSignature could not enforce it (any participant,
        // arbiter included, counted toward the threshold) and
        // getMultiSigRelease reported an empty record forever.
        multiSigReleases[_escrowId].requiredSigners.push(escrow.depositor);
        multiSigReleases[_escrowId].requiredSigners.push(escrow.beneficiary);

        escrow.requiredSignatures = 2;

        emit MultiSignatureRequired(_escrowId, requiredSigners, 2);
    }

    function _releaseEscrow(uint256 _escrowId, string memory _reason) internal {
        EscrowAccount storage escrow = escrowAccounts[_escrowId];

        // #3504: a refunded escrow must never pay out again — without this a
        // depositor could refund, then re-collect the same amount via any
        // release path, draining other users' deposits.
        require(!escrow.isReleased && !escrow.isRefunded, "Escrow already settled");

        if (escrow.escrowType == EscrowType.ProtectedCompute) {
            ComputeEscrowTerms storage terms = computeEscrowTerms[_escrowId];
            require(
                escrow.amount >= terms.netEnergyFloor,
                "Release amount below energy floor"
            );
        }

        escrow.isReleased = true;
        _removeActiveEscrow(_escrowId);

        // Transfer amount to beneficiary
        _payout(escrow.beneficiary, escrow.amount);

        // Transfer platform fee to owner
        if (escrow.platformFee > 0) {
            _payout(owner(), escrow.platformFee);

            emit PlatformFeeCollected(_escrowId, escrow.platformFee, owner());
        }

        emit EscrowReleased(_escrowId, escrow.beneficiary, escrow.amount, _reason);
    }

    /// @dev Single payout path for every escrow disbursement — keeps the
    /// runtime code under the contract size cap.
    function _payout(address to, uint256 amount) internal {
        require(paymentToken.transfer(to, amount), "Transfer failed");
    }

    // View functions

    /**
     * @dev Gets escrow account details
     * @param _escrowId ID of the escrow
     */
    function getEscrowAccount(uint256 _escrowId)
        external
        view
        escrowExists(_escrowId)
        returns (
            address depositor,
            address beneficiary,
            address arbiter,
            uint256 amount,
            uint256 releaseTime,
            EscrowType escrowType,
            ReleaseCondition releaseCondition,
            bool isReleased,
            bool isRefunded
        )
    {
        EscrowAccount storage escrow = escrowAccounts[_escrowId];
        return (
            escrow.depositor,
            escrow.beneficiary,
            escrow.arbiter,
            escrow.amount,
            escrow.releaseTime,
            escrow.escrowType,
            escrow.releaseCondition,
            escrow.isReleased,
            escrow.isRefunded
        );
    }

    /**
     * @dev Gets the frozen compute/energy terms for a protected escrow (core fields).
     * @param _escrowId ID of the escrow
     *
     * §5.6: ComputeEscrowTerms has 18 fields, which exceeds the EVM stack
     * depth in coverage mode (no via_ir). Split into two view functions.
     */
    function getComputeEscrowTerms(uint256 _escrowId)
        external
        view
        escrowExists(_escrowId)
        returns (
            string memory resourceId,
            string memory modelId,
            uint256 gpuCount,
            uint256 duration,
            uint256 settlementUnitScale,
            uint256 tbpWatts,
            uint256 eurPerKwh,
            uint256 aitPerEur,
            uint256 rateVersion,
            uint256 netEnergyFloor,
            uint256 buyerMaxTotal,
            bool isProtected
        )
    {
        ComputeEscrowTerms storage t = computeEscrowTerms[_escrowId];
        return (
            t.resourceId,
            t.modelId,
            t.gpuCount,
            t.duration,
            t.settlementUnitScale,
            t.tbpWatts,
            t.eurPerKwh,
            t.aitPerEur,
            t.rateVersion,
            t.netEnergyFloor,
            t.buyerMaxTotal,
            t.isProtected
        );
    }

    /**
     * @dev Gets the rate/timestamp fields of a protected escrow's energy terms.
     * @param _escrowId ID of the escrow
     */
    function getComputeEscrowTermsRate(uint256 _escrowId)
        external
        view
        escrowExists(_escrowId)
        returns (
            uint256 rateObservedAt,
            uint256 rateSubmittedAt,
            string memory rateSourceKind,
            uint256 profileRevision,
            uint256 createdAt,
            uint256 fundedAt
        )
    {
        ComputeEscrowTerms storage t = computeEscrowTerms[_escrowId];
        return (
            t.rateObservedAt,
            t.rateSubmittedAt,
            t.rateSourceKind,
            t.profileRevision,
            t.createdAt,
            t.fundedAt
        );
    }

    /**
     * @dev Gets conditional release details
     * @param _escrowId ID of the escrow
     */
    function getConditionalRelease(uint256 _escrowId)
        external
        view
        returns (ConditionalRelease memory)
    {
        return conditionalReleases[_escrowId];
    }

    /**
     * @dev Gets multi-signature release details
     * @param _escrowId ID of the escrow
     */
    function getMultiSigRelease(uint256 _escrowId)
        external
        view
        returns (
            uint256 escrowId,
            uint256 signaturesRequired,
            uint256 currentSignatures,
            uint256 deadline,
            bool isExecuted
        )
    {
        MultiSigRelease storage multiSig = multiSigReleases[_escrowId];
        return (
            multiSig.escrowId,
            multiSig.signaturesRequired,
            multiSig.currentSignatures,
            multiSig.deadline,
            multiSig.isExecuted
        );
    }

    /**
     * @dev Gets time-lock release details
     * @param _escrowId ID of the escrow
     */
    function getTimeLockRelease(uint256 _escrowId)
        external
        view
        returns (TimeLockRelease memory)
    {
        return timeLockReleases[_escrowId];
    }

    /**
     * @dev Gets emergency release details
     * @param _escrowId ID of the escrow
     */
    function getEmergencyRelease(uint256 _escrowId)
        external
        view
        returns (
            uint256 escrowId,
            address initiator,
            string memory reason,
            uint256 requestTime,
            uint256 votingDeadline,
            uint256 votesFor,
            uint256 votesAgainst,
            uint256 totalVotes,
            bool isApproved,
            bool isExecuted
        )
    {
        EmergencyRelease storage emergency = emergencyReleases[_escrowId];
        return (
            emergency.escrowId,
            emergency.initiator,
            emergency.reason,
            emergency.requestTime,
            emergency.votingDeadline,
            emergency.votesFor,
            emergency.votesAgainst,
            emergency.totalVotes,
            emergency.isApproved,
            emergency.isExecuted
        );
    }

    /**
     * @dev Gets all escrows for a depositor
     * @param _depositor Address of the depositor
     */
    function getDepositorEscrows(address _depositor)
        external
        view
        returns (uint256[] memory)
    {
        return depositorEscrows[_depositor];
    }

    /**
     * @dev Gets all escrows for a beneficiary
     * @param _beneficiary Address of the beneficiary
     */
    function getBeneficiaryEscrows(address _beneficiary)
        external
        view
        returns (uint256[] memory)
    {
        return beneficiaryEscrows[_beneficiary];
    }

    /**
     * @dev Gets active escrows
     */
    function getActiveEscrows()
        external
        view
        returns (uint256[] memory)
    {
        uint256[] memory active = new uint256[](activeEscrows.length);
        uint256 activeCount = 0;

        for (uint256 i = 0; i < activeEscrows.length; i++) {
            EscrowAccount storage escrow = escrowAccounts[activeEscrows[i]];
            if (!escrow.isReleased && !escrow.isRefunded) {
                active[activeCount] = activeEscrows[i];
                activeCount++;
            }
        }

        // Create correctly sized array and copy elements
        uint256[] memory result = new uint256[](activeCount);
        for (uint256 i = 0; i < activeCount; i++) {
            result[i] = active[i];
        }

        return result;
    }

    /**
     * @dev Emergency pause function
     */
    function pause() external onlyOwner {
        _pause();
    }

    /**
     * @dev Unpause function
     */
    function unpause() external onlyOwner {
        _unpause();
    }

    /**
     * @dev Ownership renunciation is disabled (#3519). Platform fees are
     * paid to ``owner()`` on every release — after a renounce, owner()
     * is address(0), the fee transfer reverts, and every escrow release
     * (including matured TimeBased and oracle-verified escrows) bricks
     * permanently. Transfer ownership deliberately instead.
     */
    function renounceOwnership() public view override onlyOwner {
        revert("EscrowService: renounceOwnership disabled; transfer ownership instead");
    }

    /**
     * @dev Sets the energy pricing contract used for protected compute escrows
     * @param _energyPricing Address of the IEnergyPricing implementation
     */
    function setEnergyPricing(address _energyPricing) external onlyOwner {
        require(_energyPricing != address(0), "Energy pricing cannot be zero address");
        energyPricing = IEnergyPricing(_energyPricing);
        emit EnergyPricingUpdated(_energyPricing);
    }
}
