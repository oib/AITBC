from . import (
    agent_auth,
    agents,
    ai,
    alerts,
    auth,
    coin_requests,
    consensus,
    health,
    keys,
    messages,
    monitoring,
    tasks,
    users,
    websocket,
    workflow,
)

ROUTERS = [
    agents.router,
    tasks.router,
    messages.router,
    keys.router,
    ai.router,
    consensus.router,
    auth.router,
    agent_auth.router,
    users.router,
    monitoring.router,
    alerts.router,
    workflow.router,
    websocket.router,
    coin_requests.router,
]

__all__ = ["ROUTERS"]
