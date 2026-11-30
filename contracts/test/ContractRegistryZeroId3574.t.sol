// SPDX-License-Identifier: MIT
pragma solidity ^0.8.19;

import "forge-std/Test.sol";
import "../contracts/ContractRegistry.sol";

contract Dummy3574 {
    uint256 public marker;
}

/**
 * Pins issue #3574: bytes32(0) is the unregistered sentinel. Registering
 * contractId 0 made isRegisteredContract return true for EVERY address
 * (addressToId[unregistered] == 0 == the registered id's slot), and the
 * #1122 alias guard read addressToId[addr] == bytes32(0) as "unclaimed",
 * so the same address could then be registered under a second id.
 *
 * register/update/batch must reject id 0, and batch must revert per bad
 * entry instead of skipping silently.
 */
contract ContractRegistryZeroId3574Test is Test {
    // Literal selectors keep this file compiling against the unfixed
    // contract (which lacks InvalidContractId) so the pins die
    // behaviorally, not at compile time.
    bytes4 internal constant INVALID_ID_SEL = bytes4(keccak256("InvalidContractId(bytes32)"));
    bytes4 internal constant INVALID_ADDR_SEL = bytes4(keccak256("InvalidAddress(address)"));
    bytes4 internal constant ALREADY_SEL = bytes4(keccak256("ContractAlreadyRegistered(bytes32)"));
    ContractRegistry registry;
    Dummy3574 c1;
    Dummy3574 c2;

    bytes32 idA = keccak256("A3574");

    function setUp() public {
        registry = new ContractRegistry();
        c1 = new Dummy3574();
        c2 = new Dummy3574();
    }

    function testRegisterRejectsZeroContractId() public {
        vm.expectRevert(abi.encodeWithSelector(INVALID_ID_SEL, bytes32(0)));
        registry.registerContract(bytes32(0), address(c1));
    }

    function testUpdateRejectsZeroContractId() public {
        vm.expectRevert(abi.encodeWithSelector(INVALID_ID_SEL, bytes32(0)));
        registry.updateContract(bytes32(0), address(c1));
    }

    function testBatchRejectsZeroContractId() public {
        bytes32[] memory ids = new bytes32[](1);
        address[] memory addrs = new address[](1);
        ids[0] = bytes32(0);
        addrs[0] = address(c1);

        vm.expectRevert(abi.encodeWithSelector(INVALID_ID_SEL, bytes32(0)));
        registry.batchRegisterContracts(ids, addrs);
    }

    function testBatchRejectsZeroAddress() public {
        bytes32[] memory ids = new bytes32[](1);
        address[] memory addrs = new address[](1);
        ids[0] = idA;
        addrs[0] = address(0);

        vm.expectRevert(abi.encodeWithSelector(INVALID_ADDR_SEL, address(0)));
        registry.batchRegisterContracts(ids, addrs);
    }

    function testBatchRevertsOnAlreadyRegisteredId() public {
        registry.registerContract(idA, address(c1));

        bytes32[] memory ids = new bytes32[](1);
        address[] memory addrs = new address[](1);
        ids[0] = idA;
        addrs[0] = address(c2);

        vm.expectRevert(abi.encodeWithSelector(ALREADY_SEL, idA));
        registry.batchRegisterContracts(ids, addrs);
    }

    function testUnregisteredAddressStillNotRegistered() public view {
        // Guard (passes fixed and unfixed): no zero-id registration exists,
        // so an arbitrary address must not look registered.
        assertFalse(registry.isRegisteredContract(address(0xBEEF)));
    }

    function testBatchHappyPathStillRegisters() public {
        // Guard: a clean batch still lands every entry.
        bytes32 idB = keccak256("B3574");
        bytes32[] memory ids = new bytes32[](2);
        address[] memory addrs = new address[](2);
        ids[0] = idA;
        ids[1] = idB;
        addrs[0] = address(c1);
        addrs[1] = address(c2);

        registry.batchRegisterContracts(ids, addrs);
        assertEq(registry.getContract(idA), address(c1));
        assertEq(registry.getContract(idB), address(c2));
    }
}
