"""Tools: what the model can call. An extension adds one with `@tool`; every call is a step, which begins and ends."""

import asyncio
import json
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from core.extensions import after, extensible

LIMIT = 20_000  # characters of a result the model gets; of more, the start and the end
CONTROL = {  # control characters as text, all but tab and line break: Ctrl+C as ^C, those beyond ASCII as \x9b
    code: f"^{chr(code ^ 64)}" if code < 128 else f"\\x{code:x}" for code in (*range(32), *range(127, 160)) if code not in (9, 10)
}
INTERRUPTED = "[Interrupted by the user]"  # ends the result of a call that was cut off, behind what it had so far


@dataclass
class Result:
    """What a tool may return in place of plain text, to say how it went."""

    text: str  # for the model
    ok: bool | None = True  # False: it failed; None: it goes on, such as a command still running
    _extras: dict[str, Any] = field(default_factory=dict)  # free space for extensions


@dataclass(eq=False)
class Step:
    """One call of a tool as it is shown and told: running, then ended."""

    text: str  # the call in a few words, on one line
    tool: str = ""  # the name of the tool whose call it is
    ok: bool | None = None
    began: float = field(default_factory=time.monotonic)
    took: float | None = None  # seconds, once it ended
    output: str = ""  # what the tool returned, once it ended
    _extras: dict[str, Any] = field(default_factory=dict)  # free space for extensions


@dataclass
class Tool:
    name: str
    description: str | Callable[[], str]  # its text, or a function that reads it when the tools are sent
    parameters: dict[str, Any]  # JSON schema of the arguments
    run: Callable[..., Awaitable[str | Result]]  # receives the arguments as keywords
    _extras: dict[str, Any] = field(default_factory=dict)  # free space for extensions


@extensible
def list_tools() -> dict[str, Tool]:
    """All tools by name. Extensions add theirs to the result."""
    return {}


def tool(name: str, description: str | Callable[[], str], parameters: dict[str, Any]):
    """Register the decorated `async fn(**arguments) -> str | Result` as a tool by extending list_tools."""

    def register(fn: Callable[..., Awaitable[str | Result]]) -> Callable[..., Awaitable[str | Result]]:
        found = Tool(name, description, parameters, fn)
        after("extensions.tools.list_tools")(lambda call: call.result.update({name: found}))
        return fn

    return register


@extensible
def schemas() -> list[dict]:
    """The tools the way chat completions takes them in `tools`."""
    return [
        {"type": "function", "function": {"name": t.name, "description": t.description() if callable(t.description) else t.description, "parameters": t.parameters}}
        for t in list_tools().values()
    ]


@extensible
def title(name: str, arguments: dict[str, Any]) -> str:
    """A call in a few words for the user: its text arguments, or the name of the tool when it has none."""
    return " ".join(value for value in arguments.values() if value and isinstance(value, str)) or name


@extensible
def shorten(text: str) -> str:
    """A text of at most LIMIT characters: of a longer one the start and the end."""
    half = LIMIT // 2
    return text if len(text) <= LIMIT else f"{text[:half]}\n[... output shortened ...]\n{text[-half:]}"


@extensible
def group(count: int) -> None:
    """The next `count` steps run at the same time, as the calls of one answer do. Nothing here: whoever shows steps extends it."""


def flat(text: str) -> str:
    """A text as one line: control characters as `^C`, white space collapsed."""
    text = " ".join(text.split()).translate(CONTROL)
    return "".join(char for char in text if char.isprintable())


@extensible
def start(text: str, tool: str = "") -> Step:
    """A step of that tool begins. Its text is one line (`flat`)."""
    return Step(flat(text), tool)


@extensible
def finish(step: Step, ok: bool | None) -> None:
    """A step ended, well or not; with None it is left going on."""
    step.ok, step.took = ok, time.monotonic() - step.began


@extensible
async def invoke(tool: Tool, arguments: dict[str, Any]) -> str | Result:
    """Call a tool with the arguments the model gave. An extension asks first, changes them, or answers in its place."""
    return await tool.run(**arguments)


@extensible
async def run(call: dict) -> str:
    """Run one tool call of the model as a step; the result as text, also when it failed.

    Cancelled, it still returns: what the tool raised the CancelledError with, its output so far, and INTERRUPTED.
    """
    tools, name, step = list_tools(), call["function"]["name"], None
    try:
        if name not in tools:
            raise LookupError(f"Unknown tool {name!r}. The tools are: {', '.join(tools)}")
        arguments = json.loads(call["function"]["arguments"] or "{}")
        step = start(title(name, arguments), name)
        result = await invoke(tools[name], arguments)
    except asyncio.CancelledError as e:
        result = Result("\n".join([*filter(None, e.args), INTERRUPTED]), False)
    except Exception as e:
        result = Result(f"Error: {e}", False)
    result = result if isinstance(result, Result) else Result(result)
    step = step or start(name or "?")
    step.output = result.text
    finish(step, result.ok)
    return shorten(result.text)
