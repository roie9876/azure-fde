from typing import Literal

from pydantic import BaseModel, ConfigDict


class Component(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    title: str


class Checklist(Component):
    type: Literal["checklist"]
    items: list[str]


class Table(Component):
    type: Literal["table"]
    columns: list[str]
    rows: list[list[str]]


class Draft(Component):
    type: Literal["draft"]
    text: str


class InputField(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    label: str
    choices: list[str]


class Form(Component):
    type: Literal["form"]
    fields: list[InputField]


Block = Checklist | Table | Draft | Form
Style = Literal["adaptive", "concise", "detailed", "text"]


def labels(values: list[str], limit: int, width: int) -> bool:
    return (0 < len(values) <= limit and len(set(values)) == len(values)
            and all(0 < len(value) <= width for value in values))


def valid(block: Block) -> bool:
    if not 0 < len(block.title) <= 100:
        return False
    if isinstance(block, Checklist):
        return labels(block.items, 24, 320)
    if isinstance(block, Table):
        return (labels(block.columns, 8, 80) and 0 < len(block.rows) <= 24
                and all(len(row) == len(block.columns) and all(len(cell) <= 500 for cell in row)
                        for row in block.rows))
    if isinstance(block, Draft):
        return 0 < len(block.text) <= 8000
    return (labels([field.label for field in block.fields], 6, 160)
            and all(not field.choices or labels(field.choices, 10, 100) for field in block.fields))


def build_blocks(blocks: list[Block], history: list[dict]) -> list[dict]:
    if len(blocks) > 3 or any(not valid(block) for block in blocks):
        raise ValueError("Invalid view. Simplify the data, use rectangular tables, or return just text.")
    previous = [block for turn in history for block in turn.get("blocks", [])]
    output = []
    for block in blocks:
        data = block.model_dump()
        if isinstance(block, Checklist):
            earlier = next((old for old in reversed(previous) if old["type"] == "checklist"
                            and old["title"] == block.title), None)
            checked = earlier["checked"] if earlier else []
            data["checked"] = [label for label in block.items if label in checked]
        output.append(data)
    return output