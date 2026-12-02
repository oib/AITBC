/**
 * Importable helpers for deploy-money-sepolia.js (#3514 rework).
 *
 * The deploy script itself must stay a pure entrypoint: `npx hardhat run`
 * executes it with process.argv[1] pointing at the hardhat binary, so any
 * argv/import.meta.url invocation guard silently skips main(). Keeping the
 * plan and post-deploy call builders here lets tests exercise them without
 * importing the entrypoint.
 */

/**
 * Deploy plan, in dependency order. argNames are the constructor parameter
 * names for the record; resolve() returns the actual args at run time.
 */
export function buildPlan({ paymentToken, stakingToken }) {
  return [
    {
      name: "ZKReceiptVerifier",
      contractName: "ZKReceiptVerifier",
      args: [],
      argNames: [],
      ownable: false,
    },
    {
      name: "Groth16Verifier",
      contractName: "Groth16Verifier",
      args: [],
      argNames: [],
      ownable: false,
    },
    {
      name: "AIPowerRental",
      contractName: "AIPowerRental",
      args: [paymentToken, "@zkReceiptVerifier", "@groth16Verifier"],
      argNames: ["_paymentToken", "_zkVerifier", "_groth16Verifier"],
      ownable: true,
    },
    {
      name: "PerformanceVerifier",
      contractName: "PerformanceVerifier",
      args: ["@zkReceiptVerifier", "@groth16Verifier", "@aiPowerRental"],
      argNames: ["_zkVerifier", "_groth16Verifier", "_aiPowerRental"],
      ownable: true,
    },
    {
      name: "PaymentProcessor",
      contractName: "PaymentProcessor",
      args: [paymentToken, "@aiPowerRental"],
      argNames: ["_paymentToken", "_aiPowerRental"],
      ownable: true,
    },
    {
      name: "EscrowService",
      contractName: "EscrowService",
      args: [paymentToken, "@aiPowerRental", "@paymentProcessor"],
      argNames: ["_paymentToken", "_aiPowerRental", "_paymentProcessor"],
      ownable: true,
    },
    {
      name: "AgentStaking",
      contractName: "AgentStaking",
      args: [paymentToken, "@performanceVerifier"],
      argNames: ["_paymentToken", "_performanceVerifier"],
      ownable: true,
    },
    {
      name: "StakingPoolFactory",
      contractName: "StakingPoolFactory",
      args: [stakingToken],
      argNames: ["_stakingToken"],
      ownable: true,
    },
  ];
}

export function resolveArgs(step, deployed) {
  return step.args.map((a) => {
    if (typeof a === "string" && a.startsWith("@")) {
      const ref = a.slice(1);
      const depKey = Object.keys(deployed).find(
        (k) => k.toLowerCase() === ref.toLowerCase()
      );
      const dep = deployed[ref] || (depKey && deployed[depKey]);
      if (!dep) throw new Error(`${step.name}: dependency ${a} not deployed yet`);
      return dep;
    }
    return a;
  });
}

/** Post-deploy calls per contract, executed while the deployer is still owner. */
/**
 * #3651: true when the deployer is also a meant-to-stay ZKReceiptVerifier
 * admin — i.e. it IS OWNER_ADDRESS or appears in ZK_RECEIPT_VERIFIER_ADMINS.
 * Removing its birth authorizedVerifier slot would then strip a real admin,
 * so postDeployCalls skips removeAuthorizedVerifier(deployer) and the
 * post-deploy read-back expects it to stay authorized.
 */
export function zkDeployerKeepsAdmin(env) {
  const d = env.deployerAddress;
  if (!d) return false;
  const dl = d.toLowerCase();
  return (
    dl === env.owner.toLowerCase() ||
    env.zkAdmins.some((a) => a.toLowerCase() === dl)
  );
}

export function postDeployCalls(step, env, deployerAddress) {
  const calls = [];
  switch (step.name) {
    case "ZKReceiptVerifier": {
      // #3570: the deployer starts as admin and must hand everything to
      // the Safe — add the Safe + zk admins as authorized verifiers,
      // strip the deployer from the verifier set, then setAdmin(owner).
      // Without the last two calls the disposable key keeps full admin.
      // #3651: the deployer is authorizedVerifier at birth — remove it
      // only when it is not itself a meant-to-stay admin
      // (zkDeployerKeepsAdmin covers OWNER_ADDRESS and zkAdmins), and
      // the post-deploy read-back below proves the slot is gone.
      calls.push({ fn: "addAuthorizedVerifier", args: [env.owner] });
      for (const a of env.zkAdmins) calls.push({ fn: "addAuthorizedVerifier", args: [a] });
      if (!deployerAddress) {
        console.warn(
          "ZKReceiptVerifier: no deployer address — removeAuthorizedVerifier(deployer) not planned"
        );
      } else if (zkDeployerKeepsAdmin(env)) {
        console.warn(
          `ZKReceiptVerifier: deployer ${deployerAddress} is OWNER_ADDRESS/zkAdmin — ` +
            "keeping its authorizedVerifier slot (removeAuthorizedVerifier skipped)"
        );
      } else {
        calls.push({ fn: "removeAuthorizedVerifier", args: [deployerAddress] });
      }
      calls.push({ fn: "setAdmin", args: [env.owner] });
      break;
    }
    case "AIPowerRental":
      // Constructor leaves feeRecipient = deployer; without this every
      // platform fee pays the discarded deploy key after the Safe handoff.
      calls.push({ fn: "setFeeRecipient", args: [env.feeRecipient] });
      break;
    case "PaymentProcessor":
      for (const a of env.paymentPayees) calls.push({ fn: "authorizePayee", args: [a] });
      for (const a of env.paymentPayers) calls.push({ fn: "authorizePayer", args: [a] });
      for (const a of env.paymentReleaseVerifiers)
        calls.push({ fn: "authorizeReleaseVerifier", args: [a] });
      break;
    case "EscrowService":
      for (const a of env.escrowOracles) calls.push({ fn: "authorizeOracle", args: [a] });
      for (const a of env.escrowArbiters) calls.push({ fn: "authorizeArbiter", args: [a] });
      if (env.escrowOracleThreshold !== undefined)
        calls.push({ fn: "setOracleVerificationThreshold", args: [env.escrowOracleThreshold] });
      if (env.escrowOracleDelay !== undefined)
        calls.push({ fn: "setOracleVerificationDelay", args: [env.escrowOracleDelay] });
      break;
    case "AgentStaking":
      for (const a of env.stakingOracles) calls.push({ fn: "addOracle", args: [a] });
      for (const ag of env.stakingAgents)
        calls.push({ fn: "addSupportedAgent", args: [ag.address, ag.tierIndex] });
      if (env.stakingPerformanceUpdateDelay !== undefined)
        calls.push({ fn: "setPerformanceUpdateDelay", args: [env.stakingPerformanceUpdateDelay] });
      break;
    default:
      break;
  }
  return calls;
}

/** #3514 — the platform fee recipient must never be the disposable deployer EOA. */
export function assertFeeRecipientAllowed(feeRecipient, deployerAddress) {
  if (feeRecipient.toLowerCase() === deployerAddress.toLowerCase()) {
    throw new Error(
      "FEE_RECIPIENT must not be the deployer address — platform fees would accrue to the disposable key"
    );
  }
}

/** Post-handoff read-back with the same stale-RPC retry as the owner check. */
export async function verifyFeeRecipientReadBack(contract, expected) {
  let actual = await contract.feeRecipient();
  for (let i = 0; i < 5 && actual.toLowerCase() !== expected.toLowerCase(); i++) {
    await new Promise((r) => setTimeout(r, 3000));
    actual = await contract.feeRecipient();
  }
  if (actual.toLowerCase() !== expected.toLowerCase()) {
    throw new Error(`AIPowerRental.feeRecipient is ${actual} after handoff, expected ${expected}`);
  }
  console.log(`AIPowerRental: feeRecipient verified ${actual}`);
}
