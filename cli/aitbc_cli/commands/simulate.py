#!/usr/bin/env python3
"""
AITBC CLI - Simulate Command
Simulate blockchain scenarios and test environments deterministically.
"""

import json
from typing import Any

import click

from ..utils.error_handling import abort
from ..utils.http_client import get_logger
from ..utils.simulation import make_rng

logger = get_logger(__name__)


@click.group(
    epilog="""Examples:

  aitbc simulate blockchain --blocks 10

  aitbc simulate run --scenario price"""
)
def simulate():
    """Run simulations for blockchain, wallets, prices, networks, and AI jobs."""
    pass


@simulate.command(
    epilog="""Examples:

  aitbc simulate blockchain --blocks 10

  aitbc simulate blockchain --blocks 10 --transactions 50 --delay 1"""
)
@click.option("--blocks", default=10, help="Number of blocks to simulate")
@click.option("--transactions", default=50, help="Number of transactions per block")
@click.option("--delay", default=1.0, help="Delay between blocks (seconds)")
@click.option("--output", default="table", type=click.Choice(["table", "json", "yaml"]), help="Output format")
@click.option("--seed", type=int, default=None, help="Seed for deterministic simulation (default: live)")
def blockchain(blocks, transactions, delay, output, seed):
    """Simulate blockchain block generation and transactions."""
    machine_output = output in ("json", "yaml")
    if not machine_output:
        click.echo(f"Simulating blockchain with {blocks} blocks, {transactions} transactions per block")

    rng, use_real_sleeps = make_rng(seed)
    results: list[dict[str, Any]] = []
    for block_num in range(blocks):
        block_timestamp = rng.advance(delay)
        # Simulate block production
        block_data: dict[str, Any] = {
            "block_number": block_num + 1,
            "timestamp": block_timestamp,
            "transactions": [],
        }

        # Generate transactions
        for _tx_num in range(transactions):
            tx = {  # not-money: demo/simulation value, not a live amount
                "tx_id": f"0x{rng.getrandbits(256):064x}",
                "from_address": f"ait{rng.getrandbits(160):040x}",
                "to_address": f"ait{rng.getrandbits(160):040x}",
                "amount": round(rng.uniform(0.1, 1000.0), 8),
                "fee": round(rng.uniform(0.01, 1.0), 8),
            }
            block_data["transactions"].append(tx)

        block_data["tx_count"] = len(block_data["transactions"])
        block_data["total_amount"] = sum(tx["amount"] for tx in block_data["transactions"])
        block_data["total_fees"] = sum(tx["fee"] for tx in block_data["transactions"])

        results.append(block_data)

        # Output block info (machine formats emit one document at the end)
        if not machine_output:
            click.echo(
                f"Block {block_data['block_number']}: {block_data['tx_count']} txs, "
                f"{block_data['total_amount']:.2f} AIT, {block_data['total_fees']:.2f} fees"
            )

        if delay > 0 and block_num < blocks - 1 and use_real_sleeps:
            rng.sleep(delay)

    # Summary
    total_txs = sum(block["tx_count"] for block in results)
    total_amount = sum(block["total_amount"] for block in results)
    total_fees = sum(block["total_fees"] for block in results)
    summary = {
        "total_blocks": blocks,
        "total_transactions": total_txs,
        "total_amount_ait": total_amount,
        "total_fees_ait": total_fees,
        "average_tps": total_txs / (blocks * max(delay, 0.1)),
    }

    if machine_output:
        # #2416: machine formats emit ONE document — per-block lines and the
        # human summary would corrupt it for `jq` and friends.
        doc = {"blocks": results, "summary": summary}
        if output == "yaml":
            import yaml

            click.echo(yaml.safe_dump(doc, sort_keys=False))
        else:
            click.echo(json.dumps(doc, indent=2))
        return

    click.echo("\nSimulation Summary:")
    click.echo(f"  Total Blocks: {summary['total_blocks']}")
    click.echo(f"  Total Transactions: {summary['total_transactions']}")
    click.echo(f"  Total Amount: {summary['total_amount_ait']:.2f} AIT")
    click.echo(f"  Total Fees: {summary['total_fees_ait']:.2f} AIT")
    click.echo(f"  Average TPS: {summary['average_tps']:.2f}")


@simulate.command(
    epilog="""Examples:

  aitbc simulate wallets --wallets 5

  aitbc simulate wallets --wallets 5 --balance 1000 --transactions 10"""
)
@click.option("--wallets", default=5, help="Number of wallets to simulate")
@click.option("--balance", default=1000.0, help="Initial balance for each wallet")
@click.option("--transactions", default=20, help="Number of transactions to simulate")
@click.option("--amount-range", default="1.0-100.0", help="Transaction amount range (min-max)")
@click.option("--seed", type=int, default=None, help="Seed for deterministic simulation (default: live)")
def wallets(wallets, balance, transactions, amount_range, seed):
    """Simulate wallet creation and transactions with configurable balance."""
    click.echo(f"Simulating {wallets} wallets with {balance:.2f} AIT initial balance")

    rng, _ = make_rng(seed)

    # Parse amount range
    try:
        min_amount, max_amount = map(float, amount_range.split("-"))
    except ValueError:
        min_amount, max_amount = 1.0, 100.0  # not-money: demo/simulation value, not a live amount

    # Create wallets
    created_wallets = []
    for i in range(wallets):
        wallet = {
            "name": f"sim_wallet_{i + 1}",
            "address": f"ait{rng.getrandbits(160):040x}",
            "balance": balance,
        }
        created_wallets.append(wallet)
        click.echo(f"Created wallet {wallet['name']}: {wallet['address']} with {balance:.2f} AIT")

    # Simulate transactions
    click.echo(f"\nSimulating {transactions} transactions...")
    for i in range(transactions):
        # Random sender and receiver
        sender = rng.choice(created_wallets)
        receiver = rng.choice([w for w in created_wallets if w != sender])

        # Random amount
        amount = round(rng.uniform(min_amount, max_amount), 8)

        # Check if sender has enough balance
        if sender["balance"] >= amount:
            sender["balance"] -= amount
            receiver["balance"] += amount

            click.echo(f"Tx {i + 1}: {sender['name']} -> {receiver['name']}: {amount:.2f} AIT")
        else:
            click.echo(f"Tx {i + 1}: {sender['name']} -> {receiver['name']}: FAILED (insufficient balance)")

    # Final balances
    click.echo("\nFinal Wallet Balances:")
    for wallet in created_wallets:
        click.echo(f"  {wallet['name']}: {wallet['balance']:.2f} AIT")


@simulate.command(
    epilog="""Examples:

  aitbc simulate price --price 1.0

  aitbc simulate price --price 1.0 --volatility 0.1 --timesteps 100"""
)
@click.option("--price", default=100.0, help="Starting AIT price")
@click.option("--volatility", default=0.05, help="Price volatility (0.0-1.0)")
@click.option("--timesteps", default=100, help="Number of timesteps to simulate")
@click.option("--delay", default=0.1, help="Delay between timesteps (seconds)")
@click.option("--seed", type=int, default=None, help="Seed for deterministic simulation (default: live)")
def price(price, volatility, timesteps, delay, seed):
    """Simulate AIT price movements with configurable volatility."""
    click.echo(f"Simulating AIT price from {price:.2f} with {volatility:.2f} volatility")

    rng, use_real_sleeps = make_rng(seed)

    current_price = price
    prices = [current_price]

    for step in range(timesteps):
        # Random price change
        change_percent = rng.uniform(-volatility, volatility)
        current_price = current_price * (1 + change_percent)

        # Ensure price doesn't go negative
        current_price = max(current_price, 0.01)  # not-money: demo/simulation value, not a live amount

        prices.append(current_price)

        click.echo(f"Step {step + 1}: {current_price:.4f} AIT ({change_percent:+.2f}%)")

        if delay > 0 and step < timesteps - 1 and use_real_sleeps:
            rng.sleep(delay)

    # Statistics
    min_price = min(prices)
    max_price = max(prices)
    avg_price = sum(prices) / len(prices)

    click.echo("\nPrice Statistics:")
    click.echo(f"  Starting Price: {price:.4f} AIT")
    click.echo(f"  Ending Price: {current_price:.4f} AIT")
    click.echo(f"  Minimum Price: {min_price:.4f} AIT")
    click.echo(f"  Maximum Price: {max_price:.4f} AIT")
    click.echo(f"  Average Price: {avg_price:.4f} AIT")
    click.echo(f"  Total Change: {((current_price - price) / price * 100):+.2f}%")


def _create_network_nodes(nodes: int) -> list[dict[str, Any]]:
    """Create the simulated node records."""
    network_nodes: list[dict[str, Any]] = []
    for i in range(nodes):
        node: dict[str, Any] = {
            "id": f"node_{i + 1}",
            "address": f"192.0.2.{10 + i}",  # RFC 5737 documentation range
            "status": "active",
            "height": 0,
            "connected_to": [],
        }
        network_nodes.append(node)
    return network_nodes


def _connect_network_topology(network_nodes: list[dict[str, Any]], rng) -> None:
    """Wire the ring + mesh topology in place."""
    for i, node in enumerate(network_nodes):
        # Connect to next node (ring)
        next_node = network_nodes[(i + 1) % len(network_nodes)]
        node_connected_to: list[str] = node["connected_to"]
        node_connected_to.append(next_node["id"])

        # Connect to random nodes (mesh)
        if len(network_nodes) > 2:
            mesh_connections = rng.sample(
                [n["id"] for n in network_nodes if n["id"] != node["id"]],
                min(2, len(network_nodes) - 1),
            )
            for conn in mesh_connections:
                if conn not in node_connected_to:
                    node_connected_to.append(conn)


def _print_network_topology(network_nodes: list[dict[str, Any]]) -> None:
    click.echo("\nNetwork Topology:")
    for node in network_nodes:
        node_connections = node["connected_to"]
        click.echo(f"  {node['id']} ({node['address']}): connected to {', '.join(node_connections)}")


def _simulate_network_failures(active_nodes: list[dict[str, Any]], step: int, failure_rate: float, rng) -> None:
    for node in active_nodes:
        if rng.random() < failure_rate:
            node["status"] = "failed"
            click.echo(f"Step {step + 1}: {node['id']} failed")


def _propagate_block(active_nodes: list[dict[str, Any]], rng, step: int) -> None:
    """Random node produces a block; height propagates to connected peers."""
    # Random node produces block
    producer = rng.choice(active_nodes)
    producer["height"] += 1

    # Propagate to connected nodes
    for node in active_nodes:
        if node["id"] != producer["id"] and node["id"] in producer["connected_to"]:
            node["height"] = max(node["height"], producer["height"] - 1)

    click.echo(f"Step {step + 1}: {producer['id']} produced block {producer['height']}, {len(active_nodes)} nodes active")


def _print_final_network_status(network_nodes: list[dict[str, Any]]) -> None:
    click.echo("\nFinal Network Status:")
    for node in network_nodes:
        status_icon = "✅" if node["status"] == "active" else "❌"
        connected_to: list[str] = node["connected_to"]
        click.echo(f"  {status_icon} {node['id']}: height {node['height']}, connections: {len(connected_to)}")


@simulate.command(
    epilog="""Examples:

  aitbc simulate network --nodes 10

  aitbc simulate network --nodes 10 --network-delay 100 --failure-rate 0.05"""
)
@click.option("--nodes", default=3, help="Number of nodes to simulate")
@click.option("--network-delay", default=0.1, help="Network delay in seconds")
@click.option("--failure-rate", default=0.05, help="Node failure rate (0.0-1.0)")
@click.option("--seed", type=int, default=None, help="Seed for deterministic simulation (default: live)")
def network(nodes, network_delay, failure_rate, seed):
    """Simulate network nodes, delays, and failure rates."""
    click.echo(f"Simulating network with {nodes} nodes, {network_delay}s delay, {failure_rate:.2f} failure rate")

    rng, use_real_sleeps = make_rng(seed)

    network_nodes = _create_network_nodes(nodes)
    _connect_network_topology(network_nodes, rng)
    _print_network_topology(network_nodes)

    # Simulate network operations
    click.echo("\nSimulating network operations...")
    active_nodes: list[dict[str, Any]] = network_nodes.copy()

    for step in range(10):
        # Simulate failures
        _simulate_network_failures(active_nodes, step, failure_rate, rng)

        # Remove failed nodes
        active_nodes = [n for n in active_nodes if n["status"] == "active"]

        # Simulate block propagation
        if active_nodes:
            _propagate_block(active_nodes, rng, step)

        if network_delay > 0 and use_real_sleeps:
            rng.sleep(network_delay)

    _print_final_network_status(network_nodes)


def _parse_duration_range(duration_range: str) -> tuple[int, int]:
    try:
        min_duration, max_duration = map(int, duration_range.split("-"))
        return min_duration, max_duration
    except ValueError:
        return 30, 300


def _submit_simulated_jobs(jobs, model_list, min_duration, max_duration, rng, base_time):
    """Create and print the simulated job submissions."""
    submitted_jobs = []
    for i in range(jobs):
        job = {
            "job_id": f"job_{i + 1:03d}",
            "model": rng.choice(model_list),
            "status": "queued",
            "submit_time": base_time,
            "duration": rng.randint(min_duration, max_duration),
            "wallet": f"wallet_{rng.randint(1, 5):03d}",
        }
        submitted_jobs.append(job)

        click.echo(f"Submitted job {job['job_id']}: {job['model']} (est. {job['duration']}s)")
    return submitted_jobs


def _advance_simulated_job(job, current_time: float) -> bool:
    """Advance one job one tick; True when it completed and left the queue."""
    if job["status"] == "queued" and current_time - job["submit_time"] > 5:
        job["status"] = "running"
        job["start_time"] = current_time
        click.echo(f"Started {job['job_id']}")
    elif job["status"] == "running":
        if current_time - job["start_time"] >= job["duration"]:
            job["status"] = "completed"
            job["end_time"] = current_time
            job["actual_duration"] = job["end_time"] - job["start_time"]
            click.echo(f"Completed {job['job_id']} in {job['actual_duration']:.1f}s")
            return True
    return False


# Simulated-clock step used when --delay is non-positive: the delay paces
# real-time sleeps, but the job lifecycle is gated on simulated time, so an
# unpaced run still needs the clock to move or every job is misreported as
# failed (#4933). Matches SimulatedRNG.advance's default quantum.
_UNPACED_SIM_STEP = 1.0


def _process_simulated_jobs(submitted_jobs, jobs, max_duration, delay, use_real_sleeps, rng, base_time):
    """Run the simulated processing loop; return (completed, still-processing)."""
    click.echo("\nSimulating job processing...")
    processing_jobs = submitted_jobs.copy()
    completed_jobs = []

    sim_step = delay if delay > 0 else _UNPACED_SIM_STEP
    current_time = base_time
    max_iterations = max(int(jobs * max(max_duration, 1) / sim_step) + 10, 1000)
    iteration = 0
    while processing_jobs and iteration < max_iterations:
        iteration += 1
        current_time += sim_step

        for job in processing_jobs[:]:
            if _advance_simulated_job(job, current_time):
                processing_jobs.remove(job)
                completed_jobs.append(job)

        if delay > 0 and use_real_sleeps:
            rng.sleep(delay)
    return completed_jobs, processing_jobs


def _print_job_stats(total_jobs, completed_jobs, processing_jobs) -> None:
    click.echo("\nJob Statistics:")
    click.echo(f"  Total Jobs: {total_jobs}")
    click.echo(f"  Completed Jobs: {len(completed_jobs)}")
    click.echo(f"  Failed Jobs: {len(processing_jobs)}")

    if not completed_jobs:
        return

    avg_duration = sum(job["actual_duration"] for job in completed_jobs) / len(completed_jobs)
    click.echo(f"  Average Duration: {avg_duration:.1f}s")

    # Model statistics
    model_stats: dict[str, int] = {}
    for job in completed_jobs:
        model_stats[job["model"]] = model_stats.get(job["model"], 0) + 1

    click.echo("  Model Usage:")
    for model, count in model_stats.items():
        click.echo(f"    {model}: {count} jobs")


@simulate.command(
    epilog="""Examples:

  aitbc simulate ai-jobs --jobs 10

  aitbc simulate ai-jobs --jobs 10 --models 'llama3' --duration-range '10-60'"""
)
@click.option("--jobs", default=10, help="Number of AI jobs to simulate")
@click.option("--models", default="text-generation,image-generation", help="Available models (comma-separated)")
@click.option("--duration-range", default="30-300", help="Job duration range in seconds (min-max)")
@click.option("--delay", default=1.0, help="Delay between job status checks (seconds)")
@click.option("--seed", type=int, default=None, help="Seed for deterministic simulation (default: live)")
def ai_jobs(jobs, models, duration_range, delay, seed):
    """Simulate AI job submissions and completions."""
    click.echo(f"Simulating {jobs} AI jobs with models: {models}")

    rng, use_real_sleeps = make_rng(seed)
    base_time = rng.now()

    # Parse models
    model_list = [m.strip() for m in models.split(",")]

    # Parse duration range
    min_duration, max_duration = _parse_duration_range(duration_range)

    submitted_jobs = _submit_simulated_jobs(jobs, model_list, min_duration, max_duration, rng, base_time)
    completed_jobs, processing_jobs = _process_simulated_jobs(
        submitted_jobs, jobs, max_duration, delay, use_real_sleeps, rng, base_time
    )
    _print_job_stats(jobs, completed_jobs, processing_jobs)


@simulate.command(
    epilog="""Examples:

  aitbc simulate run --scenario price

  aitbc simulate run --scenario blockchain --params '{"blocks":10}'"""
)
@click.option("--scenario", "scenario", required=True, help="The Scenario.")
@click.option("--params", help="Simulation parameters (JSON string)")
@click.option("--async-run", is_flag=True, help="Run simulation asynchronously")
@click.pass_context
def run(ctx, scenario: str, params: str | None, async_run: bool):
    """Run a named simulation scenario with optional parameters.

    The agent-coordinator has no server-side simulation endpoint (the old
    ``POST /simulate/run`` call always 404'd). The working simulators are the
    local subcommands: ``aitbc simulate blockchain|wallets|price|network``.
    """
    abort(
        ctx,
        f"Server-side simulation is not implemented: no '/simulate/run' endpoint exists "
        f"on the agent-coordinator. Run the scenario locally instead, e.g. "
        f"'aitbc simulate {scenario}'.",
    )


@simulate.command(
    epilog="""Examples:

  aitbc simulate status --simulation-id sim-123"""
)
@click.option("--simulation-id", "simulation_id", required=True, help="The Simulation id.")
@click.pass_context
def status(ctx, simulation_id: str):
    """Get the status of a running simulation."""
    abort(
        ctx,
        "Server-side simulation is not implemented: no '/simulate/*' endpoints exist on the agent-coordinator.",
    )


@simulate.command(
    epilog="""Examples:

  aitbc simulate result --simulation-id sim-123"""
)
@click.option("--simulation-id", "simulation_id", required=True, help="The Simulation id.")
@click.pass_context
def result(ctx, simulation_id: str):
    """Get the results of a completed simulation."""
    abort(
        ctx,
        "Server-side simulation is not implemented: no '/simulate/*' endpoints exist on the agent-coordinator.",
    )


if __name__ == "__main__":
    simulate()
