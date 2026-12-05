// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "@openzeppelin/contracts/access/Ownable.sol";
import "@openzeppelin/contracts/security/ReentrancyGuard.sol";
import "@openzeppelin/contracts/security/Pausable.sol";
import "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";
import "../interfaces/IModularContracts.sol";
import "./ContractRegistry.sol";

/**
 * @title TreasuryManager
 * @dev Modular treasury management with budget categories and automated allocation
 * @notice Integrates with DAOGovernance for automated execution and RewardDistributor for rewards
 */
contract TreasuryManager is ITreasuryManager, Ownable, ReentrancyGuard, Pausable {
    using SafeERC20 for IERC20;

    // State variables
    uint256 public version = 1;
    IERC20 public treasuryToken;
    ContractRegistry public registry;
    address public daoGovernance;

    // Budget categories
    struct BudgetCategory {
        string name;
        uint256 totalBudget;
        uint256 allocatedAmount;
        uint256 spentAmount;
        bool isActive;
        uint256 createdAt;
        address creator;
    }

    // Fund allocation
    struct FundAllocation {
        uint256 allocationId;
        string category;
        address recipient;
        uint256 totalAmount;
        uint256 releasedAmount;
        uint256 vestingPeriod;
        uint256 vestingStart;
        uint256 lastRelease;
        bool isCompleted;
        bool isActive;
        address allocatedBy;
        uint256 createdAt;
    }

    // Mappings
    mapping(string => BudgetCategory) public budgetCategories;
    mapping(uint256 => FundAllocation) public allocations;
    mapping(string => uint256[]) public categoryAllocations;
    mapping(address => uint256[]) public recipientAllocations;

    // Tokens earmarked for unreleased allocations. New allocations reserve
    // against the balance at creation; releases and cancels free it.
    mapping(address => uint256) public reservedByToken;

    // Counters
    uint256 public categoryCounter;
    uint256 public allocationCounter;
    string[] public categoryNames;

    // Constants
    uint256 public constant MIN_ALLOCATION = 100 * 10**18; // 100 tokens minimum
    uint256 public constant MAX_VESTING_PERIOD = 365 days; // 1 year maximum
    uint256 public constant DEFAULT_VESTING_PERIOD = 30 days; // 30 days default

    // Events
    event BudgetCategoryCreated(string indexed category, uint256 budget, address indexed creator);
    event BudgetCategoryUpdated(string indexed category, uint256 newBudget);
    event FundsAllocated(uint256 indexed allocationId, string indexed category, address indexed recipient, uint256 amount);
    event FundsReleased(uint256 indexed allocationId, address indexed recipient, uint256 amount);
    event AllocationCompletedEvent(uint256 indexed allocationId);
    event AllocationCancelled(uint256 indexed allocationId, uint256 cancelledAmount);
    event TreasuryDeposited(address indexed depositor, uint256 amount);
    event TreasuryWithdrawn(address indexed token, address indexed recipient, uint256 amount);
    event CategoryDeactivated(string indexed category);
    event CategoryReactivated(string indexed category);
    event DaoGovernanceUpdated(address indexed previous, address indexed current);

    // Errors
    error InvalidAmount(uint256 amount);
    error InvalidCategory(string category);
    error InvalidRecipient(address recipient);
    error InsufficientBudget(string category, uint256 requested, uint256 available);
    error AllocationNotFound(uint256 allocationId);
    error AllocationCompletedError(uint256 allocationId);
    error InvalidVestingPeriod(uint256 period);
    error InsufficientBalance(uint256 requested, uint256 available);
    error NotAuthorized();
    error RegistryNotSet();

    modifier validAmount(uint256 amount) {
        if (amount == 0) revert InvalidAmount(amount);
        _;
    }

    /// #3614: MIN_ALLOCATION was declared but never checked — dust
    /// allocations below it are refused on both allocate paths.
    modifier validAllocationAmount(uint256 amount) {
        if (amount < MIN_ALLOCATION) revert InvalidAmount(amount);
        _;
    }

    modifier validCategory(string memory category) {
        if (bytes(category).length == 0 || !budgetCategories[category].isActive) {
            revert InvalidCategory(category);
        }
        _;
    }

    /// #3607: a zero recipient can never receive releaseVestedFunds (OZ
    /// safeTransfer reverts on to == 0), which would reserve the amount
    /// forever with no cancel path.
    modifier validRecipient(address recipient) {
        if (recipient == address(0)) revert InvalidRecipient(recipient);
        _;
    }

    modifier onlyAuthorized() {
        if (msg.sender != owner() && msg.sender != daoGovernance) revert NotAuthorized();
        _;
    }

    modifier registrySet() {
        if (address(registry) == address(0)) revert RegistryNotSet();
        _;
    }

    constructor(address _treasuryToken) {
        treasuryToken = IERC20(_treasuryToken);
    }

    /**
     * @dev Initialize the treasury manager (implements IModularContract)
     */
    function initialize(address _registry) external override onlyOwner {
        require(address(registry) == address(0), "Already initialized");
        registry = ContractRegistry(_registry);

        // Register this contract if not already registered
        bytes32 contractId = keccak256(abi.encodePacked("TreasuryManager"));
        try registry.getContract(contractId) returns (address) {
            // Already registered, skip
        } catch {
            // Not registered, register now
            registry.registerContract(contractId, address(this));
        }

        // Get DAO governance address from registry. #3600: the live DAO is
        // DAOGovernanceEnhanced, which must register under its own id (the
        // registry allows one id per address), so try both agreed ids —
        // 'DAOGovernance' first for legacy deployments.
        daoGovernance = _resolveDaoFromRegistry();
    }

    function _resolveDaoFromRegistry() internal view returns (address) {
        bytes32[2] memory ids = [
            keccak256(abi.encodePacked("DAOGovernance")),
            keccak256(abi.encodePacked("DAOGovernanceEnhanced"))
        ];
        for (uint256 i; i < ids.length; ++i) {
            try registry.getContract(ids[i]) returns (address govAddress) {
                if (govAddress != address(0)) return govAddress;
            } catch {}
        }
        return address(0);
    }

    /**
     * @dev #3600: repair path for the DAO link — the registry lookup above
     * runs once at initialize and there was no way to fix a wrong or
     * missing resolution (Enhanced registers under its own id).
     */
    function setDaoGovernance(address _daoGovernance) external onlyOwner {
        address previous = daoGovernance;
        daoGovernance = _daoGovernance;
        emit DaoGovernanceUpdated(previous, _daoGovernance);
    }

    /**
     * @dev Upgrade the contract
     */
    function upgrade(address newImplementation) external override onlyOwner {
        // Not supported: this contract is deployed directly, not behind a proxy, so there
        // is no implementation slot to repoint. The previous body incremented `version`
        // and discarded newImplementation, so callers were told an upgrade had happened
        // when nothing had changed. Required by IModularContracts, hence present.
        newImplementation; // silence unused-parameter warning
        revert("upgrade not supported: contract is not proxy-deployed; redeploy and update ContractRegistry");
    }

    /**
     * @dev Pause the contract
     */
    function pause() external override onlyOwner {
        _pause();
    }

    /**
     * @dev Unpause the contract
     */
    function unpause() external override onlyOwner {
        _unpause();
    }

    /**
     * @dev Get current version
     */
    function getVersion() external view override returns (uint256) {
        return version;
    }

    /**
     * @dev Create a budget category
     */
    function createBudgetCategory(string memory category, uint256 budget)
        external
        override
        onlyAuthorized
        whenNotPaused
        validAmount(budget)
        nonReentrant
    {
        require(budgetCategories[category].createdAt == 0, "Category already exists");

        budgetCategories[category] = BudgetCategory({
            name: category,
            totalBudget: budget,
            allocatedAmount: 0,
            spentAmount: 0,
            isActive: true,
            createdAt: block.timestamp,
            creator: msg.sender
        });

        categoryNames.push(category);
        categoryCounter++;

        emit BudgetCategoryCreated(category, budget, msg.sender);
    }

    /**
     * @dev Update budget category
     */
    function updateBudgetCategory(string memory category, uint256 newBudget)
        external
        onlyAuthorized
        whenNotPaused
        validAmount(newBudget)
        validCategory(category)
        nonReentrant
    {
        BudgetCategory storage budgetCategory = budgetCategories[category];

        // Ensure new budget is not less than allocated amount
        require(newBudget >= budgetCategory.allocatedAmount, "Budget below allocated amount");

        budgetCategory.totalBudget = newBudget;

        emit BudgetCategoryUpdated(category, newBudget);
    }

    /**
     * @dev Allocate funds to a recipient
     */
    function allocateFunds(string memory category, address recipient, uint256 amount)
        external
        override
        onlyAuthorized
        whenNotPaused
        validAmount(amount)
        validAllocationAmount(amount)
        validCategory(category)
        validRecipient(recipient)
        nonReentrant
    {
        BudgetCategory storage budgetCategory = budgetCategories[category];

        // Check budget availability
        uint256 availableBudget = budgetCategory.totalBudget - budgetCategory.allocatedAmount;
        if (amount > availableBudget) {
            revert InsufficientBudget(category, amount, availableBudget);
        }

        // Check treasury balance net of funds already reserved for
        // unreleased allocations
        uint256 treasuryBalance = treasuryToken.balanceOf(address(this));
        uint256 reserved = reservedByToken[address(treasuryToken)];
        uint256 unreservedBalance = treasuryBalance > reserved ? treasuryBalance - reserved : 0;
        if (amount > unreservedBalance) {
            revert InsufficientBalance(amount, unreservedBalance);
        }

        // Create allocation
        uint256 allocationId = ++allocationCounter;
        allocations[allocationId] = FundAllocation({
            allocationId: allocationId,
            category: category,
            recipient: recipient,
            totalAmount: amount,
            releasedAmount: 0,
            vestingPeriod: DEFAULT_VESTING_PERIOD,
            vestingStart: block.timestamp,
            lastRelease: block.timestamp,
            isCompleted: false,
            isActive: true,
            allocatedBy: msg.sender,
            createdAt: block.timestamp
        });

        reservedByToken[address(treasuryToken)] += amount;

        // Update budget category
        budgetCategory.allocatedAmount += amount;
        categoryAllocations[category].push(allocationId);
        recipientAllocations[recipient].push(allocationId);

        emit FundsAllocated(allocationId, category, recipient, amount);
    }

    /**
     * @dev Allocate funds with custom vesting period
     */
    function allocateFundsWithVesting(
        string memory category,
        address recipient,
        uint256 amount,
        uint256 vestingPeriod
    )
        external
        onlyAuthorized
        whenNotPaused
        validAmount(amount)
        validAllocationAmount(amount)
        validCategory(category)
        validRecipient(recipient)
        nonReentrant
    {
        if (vestingPeriod > MAX_VESTING_PERIOD) {
            revert InvalidVestingPeriod(vestingPeriod);
        }

        BudgetCategory storage budgetCategory = budgetCategories[category];

        // Check budget availability
        uint256 availableBudget = budgetCategory.totalBudget - budgetCategory.allocatedAmount;
        if (amount > availableBudget) {
            revert InsufficientBudget(category, amount, availableBudget);
        }

        // Check treasury balance net of funds already reserved for
        // unreleased allocations
        uint256 treasuryBalance = treasuryToken.balanceOf(address(this));
        uint256 reserved = reservedByToken[address(treasuryToken)];
        uint256 unreservedBalance = treasuryBalance > reserved ? treasuryBalance - reserved : 0;
        if (amount > unreservedBalance) {
            revert InsufficientBalance(amount, unreservedBalance);
        }

        // Create allocation with custom vesting
        uint256 allocationId = ++allocationCounter;
        allocations[allocationId] = FundAllocation({
            allocationId: allocationId,
            category: category,
            recipient: recipient,
            totalAmount: amount,
            releasedAmount: 0,
            vestingPeriod: vestingPeriod,
            vestingStart: block.timestamp,
            lastRelease: block.timestamp,
            isCompleted: false,
            isActive: true,
            allocatedBy: msg.sender,
            createdAt: block.timestamp
        });

        reservedByToken[address(treasuryToken)] += amount;

        // Update budget category
        budgetCategory.allocatedAmount += amount;
        categoryAllocations[category].push(allocationId);
        recipientAllocations[recipient].push(allocationId);

        emit FundsAllocated(allocationId, category, recipient, amount);
    }

    /**
     * @dev Release vested funds. #3797: gated whenNotPaused per the
     * pause-gates-value-moving-completions ruling — a paused contract
     * must not move funds, so even an already-vested release waits for
     * unpause. The owner escape stays open via emergencyWithdraw.
     */
    function releaseVestedFunds(uint256 allocationId)
        external
        override
        nonReentrant
        whenNotPaused
    {
        FundAllocation storage allocation = allocations[allocationId];

        if (allocation.allocationId == 0) {
            revert AllocationNotFound(allocationId);
        }

        if (allocation.isCompleted) {
            revert AllocationCompletedError(allocationId);
        }

        if (msg.sender != allocation.recipient && msg.sender != owner() && msg.sender != daoGovernance) {
            revert NotAuthorized();
        }

        // Calculate vested amount
        uint256 vestedAmount = calculateVestedAmount(allocation);
        uint256 releasableAmount = vestedAmount - allocation.releasedAmount;

        if (releasableAmount == 0) {
            return; // Nothing to release
        }

        // Update allocation
        allocation.releasedAmount += releasableAmount;
        allocation.lastRelease = block.timestamp;

        // Free the released amount from the reserve. Saturating: a
        // governanceSweep may already have consumed part of the reserve.
        uint256 reserved = reservedByToken[address(treasuryToken)];
        reservedByToken[address(treasuryToken)] = releasableAmount >= reserved ? 0 : reserved - releasableAmount;

        // Update budget category spent amount
        budgetCategories[allocation.category].spentAmount += releasableAmount;

        // Check if allocation is completed
        if (allocation.releasedAmount >= allocation.totalAmount) {
            allocation.isCompleted = true;
            emit AllocationCompletedEvent(allocationId);
        }

        // Transfer tokens
        treasuryToken.safeTransfer(allocation.recipient, releasableAmount);

        emit FundsReleased(allocationId, allocation.recipient, releasableAmount);
    }

    /**
     * @dev #3607: cancel an allocation and release its unvested remainder.
     * #4221: only the UNVESTED part returns to the category's available
     * budget — the vested-but-unreleased part is paid to the recipient
     * here, because cancel marks the allocation terminal and "keep it
     * reserved" would trap it with no release path. The old code freed
     * totalAmount - releasedAmount wholesale, forfeiting already-vested
     * funds to the owner. Already-released amounts are untouched; the
     * allocation becomes terminal.
     */
    function cancelAllocation(uint256 allocationId)
        external
        onlyAuthorized
        whenNotPaused
        nonReentrant
    {
        FundAllocation storage allocation = allocations[allocationId];

        if (allocation.allocationId == 0) {
            revert AllocationNotFound(allocationId);
        }
        if (allocation.isCompleted || !allocation.isActive) {
            revert AllocationCompletedError(allocationId);
        }

        // releasedAmount <= vestedAmount always holds: releases only pay
        // out up to the vested amount and vesting never shrinks.
        uint256 vestedAmount = calculateVestedAmount(allocation);
        uint256 vestedUnreleased = vestedAmount - allocation.releasedAmount;
        uint256 unvestedRemainder = allocation.totalAmount - vestedAmount;
        uint256 remaining = allocation.totalAmount - allocation.releasedAmount;

        // Saturating like releaseVestedFunds: a governanceSweep may
        // already have consumed part of the reserve. The whole remainder
        // leaves allocation control — the unvested part becomes free
        // treasury balance, the vested part is paid out below.
        uint256 reserved = reservedByToken[address(treasuryToken)];
        reservedByToken[address(treasuryToken)] = remaining >= reserved ? 0 : reserved - remaining;
        // Only the unvested part returns to the category's available
        // budget; the vested payout counts as spent like a release.
        budgetCategories[allocation.category].allocatedAmount -= unvestedRemainder;
        budgetCategories[allocation.category].spentAmount += vestedUnreleased;

        allocation.releasedAmount += vestedUnreleased;
        allocation.isActive = false;
        allocation.isCompleted = true;

        if (vestedUnreleased > 0) {
            treasuryToken.safeTransfer(allocation.recipient, vestedUnreleased);
            emit FundsReleased(allocationId, allocation.recipient, vestedUnreleased);
        }
        emit AllocationCancelled(allocationId, unvestedRemainder);
    }

    /**
     * @dev Calculate vested amount for an allocation
     */
    function calculateVestedAmount(FundAllocation memory allocation) public view returns (uint256) {
        if (block.timestamp < allocation.vestingStart) {
            return 0;
        }

        uint256 timePassed = block.timestamp - allocation.vestingStart;
        if (timePassed >= allocation.vestingPeriod) {
            return allocation.totalAmount;
        }

        return (allocation.totalAmount * timePassed) / allocation.vestingPeriod;
    }

    /**
     * @dev Get budget balance for a category
     */
    function getBudgetBalance(string memory category) external view override returns (uint256) {
        BudgetCategory memory budgetCategory = budgetCategories[category];
        return budgetCategory.totalBudget - budgetCategory.allocatedAmount;
    }

    /**
     * @dev Get allocation details
     */
    function getAllocation(uint256 allocationId) external view override returns (address, uint256, uint256) {
        FundAllocation memory allocation = allocations[allocationId];
        return (allocation.recipient, allocation.totalAmount, allocation.releasedAmount);
    }

    /**
     * @dev Get vested amount for an allocation
     */
    function getVestedAmount(uint256 allocationId) external view returns (uint256) {
        FundAllocation memory allocation = allocations[allocationId];
        return calculateVestedAmount(allocation);
    }

    /**
     * @dev Get all allocations for a recipient
     */
    function getRecipientAllocations(address recipient) external view returns (uint256[] memory) {
        return recipientAllocations[recipient];
    }

    /**
     * @dev Get all allocations for a category
     */
    function getCategoryAllocations(string memory category) external view returns (uint256[] memory) {
        return categoryAllocations[category];
    }

    /**
     * @dev Get all budget categories
     */
    function getBudgetCategories() external view returns (string[] memory) {
        return categoryNames;
    }

    /**
     * @dev Get treasury statistics
     */
    function getTreasuryStats() external view returns (
        uint256 totalBudget,
        uint256 allocatedAmount,
        uint256 spentAmount,
        uint256 availableBalance,
        uint256 activeCategories
    ) {
        uint256 _totalBudget = 0;
        uint256 _allocatedAmount = 0;
        uint256 _spentAmount = 0;
        uint256 _activeCategories = 0;

        for (uint256 i = 0; i < categoryNames.length; i++) {
            BudgetCategory memory category = budgetCategories[categoryNames[i]];
            if (category.isActive) {
                _totalBudget += category.totalBudget;
                _allocatedAmount += category.allocatedAmount;
                _spentAmount += category.spentAmount;
                _activeCategories++;
            }
        }

        // #3614: report what is actually spendable — the raw balance
        // includes funds reserved for unreleased allocations.
        uint256 balance = treasuryToken.balanceOf(address(this));
        uint256 reserved = reservedByToken[address(treasuryToken)];
        uint256 available = balance > reserved ? balance - reserved : 0;

        return (
            _totalBudget,
            _allocatedAmount,
            _spentAmount,
            available,
            _activeCategories
        );
    }

    /**
     * @dev Deposit funds into treasury
     */
    function depositFunds(uint256 amount) external whenNotPaused validAmount(amount) nonReentrant {
        treasuryToken.safeTransferFrom(msg.sender, address(this), amount);
        emit TreasuryDeposited(msg.sender, amount);
    }

    /**
     * @dev Emergency withdraw from treasury. For the treasury token the amount
     * is capped at the balance not reserved for unreleased allocations;
     * governanceWithdraw is the DAO-only escape path for reserved funds.
     */
    function emergencyWithdraw(address token, uint256 amount) external onlyOwner {
        if (token == address(treasuryToken)) {
            uint256 balance = treasuryToken.balanceOf(address(this));
            uint256 reserved = reservedByToken[token];
            uint256 unreservedBalance = balance > reserved ? balance - reserved : 0;
            if (amount > unreservedBalance) {
                revert InsufficientBalance(amount, unreservedBalance);
            }
        }
        if (token == address(treasuryToken)) {
            treasuryToken.safeTransfer(msg.sender, amount);
        } else {
            IERC20(token).safeTransfer(msg.sender, amount);
        }
        emit TreasuryWithdrawn(token, msg.sender, amount);
    }

    /**
     * @dev DAO-only escape path: sweep any token including amounts reserved
     * for unreleased allocations. Sweeping the treasury token consumes the
     * reserve only by the part of the sweep that exceeds the free
     * (unreserved) balance — pulling unreserved funds must not shrink the
     * reserve and leave allocations under-reserved.
     */
    function governanceWithdraw(address token, uint256 amount) external whenNotPaused {
        if (msg.sender != daoGovernance) revert NotAuthorized();
        if (token == address(treasuryToken)) {
            uint256 balance = treasuryToken.balanceOf(address(this));
            uint256 reserved = reservedByToken[token];
            uint256 freeBalance = balance > reserved ? balance - reserved : 0;
            uint256 reserveDebit = amount > freeBalance ? amount - freeBalance : 0;
            if (reserveDebit > reserved) reserveDebit = reserved;
            reservedByToken[token] = reserved - reserveDebit;
        }
        IERC20(token).safeTransfer(msg.sender, amount);
        emit TreasuryWithdrawn(token, msg.sender, amount);
    }

    /**
     * @dev Deactivate a budget category
     */
    function deactivateCategory(string memory category) external onlyAuthorized validCategory(category) {
        budgetCategories[category].isActive = false;
        emit CategoryDeactivated(category);
    }

    /**
     * @dev #3614: reactivate a deactivated category. validCategory cannot be
     * used here — it requires isActive, which is exactly what this restores.
     * Existence is proven by createdAt; pause does not gate governance
     * category hygiene (mirrors deactivateCategory).
     */
    function reactivateCategory(string memory category) external onlyAuthorized {
        BudgetCategory storage budgetCategory = budgetCategories[category];
        if (budgetCategory.createdAt == 0) {
            revert InvalidCategory(category);
        }
        budgetCategory.isActive = true;
        emit CategoryReactivated(category);
    }
}
