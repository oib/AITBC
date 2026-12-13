"""
Workflow commands for AITBC CLI
"""

import builtins
import json
import os
from decimal import Decimal
from typing import Any

import click
import httpx
import yaml

from ..auth import ExpiredAdminToken
from ..config import get_config
from ..utils import DECIMAL, resolve_output_format, success
from ..utils.error_handling import CLIError, abort
from ..utils.http_client import auth_headers, service_root_url

# Expected failure surface for the workflow fallbacks below (#1860): httpx
# transport, yaml parse, filesystem and data-shape builtins.
_WORKFLOW_ERRORS = (
    httpx.HTTPError,
    yaml.YAMLError,
    OSError,
    ArithmeticError,
    ValueError,
    KeyError,
    TypeError,
    AttributeError,
    RuntimeError,
)


def _coordinator_url(config_obj) -> str:
    """Coordinator service root; configured values may already carry /v1."""
    return service_root_url(getattr(config_obj, "coordinator_api_url", None), "http://localhost:8203")


# All /v1/agents/workflows/* and /v1/agents/executions/* endpoints are
# AdminDep-gated server-side (coordinator-api agent_router.py). A plain
# `auth login` client JWT gets 403 "Role required" — these commands resolve
# the `admin` credential slot first and surface the gate explicitly (#2231).
_ADMIN_REQUIRED_HINT = (
    "requires an admin-role credential. Store an admin login with "
    "`aitbc auth login --credential-name admin`, pass --api-key, or set "
    "COORDINATOR_API_KEY to an admin JWT."
)


def _coordinator_headers(config_obj, ctx=None) -> dict[str, str]:
    """Stored ``auth login`` admin/client JWT as Bearer, else the configured key as X-API-Key."""
    explicit = (ctx.obj or {}).get("api_key") if ctx is not None else None
    return auth_headers(
        explicit_key=explicit,
        config_key=getattr(config_obj, "coordinator_api_key", None) or os.environ.get("COORDINATOR_API_KEY"),
        credential="admin",
    )


def _abort_admin_required(command: str, status_code: int, body: str) -> None:
    """Abort on a 401/403 with the credential the endpoint actually demands.

    #2985: the middleware's anonymous 401 and the router's role 403 mean the
    same thing to the caller — no usable admin credential — so both surface
    the admin-login hint instead of a bare status code.
    """
    abort(None, f"{command} {_ADMIN_REQUIRED_HINT} (HTTP {status_code} — {body[:200]})")


def _resolve_workflow_id(coordinator_url: str, headers: dict[str, str], ref: str) -> str:
    """Return the workflow id for a ``--workflow-name`` value.

    The coordinator keys workflows by ``id`` (``agent_<hex>``) while
    ``workflow list`` shows the display ``name`` — a name 404s the path
    lookup (#3936). A direct GET pass-through covers ids; on 404 the
    list endpoint resolves an exact ``name`` match to its id.
    """
    import httpx

    lookup = httpx.get(
        f"{coordinator_url}/v1/agents/workflows/{ref}",
        headers=headers,
        timeout=15,
    )
    if lookup.status_code in (401, 403):
        _abort_admin_required(f"workflow {ref}", lookup.status_code, lookup.text)
    if lookup.status_code == 200:
        return ref
    if lookup.status_code != 404:
        abort(None, f"Failed to verify workflow: HTTP {lookup.status_code} — {lookup.text[:200]}")

    listing = httpx.get(f"{coordinator_url}/v1/agents/workflows", headers=headers, timeout=15)
    if listing.status_code in (401, 403):
        _abort_admin_required(f"workflow {ref}", listing.status_code, listing.text)
    if listing.status_code != 200:
        abort(None, f"Failed to list workflows: HTTP {listing.status_code} — {listing.text[:200]}")
    # ``list`` is shadowed by this module's command function — use builtins.
    import builtins

    raw = listing.json()
    items = raw if isinstance(raw, builtins.list) else raw.get("workflows", []) if isinstance(raw, builtins.dict) else []
    matches = {w.get("id") for w in items if isinstance(w, builtins.dict) and w.get("name") == ref and w.get("id")}
    if len(matches) == 1:
        return str(matches.pop())
    if matches:
        abort(
            None,
            f"Workflow name {ref!r} is ambiguous — matches {len(matches)} workflows; "
            "pass the id shown by `aitbc workflow list`",
        )
    abort(None, f"Unknown workflow: {ref}")
    raise AssertionError("unreachable: abort always raises")


def _workflow_dry_run(
    coordinator_url: str,
    headers: dict[str, str],
    workflow_name: str,
    execution_payload: dict[str, Any],
    config: str | None,
) -> None:
    """Dry-run preview: verify the workflow exists, then print the request.

    #2603: the old dry-run returned before reading the config or checking
    the workflow name, so it claimed success for inputs the real run
    refuses. This performs the same lookups a real run depends on — minus
    the POST.
    """
    import httpx

    lookup = httpx.get(
        f"{coordinator_url}/v1/agents/workflows/{workflow_name}",
        headers=headers,
        timeout=15,
    )
    if lookup.status_code in (401, 403):
        _abort_admin_required(f"workflow run {workflow_name}", lookup.status_code, lookup.text)
    if lookup.status_code == 404:
        abort(None, f"Unknown workflow: {workflow_name}")
    if lookup.status_code != 200:
        abort(None, f"Failed to verify workflow: HTTP {lookup.status_code} — {lookup.text[:200]}")
    success(f"Dry run for workflow {workflow_name}")
    click.echo("Would execute workflow without making changes")
    click.echo(f"POST {coordinator_url}/v1/agents/workflows/{workflow_name}/execute")
    click.echo(f"Payload: {json.dumps(execution_payload)}")
    if config:
        click.echo(f"Using config: {config}")


@click.group(
    epilog="""Examples:

  aitbc workflow list

  aitbc workflow run --workflow-name gpu-market"""
)
def workflow():
    """Create, list, run, stop, and check the status of coordinator workflows."""
    pass


@workflow.command(
    epilog="""Examples:

  aitbc workflow run --workflow-name gpu-market

  aitbc workflow run --workflow-name ai-job-processing --config /tmp/workflow.yaml"""
)
@click.option("--workflow-name", "workflow_name", required=True, help="The Workflow name.")
@click.option("--config", help="Workflow configuration file")
@click.option("--dry-run", is_flag=True, help="Dry run without executing")
@click.pass_context
def run(ctx, workflow_name: str, config: str | None, dry_run: bool):
    """Run a workflow by name with optional configuration (admin-only)."""
    try:
        import httpx

        config_obj = get_config()
        coordinator_url = _coordinator_url(config_obj)
        headers = _coordinator_headers(config_obj, ctx)

        # Load config if provided — ahead of the dry-run return so a missing
        # file refuses exactly like the real run (#2603).
        workflow_config: dict[str, Any] = {}
        if config:
            with open(config) as f:
                workflow_config = yaml.safe_load(f) or {}

        # --workflow-name accepts the display name from `workflow list` as
        # well as the id (#3936); the coordinator only keys on the id.
        workflow_id = _resolve_workflow_id(coordinator_url, headers, workflow_name)
        execution_payload = {"workflow_id": workflow_id, "inputs": workflow_config}
        execute_url = f"{coordinator_url}/v1/agents/workflows/{workflow_id}/execute"

        if dry_run:
            _workflow_dry_run(coordinator_url, headers, workflow_id, execution_payload, config)
            return

        response = httpx.post(
            execute_url,
            json=execution_payload,
            headers=headers,
        )

        if response.status_code in (401, 403):
            _abort_admin_required(f"workflow run {workflow_name}", response.status_code, response.text)
        if response.status_code != 200:
            abort(None, f"Failed to start workflow: {response.text}")

        result = response.json()
        execution_id = result.get("execution_id")

        success(f"Run workflow {workflow_name}")
        if config:
            click.echo(f"Using config: {config}")

        click.echo(f"Execution ID: {execution_id}")
        click.echo(f"Status: {result.get('status', 'Running')}")

    except FileNotFoundError:
        abort(None, f"Config file not found: {config}")
    except ExpiredAdminToken as e:
        abort(None, str(e))
    except CLIError:
        raise
    except _WORKFLOW_ERRORS as e:
        abort(None, f"Error running workflow: {e}")


@workflow.command(
    epilog="""Examples:

  aitbc workflow list

  aitbc workflow list --output json"""
)
@click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@click.pass_context
def list(ctx, format: str):
    """List all available workflows from the coordinator (admin-only)."""
    fmt = resolve_output_format(ctx, format)
    config_obj = get_config()
    coordinator_url = _coordinator_url(config_obj)
    try:
        headers = _coordinator_headers(config_obj, ctx)
    except ExpiredAdminToken as e:
        abort(None, str(e))

    try:
        import httpx

        response = httpx.get(f"{coordinator_url}/v1/agents/workflows", headers=headers, timeout=15)
    # surface any transport/config failure to the caller
    except Exception as e:  # noqa: BLE001
        abort(None, f"Error listing workflows: {e}")

    if response.status_code in (401, 403):
        _abort_admin_required("workflow list", response.status_code, response.text)
    if response.status_code != 200:
        abort(None, f"Failed to list workflows: HTTP {response.status_code} — {response.text[:200]}")

    raw = response.json()
    # ``list`` is shadowed by this module's command function — use builtins.
    import builtins

    items = raw if isinstance(raw, builtins.list) else raw.get("workflows", []) if isinstance(raw, builtins.dict) else []
    workflows = [
        {
            "name": w.get("name", w.get("id", "?")),
            "id": w.get("id"),
            "owner_id": w.get("owner_id"),
            "version": w.get("version"),
            "steps": len(w.get("steps") or {}),
        }
        for w in items
        if isinstance(w, dict)
    ]

    if fmt == "json":
        click.echo(json.dumps(workflows, indent=2))
    else:
        if not workflows:
            success("No workflows registered")
            return
        success("Available workflows:")
        for wf in workflows:
            wf_id = wf.get("id") or "?"
            click.echo(f"  - {wf['name']} ({wf_id}): {wf['steps']} steps (v{wf.get('version', '?')})")


@workflow.command(
    epilog="""Examples:

  aitbc workflow status --execution-id exec-123

  # the execution id is printed by `aitbc workflow run`"""
)
@click.option("--execution-id", "execution_id", required=True, help="The execution ID printed by `workflow run`.")
@click.pass_context
def status(ctx, execution_id: str):
    """Get the status of a workflow execution by its execution ID (admin-only)."""
    try:
        import httpx

        config_obj = get_config()
        coordinator_url = _coordinator_url(config_obj)
        headers = _coordinator_headers(config_obj, ctx)

        response = httpx.get(
            f"{coordinator_url}/v1/agents/executions/{execution_id}/status",
            headers=headers,
        )

        if response.status_code in (401, 403):
            _abort_admin_required(f"workflow status {execution_id}", response.status_code, response.text)
        if response.status_code != 200:
            abort(None, f"Failed to get execution status: {response.text}")

        result = response.json()

        success(f"Get status for execution {execution_id}")
        click.echo(f"Status: {result.get('status', 'Unknown')}")
        click.echo(f"Workflow ID: {result.get('workflow_id', 'Unknown')}")
        click.echo(f"Current step: {result.get('current_step', 0)}/{result.get('total_steps', 0)}")
        if result.get("error_message"):
            click.echo(f"Error: {result['error_message']}")

    except ExpiredAdminToken as e:
        abort(None, str(e))
    except CLIError:
        raise
    except _WORKFLOW_ERRORS as e:
        abort(None, f"Error getting workflow status: {e}")


@workflow.command(
    epilog="""Examples:

  aitbc workflow stop --workflow-name gpu-market --execution-id exec-123"""
)
@click.option("--workflow-name", "workflow_name", required=True, help="The Workflow name (id) the execution belongs to.")
@click.option("--execution-id", "execution_id", required=True, help="The execution ID printed by `workflow run`.")
@click.pass_context
def stop(ctx, workflow_name: str, execution_id: str):
    """Stop a running workflow execution (admin-only).

    The cancel route needs both ids: ``workflow_name`` selects the
    workflow in the path and ``execution_id`` the execution to cancel.
    """
    try:
        import httpx

        config_obj = get_config()
        coordinator_url = _coordinator_url(config_obj)
        headers = _coordinator_headers(config_obj, ctx)
        workflow_id = _resolve_workflow_id(coordinator_url, headers, workflow_name)

        response = httpx.post(
            f"{coordinator_url}/v1/agents/workflows/{workflow_id}/cancel",
            headers=headers,
            params={"execution_id": execution_id},
        )

        if response.status_code in (401, 403):
            _abort_admin_required(f"workflow stop {execution_id}", response.status_code, response.text)
        if response.status_code != 200:
            abort(None, f"Failed to cancel workflow: {response.text}")

        success(f"Cancel execution {execution_id} of workflow {workflow_id}")
        click.echo("Status: Cancelled")

    except ExpiredAdminToken as e:
        abort(None, str(e))
    except CLIError:
        raise
    except _WORKFLOW_ERRORS as e:
        abort(None, f"Error stopping workflow: {e}")


def _load_workflow_definition(steps_file: str, dependencies_file: str | None) -> tuple[dict[str, Any], dict[str, Any]]:
    """Read and shape-check the ``--steps-file``/``--dependencies-file`` JSON pair."""
    try:
        with open(steps_file) as f:
            steps = json.load(f)
        dependencies: dict[str, Any] = {}
        if dependencies_file:
            with open(dependencies_file) as f:
                raw_dependencies = json.load(f)
            if not isinstance(raw_dependencies, dict):
                abort(None, f"Dependencies file must contain a JSON object, got {type(raw_dependencies).__name__}")
            dependencies = raw_dependencies
    except json.JSONDecodeError as e:
        abort(None, f"Invalid JSON in workflow definition file: {e}")
    except OSError as e:
        abort(None, f"Error reading workflow definition file: {e}")
    if not isinstance(steps, dict):
        abort(None, f"Steps file must contain a JSON object, got {type(steps).__name__}")
    return steps, dependencies


@workflow.command(
    epilog="""Examples:

  aitbc workflow create --name gpu-market --steps-file steps.json

  aitbc workflow create --name nightly-report --description 'Daily digest' \\
    --steps-file steps.json --tags report --tags nightly --is-public"""
)
@click.option("--name", "name", required=True, help="Workflow name shown by `workflow list`.")
@click.option("--description", default="", help="Workflow description")
@click.option(
    "--steps-file",
    "steps_file",
    required=True,
    type=click.Path(exists=True),
    help="JSON file with the workflow steps object",
)
@click.option(
    "--dependencies-file",
    "dependencies_file",
    type=click.Path(exists=True),
    help="JSON file with step dependencies ({step: [deps]})",
)
@click.option("--tags", multiple=True, help="Tag (repeatable)")
@click.option("--is-public", is_flag=True, help="Mark the workflow public")
@click.option("--max-execution-time", type=int, default=3600, show_default=True, help="Max execution seconds")
@click.option("--max-cost-budget", type=DECIMAL, default=Decimal("0.0"), show_default=True, help="Max cost budget")
@click.option("--no-verification", is_flag=True, help="Disable verification requirements")
@click.option(
    "--verification-level",
    type=click.Choice(["basic", "full", "zero-knowledge"]),
    default="basic",
    show_default=True,
    help="Verification level",
)
@click.option("--format", type=click.Choice(["table", "json"]), default=None, help="Output format")
@click.pass_context
def create(
    ctx,
    name: str,
    description: str,
    steps_file: str,
    dependencies_file: str | None,
    tags: tuple[str, ...],
    is_public: bool,
    max_execution_time: int,
    max_cost_budget: Decimal,
    no_verification: bool,
    verification_level: str,
    format: str,
):
    """Register a workflow on the coordinator's /v1/agents/workflows registry (admin-only).

    The registry behind `workflow list|run|status|stop` — distinct from the
    agent-coordinator `aitbc agent workflow create-workflow` surface, which
    writes a different store (#4605).
    """
    fmt = resolve_output_format(ctx, format)
    steps, dependencies = _load_workflow_definition(steps_file, dependencies_file)

    config_obj = get_config()
    coordinator_url = _coordinator_url(config_obj)
    try:
        headers = _coordinator_headers(config_obj, ctx)
    except ExpiredAdminToken as e:
        abort(None, str(e))

    payload: dict[str, Any] = {
        "name": name,
        "description": description,
        "steps": steps,
        "dependencies": dependencies,
        "max_execution_time": max_execution_time,
        # max_cost_budget is money — serialize the Decimal as a string so no
        # float ever touches it (no-float-money ratchet).
        "max_cost_budget": str(max_cost_budget),
        "requires_verification": not no_verification,
        "verification_level": verification_level,
        # ``list`` is shadowed by this module's command function — use builtins.
        "tags": builtins.list(tags),
        "is_public": is_public,
    }

    try:
        response = httpx.post(
            f"{coordinator_url}/v1/agents/workflows",
            json=payload,
            headers=headers,
            timeout=15,
        )
    except httpx.HTTPError as e:
        abort(None, f"Error creating workflow: {e}")

    if response.status_code in (401, 403):
        _abort_admin_required(f"workflow create {name}", response.status_code, response.text)
    if response.status_code != 200:
        abort(None, f"Failed to create workflow: HTTP {response.status_code} — {response.text[:200]}")

    try:
        result = response.json()
    except ValueError as e:
        abort(None, f"Failed to parse workflow create response: {e}")
    if fmt == "json":
        click.echo(json.dumps(result, indent=2))
    success(f"Workflow '{name}' registered as {result.get('id', '?')}")
    click.echo(f"ID: {result.get('id', '?')}")
    click.echo(f"Run it with: aitbc workflow run --workflow-name {result.get('id', name)}")
