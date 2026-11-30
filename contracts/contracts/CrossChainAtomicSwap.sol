// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "@openzeppelin/contracts/security/ReentrancyGuard.sol";
import "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";
import "@openzeppelin/contracts/access/Ownable.sol";

/**
 * @title CrossChainAtomicSwap
 * @dev Hashed Time-Locked Contract (HTLC) for trustless cross-chain swaps.
 */
contract CrossChainAtomicSwap is ReentrancyGuard, Ownable {
    using SafeERC20 for IERC20;

    enum SwapStatus {
        INVALID,
        OPEN,
        COMPLETED,
        REFUNDED
    }

    struct Swap {
        address initiator;
        address participant;
        address token; // address(0) for native currency
        uint256 amount;
        bytes32 hashlock;
        uint256 timelock;
        SwapStatus status;
    }

    mapping(bytes32 => Swap) public swaps; // swapId => Swap mapping

    // Escrowed totals per asset (#3583): lets the owner rescue prove which
    // balance is untracked — OPEN swaps' amounts only.
    mapping(address => uint256) public openTokenTotals;
    uint256 public openNativeTotal;

    event SwapInitiated(
        bytes32 indexed swapId,
        address indexed initiator,
        address indexed participant,
        address token,
        uint256 amount,
        bytes32 hashlock,
        uint256 timelock
    );

    event SwapCompleted(
        bytes32 indexed swapId,
        address indexed participant,
        bytes32 secret
    );

    event SwapRefunded(
        bytes32 indexed swapId,
        address indexed initiator
    );

    event UntrackedTokensRescued(address indexed token, address indexed to, uint256 amount);

    /**
     * @dev Initiate an atomic swap. The amount is locked in this contract.
     */
    function initiateSwap(
        address _participant,
        address _token,
        uint256 _amount,
        bytes32 _hashlock,
        uint256 _timelock
    ) external payable nonReentrant returns (bytes32 swapId) {
        require(_participant != address(0), "Invalid participant");
        require(_timelock > block.timestamp, "Timelock must be in the future");
        require(_amount > 0, "Amount must be > 0");

        uint256 received = _amount;
        if (_token == address(0)) {
            require(msg.value == _amount, "Incorrect ETH amount sent");
        } else {
            require(msg.value == 0, "ETH sent but ERC20 token specified");
            // Fee-on-transfer tokens deliver less than _amount — account for
            // what actually arrived or the swap is perpetually short (#1101).
            uint256 before_ = IERC20(_token).balanceOf(address(this));
            IERC20(_token).safeTransferFrom(msg.sender, address(this), _amount);
            received = IERC20(_token).balanceOf(address(this)) - before_;
            require(received > 0, "No tokens received");
        }

        // The swap id is derived inside the contract — a caller-supplied id
        // could be occupied first by a mempool watcher (#1101).
        swapId = keccak256(
            abi.encodePacked(msg.sender, _participant, _token, _amount, _hashlock, _timelock, block.timestamp)
        );
        require(swaps[swapId].status == SwapStatus.INVALID, "Swap ID already exists");
        bytes32 _swapId = swapId;

        swaps[_swapId] = Swap({
            initiator: msg.sender,
            participant: _participant,
            token: _token,
            amount: received,
            hashlock: _hashlock,
            timelock: _timelock,
            status: SwapStatus.OPEN
        });

        if (_token == address(0)) {
            openNativeTotal += received;
        } else {
            openTokenTotals[_token] += received;
        }

        emit SwapInitiated(
            _swapId,
            msg.sender,
            _participant,
            _token,
            received,
            _hashlock,
            _timelock
        );
    }

    /**
     * @dev Complete the swap by providing the secret that hashes to the hashlock.
     */
    function completeSwap(bytes32 _swapId, bytes32 _secret) external nonReentrant {
        Swap storage swap = swaps[_swapId];

        require(swap.status == SwapStatus.OPEN, "Swap is not open");
        require(block.timestamp < swap.timelock, "Swap timelock expired");
        require(
            sha256(abi.encodePacked(_secret)) == swap.hashlock,
            "Invalid secret"
        );

        swap.status = SwapStatus.COMPLETED;

        if (swap.token == address(0)) {
            openNativeTotal -= swap.amount;
            (bool success, ) = payable(swap.participant).call{value: swap.amount}("");
            require(success, "ETH transfer failed");
        } else {
            openTokenTotals[swap.token] -= swap.amount;
            IERC20(swap.token).safeTransfer(swap.participant, swap.amount);
        }

        emit SwapCompleted(_swapId, swap.participant, _secret);
    }

    /**
     * @dev Refund the swap if the timelock has expired and it wasn't completed.
     */
    function refundSwap(bytes32 _swapId) external nonReentrant {
        Swap storage swap = swaps[_swapId];

        require(swap.status == SwapStatus.OPEN, "Swap is not open");
        require(block.timestamp >= swap.timelock, "Swap timelock not yet expired");

        swap.status = SwapStatus.REFUNDED;

        if (swap.token == address(0)) {
            openNativeTotal -= swap.amount;
            (bool success, ) = payable(swap.initiator).call{value: swap.amount}("");
            require(success, "ETH transfer failed");
        } else {
            openTokenTotals[swap.token] -= swap.amount;
            IERC20(swap.token).safeTransfer(swap.initiator, swap.amount);
        }

        emit SwapRefunded(_swapId, swap.initiator);
    }

    /**
     * @dev #3583: sweep assets the contract does not account for. Ownable
     * had no owner-gated function, so direct transfers were stranded
     * forever. The sweep is capped at the surplus over the OPEN swaps'
     * escrowed totals — in-flight swap funds can never be touched.
     * Pass address(0) as _token for native currency.
     */
    function rescueUntrackedTokens(address _token, address _to) external onlyOwner nonReentrant {
        require(_to != address(0), "Invalid recipient");
        uint256 untracked;
        if (_token == address(0)) {
            uint256 bal = address(this).balance;
            untracked = bal > openNativeTotal ? bal - openNativeTotal : 0;
            require(untracked > 0, "Nothing to rescue");
            (bool success, ) = _to.call{value: untracked}("");
            require(success, "ETH transfer failed");
        } else {
            uint256 bal = IERC20(_token).balanceOf(address(this));
            uint256 tracked = openTokenTotals[_token];
            untracked = bal > tracked ? bal - tracked : 0;
            require(untracked > 0, "Nothing to rescue");
            IERC20(_token).safeTransfer(_to, untracked);
        }
        emit UntrackedTokensRescued(_token, _to, untracked);
    }
}
