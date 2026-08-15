"""
escalation/intervention.py
===========================
Creates and manages intervention request records.

When the stuck detector fires (or a hard_failure occurs), this module:
  1. Takes a screenshot of the current state.
  2. Writes an intervention_request.json with all context.
  3. Manages the control_owner flag (agent → human → agent).
  4. Logs what the human operator did during their session.
"""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Optional


class ControlOwner(str, Enum):
    AGENT = "agent"
    HUMAN = "human"


@dataclass
class InterventionRequest:
    """
    Full context record written when escalation is triggered.

    Designed to be read by a human operator who needs to understand
    exactly what the automation was doing and why it stopped.
    """
    request_id: str
    run_id: str
    goal: str
    current_step_id: str
    stuck_reason: str
    stuck_detail: str
    screenshot_path: str
    session_handle: str       # CDP WebSocket URL for attaching to the live session
    control_owner: ControlOwner
    timestamp: float
    final_url: str = ""
    final_page_title: str = ""
    action_history_summary: list[str] = field(default_factory=list)
    # Filled in after human hands back control
    operator_notes: str = ""
    operator_action_log: list[dict] = field(default_factory=list)
    resolved_at: Optional[float] = None
    resolution: str = ""

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["control_owner"] = self.control_owner.value
        return d


def create_intervention_request(
    run_id: str,
    goal: str,
    current_step_id: str,
    stuck_reason: str,
    stuck_detail: str,
    screenshot_path: str,
    session_handle: str,
    final_url: str = "",
    final_page_title: str = "",
    action_history_summary: Optional[list[str]] = None,
) -> InterventionRequest:
    """Create a new InterventionRequest with control_owner=human."""
    import uuid
    return InterventionRequest(
        request_id=str(uuid.uuid4())[:12],
        run_id=run_id,
        goal=goal,
        current_step_id=current_step_id,
        stuck_reason=stuck_reason,
        stuck_detail=stuck_detail,
        screenshot_path=screenshot_path,
        session_handle=session_handle,
        control_owner=ControlOwner.HUMAN,  # Immediately flip to human
        timestamp=time.time(),
        final_url=final_url,
        final_page_title=final_page_title,
        action_history_summary=action_history_summary or [],
    )


def save_intervention_request(request: InterventionRequest, evidence_dir: str | Path) -> str:
    """Save intervention request to disk and return the file path."""
    path = Path(evidence_dir) / "intervention_request.json"
    path.write_text(json.dumps(request.to_dict(), indent=2), encoding="utf-8")
    return str(path.resolve())


def load_intervention_request(path: str | Path) -> InterventionRequest:
    """Load a saved intervention request from disk."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    data["control_owner"] = ControlOwner(data.get("control_owner", "agent"))
    return InterventionRequest(**data)


def resolve_intervention(
    request: InterventionRequest,
    evidence_dir: str | Path,
    operator_notes: str = "",
    operator_action_log: Optional[list[dict]] = None,
) -> InterventionRequest:
    """
    Mark an intervention as resolved (human hands control back to agent).
    Updates the request record on disk.
    """
    request.control_owner = ControlOwner.AGENT
    request.resolved_at = time.time()
    request.operator_notes = operator_notes
    request.operator_action_log = operator_action_log or []
    request.resolution = "human_resolved"

    save_intervention_request(request, evidence_dir)
    return request
