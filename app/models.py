"""FastAPI request models (with OpenAPI examples for the /docs demo)."""

from __future__ import annotations

from typing import Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field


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


# ---------------------------------------------------------------- spare parts
class SparePartIn(BaseModel):
    """One spare piece: its unique serial and the panel(s) it can replace."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    part_no: str = Field(
        min_length=1,
        max_length=120,
        validation_alias=AliasChoices(
            "part_no", "partNo", "part_code", "partCode", "serial",
            "serial_no", "serialNo", "spare_no", "spareNo", "code", "number",
        ),
        examples=["BJ-01"],
    )
    panel: str | None = Field(
        default=None,
        max_length=120,
        validation_alias=AliasChoices(
            "panel", "panel_name", "panelName", "lamp_panel", "target_panel",
            "lamp", "slide", "lamp_slide",
        ),
        examples=["P1"],
    )
    panels: list[str] | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "panels", "compatible_panels", "compatiblePanels", "compatible"
        ),
        examples=[["P1", "P3"]],
    )


class SpareTableIn(BaseModel):
    """Register the one spare-parts table of a diorama (batch, atomic)."""

    model_config = ConfigDict(
        populate_by_name=True,
        extra="ignore",
        json_schema_extra={
            "examples": [
                {
                    "parts": [
                        {"part_no": "BJ-A", "panels": ["P1", "P2", "P3"]},
                        {"part_no": "BJ-B", "panel": "P1"},
                        {"part_no": "BJ-C", "panel": "P2"},
                        {"part_no": "BJ-D", "panel": "P3"},
                    ]
                }
            ]
        },
    )

    parts: list[SparePartIn] = Field(
        min_length=1,
        validation_alias=AliasChoices("parts", "items", "spare_parts", "entries"),
    )


class SpareAllocationIn(BaseModel):
    """申领 one spare for a single broken panel; returns the preassigned no."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    panel: str = Field(
        min_length=1,
        max_length=120,
        validation_alias=AliasChoices(
            "panel", "panel_name", "panelName", "lamp_panel", "target_panel",
            "lamp", "slide", "lamp_slide",
        ),
        examples=["P3"],
    )
    note: str | None = Field(default=None, max_length=500, examples=["追加坏片，申领备件"])


class SpareReassignIn(BaseModel):
    """Run a minimal-change 调件 over all outstanding 申领."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    note: str | None = Field(default=None, max_length=500, examples=["按入账顺序重配"])


class SpareClaimIn(BaseModel):
    """领件: the crew hands over a specific serial for a specific panel."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    panel: str = Field(
        min_length=1,
        max_length=120,
        validation_alias=AliasChoices(
            "panel", "panel_name", "panelName", "lamp_panel", "target_panel",
            "lamp", "slide", "lamp_slide",
        ),
        examples=["P1"],
    )
    part_no: str = Field(
        min_length=1,
        max_length=120,
        validation_alias=AliasChoices(
            "part_no", "partNo", "part_code", "partCode", "serial",
            "serial_no", "serialNo", "spare_no", "spareNo", "code", "number",
        ),
        examples=["BJ-B"],
    )
    note: str | None = Field(default=None, max_length=500, examples=["师傅已领走"])
