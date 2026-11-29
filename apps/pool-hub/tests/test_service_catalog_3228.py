"""#3228 pins — pool-hub-local service catalogue replaces /v1/registry lookups.

The services UI and HardwareValidator used to fetch service definitions from
``{coordinator_billing_url}/v1/registry``, a coordinator-api route that does not
exist. Validation and templates now read ``poolhub.services.service_catalog``.
"""

from __future__ import annotations

import pytest
from fastapi import HTTPException

from poolhub.app.routers import services as services_router
from poolhub.models import ServiceType
from poolhub.services import service_catalog


def test_catalogue_covers_every_service_type() -> None:
    ids = {service["id"] for service in service_catalog.list_services()}
    assert ids == {member.value for member in ServiceType}


def test_catalogue_entries_have_template_shape() -> None:
    for service in service_catalog.list_services():
        template = service["template"]
        assert {"config", "pricing", "capabilities", "max_concurrent"} <= set(template)
        # The UI's extractDefaultPricing accepts the dict form; a list form would
        # silently fall back to hardcoded defaults.
        assert isinstance(template["pricing"], dict)
        assert template["pricing"]


def test_get_service_returns_independent_copy() -> None:
    service = service_catalog.get_service("whisper")
    assert service is not None
    service["template"]["pricing"]["per_minute"] = 999.0
    fresh = service_catalog.get_service("whisper")
    assert fresh is not None
    assert fresh["template"]["pricing"]["per_minute"] == "0.001"


def test_get_service_unknown_returns_none() -> None:
    assert service_catalog.get_service("does-not-exist") is None


def test_template_endpoint_known_service() -> None:
    template = services_router.get_service_template("whisper")
    assert template["config"]["default_model"] == "base"


def test_template_endpoint_unknown_raises_400() -> None:
    with pytest.raises(HTTPException) as exc_info:
        services_router.get_service_template("nope")
    assert exc_info.value.status_code == 400


def test_catalog_endpoint_lists_catalogue() -> None:
    result = services_router.list_service_catalog("m-1")
    assert {service["id"] for service in result} == {member.value for member in ServiceType}
