import json
import os
from contextvars import ContextVar

from langchain.agents import create_agent
from langchain.agents.middleware import (
    ClearToolUsesEdit,
    ContextEditingMiddleware,
    SummarizationMiddleware,
    ToolErrorMiddleware,
)
from langchain_core.callbacks import BaseCallbackHandler
from langchain_openai import ChatOpenAI
from dotenv import load_dotenv
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import tool
from pydantic import BaseModel, Field

import httpx

from sheets import append_row as append_row_impl
from sheets import delete_row as delete_row_impl
from sheets import read_sheet as read_sheet_impl
from sheets import update_row as update_row_impl

load_dotenv()

WEATHER_API_KEY = os.getenv("OPENWEATHER_API_KEY")

_request_location: ContextVar[tuple[float, float] | None] = ContextVar(
    "request_location",
    default=None,
)

NEEDS_LOCATION_STATUS = "needs_location"
NEEDS_LOCATION_PAYLOAD = {
    "status": NEEDS_LOCATION_STATUS,
    "message": (
        "Browser location is not available yet. "
        "Stop tool use for this turn; the client will send coordinates next."
    ),
}


# Context management -------------------------------------------------------
# 1) Clear stale tool outputs (read_sheet dumps, weather JSON) once the prompt
#    grows past CLEAR_TOOLS_TRIGGER_TOKENS, keeping the latest few.
# 2) Summarize older turns once the thread passes either threshold, keeping
#    the most recent SUMMARY_KEEP_MESSAGES verbatim.
CLEAR_TOOLS_TRIGGER_TOKENS = int(os.getenv("CLEAR_TOOLS_TRIGGER_TOKENS", "3000"))
CLEAR_TOOLS_KEEP = int(os.getenv("CLEAR_TOOLS_KEEP", "2"))
SUMMARY_TRIGGER_TOKENS = int(os.getenv("SUMMARY_TRIGGER_TOKENS", "6000"))
SUMMARY_TRIGGER_MESSAGES = int(os.getenv("SUMMARY_TRIGGER_MESSAGES", "30"))
SUMMARY_KEEP_MESSAGES = int(os.getenv("SUMMARY_KEEP_MESSAGES", "12"))

SUMMARY_PROMPT_EXTRA = (
    "\n\nAlways preserve in the summary: any Google spreadsheet ID, tab/gid, "
    "column headers, and what rows were added, changed or deleted. "
    "Exact row contents can be re-read from the sheet, so do not copy them."
)

# Tokens spent by the summarizer for the current request (mutable holder so it
# survives LangGraph copying the context into worker threads).
_summary_tokens: ContextVar[list[int] | None] = ContextVar(
    "summary_tokens", default=None
)


def begin_summary_usage() -> None:
    _summary_tokens.set([0])


def consume_summary_usage() -> int:
    holder = _summary_tokens.get()
    _summary_tokens.set(None)
    return holder[0] if holder else 0


class _SummaryUsageCallback(BaseCallbackHandler):
    """Adds the summarizer model's token usage to the current request."""

    def on_llm_end(self, response, **kwargs):
        holder = _summary_tokens.get()
        if holder is None:
            return
        for generations in response.generations:
            for generation in generations:
                usage = getattr(
                    getattr(generation, "message", None), "usage_metadata", None
                )
                if usage:
                    holder[0] += int(usage.get("total_tokens") or 0)


def _tool_error_message(exc: Exception) -> str:
    return json.dumps(
        {
            "error": "tool_failed",
            "message": f"{type(exc).__name__}: {exc}",
        }
    )


class ConversationTitle(BaseModel):
    conversation_name: str = Field(
        description="Short 3-6 word title summarizing the chat topic"
    )


def set_request_location(
    latitude: float | None,
    longitude: float | None,
) -> None:
    if latitude is None or longitude is None:
        _request_location.set(None)
    else:
        _request_location.set((latitude, longitude))


def clear_request_location() -> None:
    _request_location.set(None)


def _parse_content(content):
    if content is None:
        return None
    if isinstance(content, dict):
        return content
    if isinstance(content, str):
        try:
            parsed = json.loads(content)
        except (json.JSONDecodeError, TypeError):
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


def _message_indicates_needs_location(content) -> bool:
    parsed = _parse_content(content)
    if parsed is None:
        return False
    return parsed.get("status") == NEEDS_LOCATION_STATUS


def _message_content(message):
    if isinstance(message, dict):
        return message.get("content")
    return getattr(message, "content", None)


def _is_human_message(message) -> bool:
    if isinstance(message, dict):
        return message.get("role") == "user" or message.get("type") == "human"
    msg_type = getattr(message, "type", None)
    return msg_type == "human"


def location_required_in_messages(messages) -> bool:
    """Only inspect the current turn (after the latest human message)."""
    if not messages:
        return False

    start = 0
    for i in range(len(messages) - 1, -1, -1):
        if _is_human_message(messages[i]):
            start = i + 1
            break

    for message in messages[start:]:
        if _message_indicates_needs_location(_message_content(message)):
            return True

    return False


def _tool_call_id(tool_call) -> str | None:
    if isinstance(tool_call, dict):
        return tool_call.get("id")
    return getattr(tool_call, "id", None)


def _tool_call_name(tool_call) -> str | None:
    if isinstance(tool_call, dict):
        return tool_call.get("name") or tool_call.get("function", {}).get("name")
    return getattr(tool_call, "name", None)


def pending_tool_call_ids(messages) -> list[tuple[str, str | None]]:
    """Return (tool_call_id, tool_name) pairs that lack a ToolMessage response."""
    answered: set[str] = set()
    for message in messages:
        if isinstance(message, ToolMessage):
            tool_call_id = getattr(message, "tool_call_id", None)
            if tool_call_id:
                answered.add(tool_call_id)
        elif isinstance(message, dict) and (
            message.get("role") == "tool" or message.get("type") == "tool"
        ):
            tool_call_id = message.get("tool_call_id")
            if tool_call_id:
                answered.add(tool_call_id)

    unresolved: list[tuple[str, str | None]] = []
    for message in messages:
        tool_calls = None
        if isinstance(message, AIMessage):
            tool_calls = message.tool_calls or []
        elif isinstance(message, dict) and (
            message.get("role") == "assistant" or message.get("type") == "ai"
        ):
            tool_calls = message.get("tool_calls") or []
        if not tool_calls:
            continue
        for tool_call in tool_calls:
            tool_call_id = _tool_call_id(tool_call)
            if tool_call_id and tool_call_id not in answered:
                unresolved.append((tool_call_id, _tool_call_name(tool_call)))

    return unresolved


def build_location_tool_messages(
    pending: list[tuple[str, str | None]],
    latitude: float | None,
    longitude: float | None,
) -> list[ToolMessage]:
    """Answer dangling tool calls so the thread is valid for the LLM again.

    get_location calls get the browser coordinates when we have them; every
    other call (or get_location without coords) gets an "interrupted" result.
    """
    has_coords = latitude is not None and longitude is not None
    messages: list[ToolMessage] = []
    for tool_call_id, tool_name in pending:
        if has_coords and (not tool_name or tool_name == "get_location"):
            content = json.dumps(
                {"latitude": str(latitude), "longitude": str(longitude)}
            )
        else:
            content = json.dumps(
                {
                    "error": "interrupted",
                    "message": (
                        "This tool call did not complete. "
                        "Retry it if it is still needed."
                    ),
                }
            )
        messages.append(
            ToolMessage(
                content=content,
                tool_call_id=tool_call_id,
                name=tool_name or "get_location",
            )
        )
    return messages


@tool
def get_weather(latitude: str, longitude: str):
    """Get weather for a given latitude and longitude"""
    if not WEATHER_API_KEY:
        return "OpenWeather API key not found"

    response = httpx.get(
        "https://api.openweathermap.org/data/2.5/weather",
        params={
            "lat": latitude,
            "lon": longitude,
            "appid": WEATHER_API_KEY,
            "units": "metric",
        },
    )
    response.raise_for_status()
    data = response.json()
    return data


@tool
def get_location():
    """Get the user's current browser coordinates.

    Call this when the user asks about weather or location without naming a city.
    If this returns status=needs_location, end the turn.
    On a later turn, if the user (or client) provides coordinates, call get_location
    again or use the provided latitude/longitude with get_weather.
    """
    coords = _request_location.get()
    if coords is None:
        return NEEDS_LOCATION_PAYLOAD

    latitude, longitude = coords
    return {
        "latitude": str(latitude),
        "longitude": str(longitude),
    }


@tool
def read_sheet():
    """Read the linked Google spreadsheet. Returns headers and all data rows.

    Each row includes `_row`, the 1-based Google Sheets row number.
    Use that number when building an A1 range for updates.
    If this returns google_not_connected, tell the user to connect Google.
    """
    return read_sheet_impl()


@tool
def append_row(values: list[str]):
    """Append one row to the linked Google spreadsheet.

    Pass cell values in header order, e.g. ["Jane Doe", "jane@example.com", "100"].
    """
    return append_row_impl(values)


@tool
def update_row(a1_range: str, values: list[str]):
    """Update cells in the linked Google spreadsheet using A1 notation.

    Example: a1_range="Sheet1!A4:C4", values=["Yash Jhav", "yash@example.com", "223"].
    Read the sheet first so the range matches the real row and columns.
    """
    return update_row_impl(a1_range, values)


@tool
def delete_row(row_number: int):
    """Delete one data row from the linked Google spreadsheet.

    row_number is the 1-based Google Sheets row from read_sheet's `_row` field.
    This removes the row and shifts rows below it up. Never delete row 1 (headers).
    Read the sheet first so the row number is correct.
    """
    return delete_row_impl(row_number)


def _summary_prompt() -> str:
    from langchain.agents.middleware.summarization import DEFAULT_SUMMARY_PROMPT

    marker = "</instructions>"
    return DEFAULT_SUMMARY_PROMPT.replace(
        marker, SUMMARY_PROMPT_EXTRA + "\n" + marker, 1
    )


def create_llm_agent(checkpointer):
    model = ChatOpenAI(model="gpt-4o-mini")
    return create_agent(
        model,
        tools=[
            get_location,
            get_weather,
            read_sheet,
            append_row,
            update_row,
            delete_row,
        ],
        debug=False,
        middleware=[
            # Turn tool exceptions into tool results so a failing tool can
            # never leave an AI tool_call without a response in the thread.
            ToolErrorMiddleware(on_error=_tool_error_message),
            ContextEditingMiddleware(
                edits=[
                    ClearToolUsesEdit(
                        trigger=CLEAR_TOOLS_TRIGGER_TOKENS,
                        keep=CLEAR_TOOLS_KEEP,
                        placeholder="[old tool output cleared; call the tool again if needed]",
                    )
                ]
            ),
            SummarizationMiddleware(
                model=ChatOpenAI(
                    model="gpt-4o-mini",
                    callbacks=[_SummaryUsageCallback()],
                ),
                trigger=[
                    ("tokens", SUMMARY_TRIGGER_TOKENS),
                    ("messages", SUMMARY_TRIGGER_MESSAGES),
                ],
                keep=("messages", SUMMARY_KEEP_MESSAGES),
                summary_prompt=_summary_prompt(),
            ),
        ],
        system_prompt=(
            "Give concise responses. "
            "When the user message includes latitude and longitude, use them "
            "directly with get_weather (or answer location questions from them). "
            "Never ask the user to type coordinates. "
            "If get_location returns status=needs_location, stop tool use for "
            "that turn only. On a later turn with coordinates available, call "
            "get_location again or use the provided coords. "
            "When a Google Sheet is linked or the user pastes a Sheets URL, "
            "use read_sheet / append_row / update_row / delete_row. Never invent "
            "spreadsheet rows. Read before update or delete. Never delete the "
            "header row. If a sheet tool returns google_not_connected, tell the "
            "user to connect with Google."
        ),
        checkpointer=checkpointer,
    )


def create_title_model():
    model = ChatOpenAI(model="gpt-4o-mini")
    return model.with_structured_output(ConversationTitle)
