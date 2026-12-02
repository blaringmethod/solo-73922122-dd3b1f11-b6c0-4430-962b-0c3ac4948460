"""FastAPI request models (with OpenAPI examples for the /docs demo)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class ShadeIn(BaseModel):
    name: str = Field(min_length=1, max_length=120, examples=["顶罩"])


class PanelIn(BaseModel):
    name: str = Field(min_length=1, max_length=120, examples=["P1"])


class BlockIn(BaseModel):
    shade: str = Field(min_length=1, examples=["内罩"])
    target_type: Literal["shade", "panel"] = Field(examples=["panel"])
    target: str = Field(min_length=1, examples=["P1"])


class DioramaCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120, examples=["老街夜景"])
    shades: list[ShadeIn]
    panels: list[PanelIn]
    blocks: list[BlockIn] = []

    model_config = {
        "json_schema_extra": {
            "examples": [
                {
                    "name": "老街夜景",
                    "shades": [
                        {"name": "顶罩"},
                        {"name": "侧板"},
                        {"name": "内罩"},
                        {"name": "店招罩"},
                    ],
                    "panels": [{"name": "P1"}, {"name": "P2"}, {"name": "P3"}],
                    "blocks": [
                        {"shade": "顶罩", "target_type": "shade", "target": "侧板"},
                        {"shade": "侧板", "target_type": "shade", "target": "内罩"},
                        {"shade": "内罩", "target_type": "panel", "target": "P1"},
                        {"shade": "店招罩", "target_type": "panel", "target": "P3"},
                    ],
                }
            ]
        }
    }


class BrokenPanelsIn(BaseModel):
    panels: list[str] = Field(min_length=1, examples=[["P3"]])


class ReportIn(BaseModel):
    # Accepted for audit value; the authoritative effects come from the plan.
    note: str | None = Field(default=None, max_length=500, examples=["灯片换好"])
