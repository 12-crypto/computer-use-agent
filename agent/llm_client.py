"""
agent/llm_client.py
===================
Wraps Anthropic's Messages API with structured tool-calling for the discovery loop.

The LLM is given:
  - The current page state (ARIA tree + URL + title)
  - The overall goal
  - The action history so far
  - A set of tools it can call (one action at a time)

It returns a single AgentAction. The executor in actor.py then performs it.

Design notes:
- Only one action is returned per call — this makes the transcript readable and
  each decision independently debuggable.
- The LLM's reasoning is captured in AgentAction.reasoning for the evidence log.
- We never execute reasoning — only the structured tool call.
"""

from __future__ import annotations

import json
import os
from typing import Any, Optional

import anthropic

from artifact.schema import AgentAction, AgentActionKind, LocatorStrategy, LocatorStrategyKind

# Tool definitions sent to the API — one per action type the agent can take
DISCOVERY_TOOLS: list[dict[str, Any]] = [
    {
        "name": "navigate",
        "description": "Navigate the browser to a specific URL.",
        "input_schema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "The full URL to navigate to"},
                "reasoning": {"type": "string", "description": "Why this navigation is needed"},
            },
            "required": ["url", "reasoning"],
        },
    },
    {
        "name": "click",
        "description": "Click on an element on the page. Prefer role+name identification.",
        "input_schema": {
            "type": "object",
            "properties": {
                "role": {"type": "string", "description": "ARIA role of the element (e.g. 'button', 'link', 'option')"},
                "name": {"type": "string", "description": "Accessible name of the element"},
                "fallback_text": {"type": "string", "description": "Visible text of the element if role/name are insufficient"},
                "reasoning": {"type": "string", "description": "Why this click is the right next action"},
            },
            "required": ["reasoning"],
        },
    },
    {
        "name": "type",
        "description": "Type text into a form field. Identify the field by its label or role.",
        "input_schema": {
            "type": "object",
            "properties": {
                "label": {"type": "string", "description": "The visible label of the input field"},
                "role": {"type": "string", "description": "ARIA role (usually 'textbox' or 'spinbutton')"},
                "name": {"type": "string", "description": "Accessible name of the field"},
                "value": {"type": "string", "description": "Text to type into the field"},
                "reasoning": {"type": "string", "description": "Why this value is being typed here"},
            },
            "required": ["value", "reasoning"],
        },
    },
    {
        "name": "select",
        "description": "Select an option from a dropdown/combobox element.",
        "input_schema": {
            "type": "object",
            "properties": {
                "label": {"type": "string", "description": "The visible label of the select field"},
                "role": {"type": "string", "description": "ARIA role (usually 'combobox' or 'listbox')"},
                "name": {"type": "string", "description": "Accessible name of the select element"},
                "option_value": {"type": "string", "description": "The option value or visible text to select"},
                "reasoning": {"type": "string", "description": "Why this option is being selected"},
            },
            "required": ["option_value", "reasoning"],
        },
    },
    {
        "name": "wait",
        "description": "Wait for a condition to be true before proceeding.",
        "input_schema": {
            "type": "object",
            "properties": {
                "condition": {"type": "string", "description": "What to wait for (e.g. 'page to load', 'element to appear')"},
                "duration_ms": {"type": "integer", "description": "How long to wait in milliseconds (max 10000)"},
                "reasoning": {"type": "string", "description": "Why a wait is needed here"},
            },
            "required": ["condition", "reasoning"],
        },
    },
    {
        "name": "extract",
        "description": "Extract text or data from the current page.",
        "input_schema": {
            "type": "object",
            "properties": {
                "field_name": {"type": "string", "description": "Name to give this extracted value"},
                "role": {"type": "string", "description": "ARIA role of the element to extract from"},
                "name": {"type": "string", "description": "Accessible name of the element"},
                "fallback_selector": {"type": "string", "description": "CSS selector as fallback"},
                "reasoning": {"type": "string", "description": "Why this value is being extracted"},
            },
            "required": ["field_name", "reasoning"],
        },
    },
    {
        "name": "done",
        "description": "Signal that the goal has been fully achieved. Use only when the success condition is clearly met.",
        "input_schema": {
            "type": "object",
            "properties": {
                "summary": {"type": "string", "description": "Description of what was accomplished"},
                "reasoning": {"type": "string", "description": "Why the goal is considered complete"},
            },
            "required": ["summary", "reasoning"],
        },
    },
    {
        "name": "escalate",
        "description": "Signal that the agent is stuck and cannot proceed. Use when no action would make progress.",
        "input_schema": {
            "type": "object",
            "properties": {
                "reason": {"type": "string", "description": "Why the agent cannot continue"},
                "reasoning": {"type": "string", "description": "What was attempted and why it failed"},
            },
            "required": ["reason", "reasoning"],
        },
    },
]


def call_llm(
    goal: str,
    page_state: dict,
    action_history: list[dict],
    system_prompt: Optional[str] = None,
    model: str = "claude-opus-4-5",
    api_key: Optional[str] = None,
) -> AgentAction:
    """
    Call the Anthropic API and return a single structured AgentAction.

    Args:
        goal: The overall task the agent is trying to accomplish.
        page_state: Current observation from observer.get_page_state().
        action_history: List of previous (action, result) dicts in this run.
        system_prompt: Optional override for the system prompt.
        model: Claude model identifier.
        api_key: Anthropic API key (defaults to ANTHROPIC_API_KEY env var).

    Returns:
        AgentAction: The LLM's chosen next action.
    """
    client = anthropic.Anthropic(api_key=api_key or os.environ.get("ANTHROPIC_API_KEY"))

    if system_prompt is None:
        system_prompt = _build_system_prompt()

    user_message = _build_user_message(goal, page_state, action_history)

    response = client.messages.create(
        model=model,
        max_tokens=1024,
        system=system_prompt,
        tools=DISCOVERY_TOOLS,
        tool_choice={"type": "any"},  # Force a tool call — never plain text
        messages=[{"role": "user", "content": user_message}],
    )

    return _parse_response(response)


def _build_system_prompt() -> str:
    return """You are a UI automation discovery agent. Your job is to observe a web application's
accessibility tree and determine the next single action to take to accomplish a given goal.

Rules:
1. Call exactly one tool per turn — the one best action to take right now.
2. Prefer semantic identification: use role+name to identify elements (from the accessibility tree).
3. Never skip steps — verify each action's result before proceeding.
4. If you see a confirmation or success message matching the goal, call `done`.
5. If you are stuck (same page, no progress after 2 attempts at the same action), call `escalate`.
6. Always provide clear reasoning for every action — this becomes the evidence log.
7. Do not interact with elements that are disabled.
8. For form fields, always clear before typing if they might have existing content.

You are automating ParaBank (https://parabank.parasoft.com), a banking demo application.
Credentials: username=john, password=demo."""


def _build_user_message(goal: str, page_state: dict, action_history: list[dict]) -> str:
    history_str = ""
    if action_history:
        recent = action_history[-5:]  # Last 5 steps for context
        history_lines = []
        for i, entry in enumerate(recent):
            history_lines.append(
                f"Step {entry.get('step_num', i+1)}: [{entry.get('action')}] → {entry.get('result', 'ok')}"
            )
        history_str = "\n\nPrevious actions (last 5):\n" + "\n".join(history_lines)

    return f"""Goal: {goal}

Current page:
  URL: {page_state.get('url', 'unknown')}
  Title: {page_state.get('title', 'unknown')}

Accessibility tree:
{page_state.get('accessibility_tree', '[empty]')}
{history_str}

What is the single best next action to take to make progress toward the goal?"""


def _parse_response(response: anthropic.types.Message) -> AgentAction:
    """Parse the Anthropic API response into a typed AgentAction."""
    # Find the first tool_use block
    tool_use = None
    for block in response.content:
        if block.type == "tool_use":
            tool_use = block
            break

    if not tool_use:
        # Fallback: if no tool call (shouldn't happen with tool_choice=any)
        return AgentAction(
            kind=AgentActionKind.ESCALATE,
            reasoning="LLM returned no tool call",
            message="No tool call in response",
        )

    tool_name = tool_use.name
    inputs = tool_use.input

    reasoning = inputs.get("reasoning", "")

    if tool_name == "navigate":
        return AgentAction(
            kind=AgentActionKind.NAVIGATE,
            value=inputs["url"],
            reasoning=reasoning,
        )

    elif tool_name == "click":
        locator = None
        if inputs.get("role") or inputs.get("name"):
            locator = LocatorStrategy(
                kind=LocatorStrategyKind.ROLE,
                role=inputs.get("role", "button"),
                name=inputs.get("name", inputs.get("fallback_text", "")),
            )
        return AgentAction(
            kind=AgentActionKind.CLICK,
            target_description=inputs.get("name") or inputs.get("fallback_text", "unknown element"),
            locator_hint=locator,
            reasoning=reasoning,
        )

    elif tool_name == "type":
        locator = None
        if inputs.get("label"):
            locator = LocatorStrategy(
                kind=LocatorStrategyKind.LABEL,
                name=inputs["label"],
            )
        elif inputs.get("role") and inputs.get("name"):
            locator = LocatorStrategy(
                kind=LocatorStrategyKind.ROLE,
                role=inputs["role"],
                name=inputs["name"],
            )
        return AgentAction(
            kind=AgentActionKind.TYPE,
            target_description=inputs.get("label") or inputs.get("name", "input field"),
            locator_hint=locator,
            value=inputs["value"],
            reasoning=reasoning,
        )

    elif tool_name == "select":
        locator = None
        if inputs.get("label"):
            locator = LocatorStrategy(
                kind=LocatorStrategyKind.LABEL,
                name=inputs["label"],
            )
        return AgentAction(
            kind=AgentActionKind.SELECT,
            target_description=inputs.get("label") or inputs.get("name", "select field"),
            locator_hint=locator,
            value=inputs["option_value"],
            reasoning=reasoning,
        )

    elif tool_name == "wait":
        return AgentAction(
            kind=AgentActionKind.WAIT,
            target_description=inputs.get("condition", ""),
            value=str(inputs.get("duration_ms", 2000)),
            reasoning=reasoning,
        )

    elif tool_name == "extract":
        locator = None
        if inputs.get("role") and inputs.get("name"):
            locator = LocatorStrategy(
                kind=LocatorStrategyKind.ROLE,
                role=inputs["role"],
                name=inputs["name"],
            )
        return AgentAction(
            kind=AgentActionKind.EXTRACT,
            target_description=inputs["field_name"],
            locator_hint=locator,
            value=inputs["field_name"],
            reasoning=reasoning,
        )

    elif tool_name == "done":
        return AgentAction(
            kind=AgentActionKind.DONE,
            message=inputs.get("summary", "Goal complete"),
            reasoning=reasoning,
        )

    elif tool_name == "escalate":
        return AgentAction(
            kind=AgentActionKind.ESCALATE,
            message=inputs.get("reason", "Agent stuck"),
            reasoning=reasoning,
        )

    else:
        return AgentAction(
            kind=AgentActionKind.ESCALATE,
            reasoning=f"Unknown tool returned: {tool_name}",
            message=f"Unrecognized tool: {tool_name}",
        )
