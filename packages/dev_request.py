"""REQ-DEV-003/005: strict text/function request shared with the code gateway."""

import json
from typing import Any, Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator
from packages.dev_format import check_schema


# Client agents (coding assistants with many connected tool servers) send long
# tool descriptions and many tools; the whole request stays bounded by the
# request size limit of the edge. OpenAI accepts 128 tools per request.
MAX_TOOLS = 128
TOOL_DESCRIPTION_CHARS = 200_000


ARGUMENTS_CHARS = 65536


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class JsonSchema(Strict):
    name: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    schema_: dict[str, Any] = Field(alias="schema")
    strict: bool = False
    description: str | None = None

    @model_validator(mode="after")
    def supported(self) -> "JsonSchema":
        check_schema(self.schema_)
        return self


class ResponseFormat(Strict):
    type: Literal["text", "json_object", "json_schema"]
    json_schema: JsonSchema | None = None

    @model_validator(mode="after")
    def shape(self) -> "ResponseFormat":
        if (self.type == "json_schema") != (self.json_schema is not None):
            raise ValueError("invalid_response_format")
        if self.type != "json_schema" and "json_schema" in self.model_fields_set:
            raise ValueError("invalid_response_format")
        return self


UNPARSED_ARGUMENTS_KEY = "unparsed_arguments"


def history_arguments(text: str) -> str:
    """A past tool call's arguments, as the JSON object providers require.

    The OpenAI API accepts any string here: a model turn cut by its output
    limit leaves a call whose arguments end mid-string, and clients such as
    Codex send that call back with the next request. Refusing the request
    ended agent runs (API client report, 2026-12-07). Arguments that are not
    a JSON object are kept, as text, inside one.
    """
    try:
        value = json.loads(text)
        if isinstance(value, dict):
            json.dumps(value, allow_nan=False)
            return text
    except ValueError:
        pass
    wrapped = json.dumps({UNPARSED_ARGUMENTS_KEY: text}, ensure_ascii=False)
    while len(wrapped) > ARGUMENTS_CHARS:
        text = text[: len(text) - (len(wrapped) - ARGUMENTS_CHARS) - 1]
        wrapped = json.dumps({UNPARSED_ARGUMENTS_KEY: text}, ensure_ascii=False)
    return wrapped


class Function(Strict):
    name: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    description: str = Field(default="", max_length=TOOL_DESCRIPTION_CHARS)
    parameters: dict[str, Any]
    strict: bool = False


class Tool(Strict):
    type: Literal["function"] = "function"
    function: Function


class CallFunction(Strict):
    name: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    arguments: str = Field(max_length=ARGUMENTS_CHARS)


class Call(Strict):
    id: str = Field(min_length=1, max_length=200)
    type: Literal["function"] = "function"
    function: CallFunction


class Message(Strict):
    role: Literal["system", "user", "assistant", "tool"]
    content: str | None = None
    tool_calls: list[Call] = Field(default_factory=list, max_length=MAX_TOOLS)
    tool_call_id: str | None = None
    name: str | None = Field(default=None, max_length=64)
    # The model's reasoning before this message, from a Responses reasoning item. Left out
    # of every dump: only the API route adds it back, in the shape of each provider.
    reasoning_content: str | None = Field(default=None, exclude=True)


class Sampling(Strict):
    """Sampling options forwarded to the provider (OpenAI and Anthropic names)."""

    top_p: float | None = Field(default=None, ge=0, le=1)
    top_k: int | None = Field(default=None, ge=1, le=1000)
    stop: str | list[str] | None = Field(default=None)
    seed: int | None = Field(default=None, ge=0, le=2**63 - 1)
    frequency_penalty: float | None = Field(default=None, ge=-2, le=2)
    presence_penalty: float | None = Field(default=None, ge=-2, le=2)

    @model_validator(mode="after")
    def bounded_stop(self) -> "Sampling":
        stops = [self.stop] if isinstance(self.stop, str) else self.stop or []
        if len(stops) > 4 or any(not 1 <= len(item) <= 256 for item in stops):
            raise ValueError("stop: 1 to 4 sequences of 1 to 256 characters")
        return self


class Request(Sampling):
    response_format: ResponseFormat = Field(
        default_factory=lambda: ResponseFormat(type="text")
    )

    @property
    def validate_output(self) -> bool:
        return self.response_format.type != "text" or self.tool_choice == "none"

    messages: list[Message] = Field(min_length=1, max_length=4096)
    tools: list[Tool] = Field(default_factory=list, max_length=MAX_TOOLS)
    max_tokens: int = Field(default=4096, ge=1, le=32768)
    temperature: float = Field(default=0, ge=0, le=2)
    tool_choice: str | dict[str, Any] = "auto"
    parallel_tool_calls: bool = True
    reasoning_effort: Literal["none", "low", "medium", "high"] = "none"

    @model_validator(mode="after")
    def validate_conversation(self) -> "Request":
        if self.response_format.type == "json_object" and not any(
            "json" in (message.content or "").lower() for message in self.messages
        ):
            raise ValueError("json_object_requires_json_in_messages")
        names = [t.function.name for t in self.tools]
        if len(set(names)) != len(names):
            raise ValueError("duplicate_tool")
        choice = self.tool_choice
        if isinstance(choice, str):
            if choice not in ("auto", "none", "required") or (
                choice == "required" and not names
            ):
                raise ValueError("invalid_tool_choice")
        elif (
            set(choice) != {"type", "function"}
            or choice["type"] != "function"
            or not isinstance(choice["function"], dict)
            or set(choice["function"]) != {"name"}
            or choice["function"]["name"] not in names
        ):
            raise ValueError("invalid_tool_choice")
        pending: set[str] = set()
        used: set[str] = set()
        for message in self.messages:
            if message.role == "tool":
                if (
                    message.tool_call_id not in pending
                    or message.tool_calls
                    or message.content is None
                ):
                    raise ValueError("orphan_tool_result")
                pending.remove(message.tool_call_id)
                continue
            if pending or message.tool_call_id is not None:
                raise ValueError("missing_tool_result")
            if message.tool_calls and message.role != "assistant":
                raise ValueError("invalid_tool_role")
            if not message.tool_calls and message.content is None:
                raise ValueError("missing_content")
            for call in message.tool_calls:
                if call.id in used:
                    raise ValueError("invalid_tool_call")
                call.function.arguments = history_arguments(call.function.arguments)
                pending.add(call.id)
                used.add(call.id)
        if pending:
            raise ValueError("missing_tool_result")
        return self
