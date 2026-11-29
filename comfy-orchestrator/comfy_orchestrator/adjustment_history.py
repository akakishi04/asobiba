"""Bounded, in-memory revision journal for one image-adjustment window.

Assets are immutable files in the draft's private temporary directory. The
journal keeps paths, not redundant image copies; the directory is removed
only when the window closes.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass
from pathlib import Path

from .parameters import OrchestratorError


@dataclass(frozen=True)
class AdjustmentState:
    workflow_id: str
    parameters: dict
    assets: dict
    context: dict
    base_image: Path
    base_name: str
    report: dict | None

    @classmethod
    def capture(cls, draft):
        return cls(draft.workflow_id, copy.deepcopy(draft.parameters),
                   dict(draft.assets), copy.deepcopy(draft.context),
                   draft.base_image, draft.base_name, copy.deepcopy(draft.report))


class AdjustmentHistory:
    LIMIT = 100

    def __init__(self, state):
        self.original = state
        self.entries = [("開始", state)]
        self.position = 0

    def record(self, label, state):
        if state == self.entries[self.position][1]:
            return False
        del self.entries[self.position + 1:]
        self.entries.append((label, state))
        if len(self.entries) > self.LIMIT:
            del self.entries[:len(self.entries) - self.LIMIT]
        self.position = len(self.entries) - 1
        return True

    def move(self, index, restore):
        if type(index) is not int or not 0 <= index < len(self.entries):
            raise OrchestratorError("選択した調整履歴は存在しません")
        # A failed validation cannot advance the cursor.
        restore(self.entries[index][1])
        self.position = index
