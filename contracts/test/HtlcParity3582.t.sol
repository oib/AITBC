// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/CrossChainAtomicSwap.sol";
import "@openzeppelin/contracts/token/ERC20/ERC20.sol";

contract ParityMockToken is ERC20 {
    constructor() ERC20("Parity Token", "PRT") {
        _mint(msg.sender, 1_000_000 * 10**18);
    }
}

/// #3582 pins: aitbc/settlement/htlc.py compute_hashlock hashed the 64-char
/// ASCII hex string while completeSwap checks sha256 over the raw bytes32
/// preimage — a Python-made hashlock could never be opened on the EVM leg.
/// The Python side now hashes bytes.fromhex(secret); this file pins the
/// SAME fixed vector as tests/unit/test_settlement_sdk.py
/// (HTLC_PARITY_SECRET / HTLC_PARITY_HASHLOCK) — change both or neither.
contract HtlcParity3582Test is Test {
    // secret = "a1b2c3d4e5f60718293a4b5c6d7e8f90" * 2 (64 hex chars)
    bytes32 constant SECRET =
        0xa1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7e8f90;
    // sha256(bytes.fromhex(secret)) computed by aitbc/settlement/htlc.py
    bytes32 constant HASHLOCK =
        0x6685009530c3e0f4488b95aae1639525821f4c5f660b3cb8da6bf474b09f7f37;

    CrossChainAtomicSwap public swap;
    ParityMockToken public token;
    address public initiator = address(0x1);
    address public participant = address(0x2);

    function setUp() public {
        token = new ParityMockToken();
        swap = new CrossChainAtomicSwap();
        token.transfer(initiator, 1000 * 10**18);
    }

    // The EVM hash formula over the raw preimage equals the Python helper's
    // output for the same secret — the parity the audit found broken.
    function test_Sha256OverBytes32MatchesPythonHashlock() public view {
        assertEq(sha256(abi.encodePacked(SECRET)), HASHLOCK);
    }

    // End-to-end: a swap locked with the Python-computed hashlock is
    // claimable by revealing the raw secret — the leg the audit called
    // unclaimable.
    function test_PythonHashlockSwapIsCompletable() public {
        vm.startPrank(initiator);
        token.approve(address(swap), 100 * 10**18);
        bytes32 swapId = swap.initiateSwap(
            participant, address(token), 100 * 10**18, HASHLOCK, block.timestamp + 1 hours
        );
        vm.stopPrank();

        uint256 participantBefore = token.balanceOf(participant);
        swap.completeSwap(swapId, SECRET);
        assertEq(token.balanceOf(participant), participantBefore + 100 * 10**18);
    }

    // Only the exact 32-byte preimage opens the swap — a one-bit-different
    // secret must revert (the ASCII hex string is 64 bytes and can never
    // be a bytes32 preimage at all).
    function test_OnlyExactPreimageCompletes() public {
        vm.startPrank(initiator);
        token.approve(address(swap), 100 * 10**18);
        bytes32 swapId = swap.initiateSwap(
            participant, address(token), 100 * 10**18, HASHLOCK, block.timestamp + 1 hours
        );
        vm.stopPrank();

        bytes32 wrongSecret = bytes32(uint256(SECRET) ^ 1);
        vm.expectRevert("Invalid secret");
        swap.completeSwap(swapId, wrongSecret);
    }
}
