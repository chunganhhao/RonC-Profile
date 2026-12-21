from __future__ import annotations

from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from ...core.logging import get_logger
from ...core.strings import get_string
from ...services.browser.process import host_supports_headed
from ...services.warming.scheduler import (
    WARMING_PRESETS,
    WarmingStopTimeout,
    WarmingTaskNotFound,
    list_warming_scenarios,
    normalize_warming_steps,
)
from ..dependencies import (
    get_browser_launcher,
    get_event_bus,
    get_profile_manager,
    get_warming_scheduler,
)
from ..helpers import require_encodable

if TYPE_CHECKING:
    from ...core.events import EventBus
    from ...interfaces import IBrowserLauncher, IProfileManager
    from ...services.warming.scheduler import WarmingSchedulerService

router = APIRouter(prefix="/warming", tags=["warming"])
logger = get_logger("api.warming")


class WarmingCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)
    profile_names: list[str] = Field(..., min_length=1)
    preset: str = "youtube_trust"
    custom_urls: list[str] = Field(default_factory=list)
    script_steps: list[dict[str, Any]] | None = None
    duration_minutes: int = Field(default=3, ge=1, le=60)
    schedule_time: str = ""
    repeat_daily: bool = True
    enabled: bool = True
    headless: bool | None = None


@router.get("/tasks")
def list_warming_tasks(
    ws: WarmingSchedulerService = Depends(get_warming_scheduler),
) -> dict:
    tasks = []
    for t in ws.list_tasks():
        item = t.to_dict()
        if prog := ws.live_progress(t.id):
            item["live_progress"] = prog
        tasks.append(item)
    return {
        "tasks": tasks,
        "presets": list(WARMING_PRESETS.keys()),
        "scenarios": list_warming_scenarios(),
        "host_supports_headed": host_supports_headed(),
    }


@router.post("/tasks", status_code=201)
def create_warming_task(
    body: WarmingCreateRequest,
    ws: WarmingSchedulerService = Depends(get_warming_scheduler),
    eb: EventBus = Depends(get_event_bus),
) -> dict:
    # script_steps are checked, with their own message, by normalize_warming_steps.
    require_encodable(body.model_dump(exclude={"script_steps"}))
    if body.preset not in WARMING_PRESETS:
        raise HTTPException(status_code=400, detail=get_string("warming_unknown_preset"))
    normalized_steps: list[dict[str, Any]] | None = None
    if body.preset == "script":
        try:
            normalized_steps = normalize_warming_steps(
                body.script_steps if body.script_steps is not None else []
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"Invalid warming script: {exc}") from exc
    elif body.script_steps:
        raise HTTPException(status_code=400, detail="script_steps requires preset='script'")

    task = ws.add_task(
        name=body.name,
        profile_names=body.profile_names,
        preset=body.preset,
        custom_urls=body.custom_urls,
        script_steps=normalized_steps,
        duration_minutes=body.duration_minutes,
        schedule_time=body.schedule_time,
        repeat_daily=body.repeat_daily,
        enabled=body.enabled,
        headless=body.headless,
    )
    if task is None:
        raise HTTPException(
            status_code=400,
            detail="Invalid warming task (check schedule_time HH:MM, profile_names, or custom URLs)",
        )
    eb.emit()
    return task.to_dict()


@router.post("/tasks/{task_id}/run")
def run_warming_task(
    task_id: str,
    ws: WarmingSchedulerService = Depends(get_warming_scheduler),
    pm: IProfileManager = Depends(get_profile_manager),
    bl: IBrowserLauncher = Depends(get_browser_launcher),
    eb: EventBus = Depends(get_event_bus),
) -> dict:
    try:
        started = ws.run_task_async(task_id, pm, bl, on_update=eb.emit, require_exists=True)
    except WarmingTaskNotFound as exc:
        raise HTTPException(status_code=404, detail="Warming task not found") from exc
    except OSError as exc:
        logger.exception("Could not save warming task start")
        raise HTTPException(status_code=500, detail="Could not save warming task start") from exc
    return {"started": started, "task_id": task_id}


@router.post("/tasks/{task_id}/stop")
def stop_warming_task(
    task_id: str,
    ws: WarmingSchedulerService = Depends(get_warming_scheduler),
    eb: EventBus = Depends(get_event_bus),
) -> dict:
    try:
        stopped = ws.stop_task(task_id)
    except WarmingStopTimeout as exc:
        raise HTTPException(
            status_code=504, detail="Warming task is still stopping in another process"
        ) from exc
    if not stopped:
        raise HTTPException(status_code=404, detail="Warming task not found")
    eb.emit()
    return {"stopped": True, "task_id": task_id}


@router.delete("/tasks/{task_id}")
def delete_warming_task(
    task_id: str,
    ws: WarmingSchedulerService = Depends(get_warming_scheduler),
    eb: EventBus = Depends(get_event_bus),
) -> dict:
    if not ws.delete_task(task_id):
        raise HTTPException(status_code=404, detail="Warming task not found")
    eb.emit()
    return {"deleted": task_id}
