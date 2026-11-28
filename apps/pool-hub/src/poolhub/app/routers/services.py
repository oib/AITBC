"""
Service configuration router for pool hub
"""

from datetime import UTC, datetime
from typing import Annotated, Any, cast

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..deps import get_db, get_miner_id, get_service_config_writer
from ...models import Miner, ServiceConfig, ServiceType
from ..schemas import ServiceConfigCreate, ServiceConfigResponse, ServiceConfigUpdate
from ...services import service_catalog

router = APIRouter(prefix="/services", tags=["services"])


@router.get("/catalog")
def list_service_catalog(_: Annotated[str, Depends(get_miner_id)]) -> list[dict[str, Any]]:
    """List the pool-hub-local service catalogue (#3228)."""
    return service_catalog.list_services()


@router.get("/", response_model=list[ServiceConfigResponse])
async def list_service_configs(
    db: Annotated[AsyncSession, Depends(get_db)], miner_id: Annotated[str, Depends(get_miner_id)]
) -> list[ServiceConfigResponse]:
    """List all service configurations for the miner"""
    stmt = select(ServiceConfig).where(ServiceConfig.miner_id == miner_id)
    result = await db.execute(stmt)
    configs = result.scalars().all()

    return [ServiceConfigResponse.model_validate(config) for config in configs]


@router.get("/{service_type}", response_model=ServiceConfigResponse)
async def get_service_config(
    service_type: str, db: Annotated[AsyncSession, Depends(get_db)], miner_id: Annotated[str, Depends(get_miner_id)]
) -> ServiceConfigResponse:
    """Get configuration for a specific service"""
    stmt = select(ServiceConfig).where(ServiceConfig.miner_id == miner_id, ServiceConfig.service_type == service_type)
    result = await db.execute(stmt)
    config = result.scalar_one_or_none()

    if not config:
        # Return default config
        return ServiceConfigResponse(
            service_type=service_type,
            enabled=False,
            config={},
            pricing={},
            capabilities=[],
            max_concurrent=1,
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
        )

    return ServiceConfigResponse.model_validate(config)


@router.post("/{service_type}", response_model=ServiceConfigResponse)
async def create_or_update_service_config(
    service_type: str,
    config_data: ServiceConfigCreate,
    db: Annotated[AsyncSession, Depends(get_db)],
    miner_id: Annotated[str, Depends(get_service_config_writer)],
) -> ServiceConfigResponse:
    """Create or update service configuration"""
    # Validate service type
    if service_type not in [s.value for s in ServiceType]:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Invalid service type: {service_type}")

    # Check if config exists
    stmt = select(ServiceConfig).where(ServiceConfig.miner_id == miner_id, ServiceConfig.service_type == service_type)
    result = await db.execute(stmt)
    existing = result.scalar_one_or_none()

    if existing:
        # Update existing
        existing.enabled = config_data.enabled
        existing.config = config_data.config
        existing.pricing = config_data.pricing
        existing.capabilities = config_data.capabilities
        existing.max_concurrent = config_data.max_concurrent
        await db.commit()
        await db.refresh(existing)
        config = existing
    else:
        # Create new. A concurrent POST for the same miner+service_type can
        # win the insert race; uq_service_config_miner_type then rejects this
        # commit — fall back to the update path on the surviving row (#1397).
        config = ServiceConfig(
            miner_id=miner_id,
            service_type=service_type,
            enabled=config_data.enabled,
            config=config_data.config,
            pricing=config_data.pricing,
            capabilities=config_data.capabilities,
            max_concurrent=config_data.max_concurrent,
        )
        db.add(config)
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            result = await db.execute(stmt)
            existing = result.scalar_one_or_none()
            if existing is None:
                # Not the uniqueness race (e.g. miner FK violation) — surface
                # the original integrity error rather than a lookup failure.
                raise
            existing.enabled = config_data.enabled
            existing.config = config_data.config
            existing.pricing = config_data.pricing
            existing.capabilities = config_data.capabilities
            existing.max_concurrent = config_data.max_concurrent
            await db.commit()
            await db.refresh(existing)
            config = existing
        else:
            await db.refresh(config)

    return ServiceConfigResponse.model_validate(config)


@router.patch("/{service_type}", response_model=ServiceConfigResponse)
async def patch_service_config(
    service_type: str,
    config_data: ServiceConfigUpdate,
    db: Annotated[AsyncSession, Depends(get_db)],
    miner_id: Annotated[str, Depends(get_service_config_writer)],
) -> ServiceConfigResponse:
    """Partially update service configuration"""
    stmt = select(ServiceConfig).where(ServiceConfig.miner_id == miner_id, ServiceConfig.service_type == service_type)
    result = await db.execute(stmt)
    config = result.scalar_one_or_none()

    if not config:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Service configuration not found")

    # Update only provided fields
    if config_data.enabled is not None:
        config.enabled = config_data.enabled
    if config_data.config is not None:
        config.config = config_data.config
    if config_data.pricing is not None:
        config.pricing = config_data.pricing
    if config_data.capabilities is not None:
        config.capabilities = config_data.capabilities
    if config_data.max_concurrent is not None:
        config.max_concurrent = config_data.max_concurrent

    await db.commit()
    await db.refresh(config)

    return ServiceConfigResponse.model_validate(config)


@router.delete("/{service_type}")
async def delete_service_config(
    service_type: str,
    db: Annotated[AsyncSession, Depends(get_db)],
    miner_id: Annotated[str, Depends(get_service_config_writer)],
) -> dict[str, Any]:
    """Delete service configuration"""
    stmt = select(ServiceConfig).where(ServiceConfig.miner_id == miner_id, ServiceConfig.service_type == service_type)
    result = await db.execute(stmt)
    config = result.scalar_one_or_none()

    if not config:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Service configuration not found")

    await db.delete(config)
    await db.commit()

    return {"message": f"Service configuration for {service_type} deleted"}


@router.get("/templates/{service_type}")
def get_service_template(service_type: str) -> dict[str, Any]:
    """Get default configuration template for a service"""
    service = service_catalog.get_service(service_type)
    if service is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Unknown service type: {service_type}")

    return cast(dict[str, Any], service["template"])


@router.post("/validate/{service_type}")
async def validate_service_config(
    service_type: str,
    config_data: dict[str, Any],
    db: Annotated[AsyncSession, Depends(get_db)],
    miner_id: Annotated[str, Depends(get_service_config_writer)],
) -> dict[str, Any]:
    """Validate service configuration against miner capabilities"""
    # Get miner info
    stmt = select(Miner).where(Miner.miner_id == miner_id)
    result = await db.execute(stmt)
    miner = result.scalar_one_or_none()

    if not miner:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Miner not found")

    # The nested "config" object drives every field read below — a non-dict
    # value (string, list, number) used to crash on .get() with a 500 (#3215).
    nested = config_data.get("config")
    if nested is not None and not isinstance(nested, dict):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="'config' must be an object",
        )
    config = nested if isinstance(nested, dict) else {}

    # Validate based on service type
    validation_result: dict[str, Any] = {"valid": True, "warnings": [], "errors": []}
    _apply_service_rules(service_type, config, miner, validation_result)

    return validation_result


def _apply_service_rules(service_type: str, config: dict[str, Any], miner: Miner, result: dict[str, Any]) -> None:
    """Per-service-type capability checks for ``validate_service_config``.

    Extracted to keep the route under the c901 complexity ceiling (#3215);
    every leaf read is type-guarded so malformed config values warn-or-skip
    instead of crashing the route with a 500.
    """
    if service_type == "stable_diffusion":
        # Check VRAM requirements
        max_resolution = config.get("max_resolution", "1024x1024")
        if isinstance(max_resolution, str) and "4K" in max_resolution and miner.gpu_vram_gb < 16:
            result["warnings"].append("4K resolution requires at least 16GB VRAM")

        if miner.gpu_vram_gb < 8:
            result["errors"].append("Stable Diffusion requires at least 8GB VRAM")
            result["valid"] = False

    elif service_type == "llm_inference":
        # Check model size vs VRAM
        models = config.get("models", [])
        if isinstance(models, list):
            for model in models:
                if isinstance(model, str) and "70b" in model.lower() and miner.gpu_vram_gb < 64:
                    result["warnings"].append(f"{model} requires 64GB VRAM")

    elif service_type == "blender":
        # Check if GPU is supported
        engine = config.get("default_engine", "cycles")
        gpu_tag = miner.tags.get("gpu", "") if isinstance(miner.tags, dict) else ""
        if engine == "cycles" and isinstance(gpu_tag, str) and "nvidia" not in gpu_tag.lower():
            result["warnings"].append("Cycles engine works best with NVIDIA GPUs")
