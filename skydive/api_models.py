"""Pydantic request models for the MLXLocalSkydive HTTP API."""
from __future__ import annotations

from typing import Any, Optional

from pydantic import BaseModel


class TaskRequest(BaseModel):
    goal: str = ""
    speak_ack: bool = True
    max_steps: int = 6
    barge_in: bool = True
    sync: bool = False


class ConfirmRequest(BaseModel):
    confirm_id: str = ""
    approve: bool


class KillRequest(BaseModel):
    reason: str = "HUD kill-switch triggered"


class PauseRequest(BaseModel):
    reason: str = "Physical mouse/keyboard takeover"


class PlannerRunRequest(BaseModel):
    goal: str = ""
    app: str = ""
    max_steps: Optional[int] = None
    sync: bool = False


class InterpreterRequest(BaseModel):
    enabled: bool
    target_language: str = "en"


class BusDelegateRequest(BaseModel):
    action: str = "new"
    goal: str = ""
    task_id: str = ""
    mode: str = "planner"
    app: str = ""
    max_steps: int = 6
    answer: str = ""
    workdir: str = ""


class BusAnswerRequest(BaseModel):
    answer: str
    question_id: str = ""


class MemoryCreateRequest(BaseModel):
    content: str = ""
    category: str = "fact"
    tags: str = ""
    importance: int = 3
    key: str = ""
    value: str = ""


class MCPCallRequest(BaseModel):
    server: str
    tool: str
    args: dict[str, Any] = {}


class MCPServerCreateRequest(BaseModel):
    name: str
    command: str
    args: list[str] = []
    env: dict[str, str] = {}


class ScheduleCreateRequest(BaseModel):
    kind: str = "reminder"
    text: str
    delay_s: float = 0.0
    fire_at: float = 0.0
    interval_s: float = 0.0
    mode: str = "planner"


class LeanModeRequest(BaseModel):
    enabled: bool


class EcoModeRequest(BaseModel):
    enabled: bool
    idle_after_s: Optional[float] = None


class OpenPermissionRequest(BaseModel):
    kind: str
