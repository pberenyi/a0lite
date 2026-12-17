"""Chats: an interactive session records its scrollback, so it can be drawn again and resumed.

A chat lives in `~/.a0lite/chats/<id>/`: `meta.json`, `scrollback.jsonl` (what was written and what the
user sent, in order) and `inputs.json` (the last inputs, for Up and Down). It is written to disk
with its first message, or at once when isolated.
"""

import asyncio
import contextvars
import json
import secrets
import shutil
import string
import sys
import time
from pathlib import Path

from core import config, kernel, paths, ui
from core.commands import command
from core.extensions import UNSET, Call, after, before, extensible

from . import commands
from . import input as box

INPUTS = 10  # inputs kept in inputs.json
UNITS = (("y", 31536000), ("mo", 2592000), ("w", 604800), ("d", 86400), ("h", 3600), ("m", 60), ("s", 1))

meta: dict = {}  # the current chat: id, created, cwd, and what extensions keep there
events: list[dict] = []  # its scrollback in order: {"kind": "out" | "err" | "in", "text": str}
saved = False  # whether the chat is on disk
first = ""  # a command the resumed session runs when it is up
tasks: set[asyncio.Task] = set()  # work that belongs to this chat, beyond any one turn
isolated = False  # explicit --isolated
running = False
overrides: dict = {}


def identifier() -> str:
    """A fresh chat id."""
    return "".join(secrets.choice(string.ascii_lowercase + string.digits) for _ in range(10))


@extensible
def launch(argv: list[str], isolate: bool, values: dict) -> None:
    """Select the launch layer before plugin discovery. Only an opened chat writes it."""
    global isolated, overrides
    isolated = isolate
    command, _, args = " ".join(argv).strip().partition(" ")
    if command.lstrip("/-") == "resume":
        id = args.strip().partition(" ")[0]
        if id.isalnum():
            config.local = layer(id)
    elif isolated:
        id = identifier()
        config.local = layer(id)

        @before("core.kernel.run", order=2)  # after trust
        def open_chat(call: Call) -> None:
            if call.result is UNSET:
                new(id)

    if config.local:
        overrides = values
    if values or config.local:
        config.save(values, persist=False)


@extensible
def layer(id: str) -> Path | None:
    """An explicit --isolated or a saved config makes this chat its own writable layer."""
    root = folder(id)
    return root if isolated or (root / "config.json").is_file() else None


class Recorder:
    """Stands in for sys.stdout or sys.stderr: passes text on and records it line by line."""

    def __init__(self, stream, kind: str) -> None:
        self.stream, self.kind, self.pending = stream, kind, ""

    def write(self, text: str) -> int:
        written = self.stream.write(text)  # first: a command echoed on the way is recorded ahead of what it wrote
        *lines, self.pending = (self.pending + text).split("\n")
        if lines:
            record(self.kind, "\n".join(lines) + "\n")
        return written

    def __getattr__(self, name: str):
        return getattr(self.stream, name)


def folder(id: str = "") -> Path:
    return paths.HOME / "chats" / (id or meta["id"])


def line(event: dict) -> str:
    return json.dumps(event, ensure_ascii=False) + "\n"


def lines(file: Path) -> list[dict]:
    """What a `.jsonl` file holds, one `line` each. A line ends at its line feed only, whatever the text holds."""
    return [json.loads(text) for text in file.read_text(encoding="utf-8").split("\n") if text]


@extensible
def start(work) -> asyncio.Task:
    """Run work for this chat, independent of the command or turn that started it."""
    task = asyncio.create_task(work, context=contextvars.Context())
    tasks.add(task)
    task.add_done_callback(tasks.discard)
    return task


@extensible
def end() -> None:
    """Release resources before exit or process replacement."""
    for task in tasks:
        if not task.done() and task is not asyncio.current_task():
            task.cancel()
    tasks.clear()


def fresh(id: str) -> dict:
    return dict(id=id, created=time.strftime("%Y-%m-%d %H:%M:%S"), cwd=str(Path.cwd()))


@extensible
def new(id: str = "") -> None:
    """Open an empty chat at startup."""
    meta.update(fresh(id or identifier()))
    if config.local:
        config.save(overrides)
        save()


@extensible
def record(kind: str, text: str) -> None:
    """Add a piece of scrollback to the chat, and to its file once the chat is saved."""
    events.append({"kind": kind, "text": text})
    if saved:
        with (folder() / "scrollback.jsonl").open("a", encoding="utf-8") as file:
            file.write(line(events[-1]))


@extensible
def save() -> None:
    """Write the chat to disk."""
    global saved
    write(meta, box.history[-INPUTS:], None if saved else events)
    saved = True


def write(info: dict, inputs: list, scrollback: list | None) -> None:
    path = folder(info["id"])
    config.write(path / "inputs.json", json.dumps(inputs, indent=2))
    if scrollback is not None:
        config.write(path / "scrollback.jsonl", "".join(map(line, scrollback)))
    config.write(path / "meta.json", json.dumps(info, indent=2))


@extensible
def update(key: str, value) -> None:
    """Set a chat field, or remove it with None. Only a chat already on disk is saved."""
    if value is None:
        meta.pop(key, None)
    else:
        meta[key] = value
    if saved:
        save()


def history(path: Path) -> list[str]:
    inputs = json.loads((path / "inputs.json").read_text(encoding="utf-8"))
    if not isinstance(inputs, list) or not all(isinstance(text, str) for text in inputs):
        raise ValueError(f"Invalid history for chat {path.name}")
    return inputs


@extensible
def load(id: str, *, check: bool = False) -> None:
    """Read a saved chat. Before a restart, validate it without changing the running chat."""
    global saved
    if not id.isalnum() or not (folder(id) / "meta.json").is_file():
        raise LookupError(f"No chat with the id {id!r}")
    path = folder(id)
    info = json.loads((path / "meta.json").read_text(encoding="utf-8"))
    if not isinstance(info, dict) or info.get("id") != id:
        raise ValueError(f"Invalid chat {id}")
    scrollback = lines(path / "scrollback.jsonl")
    if any(not isinstance(row, dict) or row.get("kind") not in ("in", "out", "err") or not isinstance(row.get("text"), str) for row in scrollback):
        raise ValueError(f"Invalid scrollback for chat {id}")
    inputs = history(path)
    if check:
        if root := layer(id):
            config.read(root / "config.json")
            config.variables(root)
    else:
        meta.update(info)
        events[:] = scrollback
        box.history[:] = inputs
        saved = True


@extensible
def chats() -> list[tuple[str, float, str]]:
    """Saved chats, latest first: (id, time of the last update, last message that was not a command)."""
    found = []
    for file in (paths.HOME / "chats").glob("*/meta.json"):
        try:
            message = next((text for text in reversed(history(file.parent)) if not text.startswith("/")), "")
            found.append((file.parent.name, (file.parent / "scrollback.jsonl").stat().st_mtime, message))
        except (OSError, ValueError):
            continue
    return sorted(found, key=lambda chat: -chat[1])


@extensible
def old(days: int) -> list[Path]:
    """The folders of the chats nothing was written to for this many days, without the chat that is open here."""
    before = time.time() - days * 86400
    folders = [folder for folder in (paths.HOME / "chats").glob("*") if folder.is_dir() and folder.name != meta.get("id")]
    found = []
    for folder in folders:
        try:
            latest = max(file.stat().st_mtime for file in (folder, *folder.iterdir()))
        except OSError:  # gone or unreadable meanwhile, as when another process cleans up: not ours to delete
            continue
        if latest < before:
            found.append(folder)
    return found


@after("extensions.commands.cleanup")
def cleanup(call: Call) -> None:
    """A cleanup deletes the old chats, each with all its folder holds."""
    found = old(call.args[0])
    for folder in found:
        shutil.rmtree(folder, ignore_errors=True)
    ui.write(f"Chats deleted: {len(found)}")


@extensible
def age(seconds: float) -> str:
    """A time span in its two largest units, such as `9d 5h`."""
    for (unit, size), (below, part) in zip(UNITS, UNITS[1:]):
        if seconds >= size:
            return f"{int(seconds // size)}{unit} {int(seconds % size // part)}{below}"
    return f"{int(seconds)}s"


@extensible
def listing() -> list[tuple[str, str]]:
    """Saved chats, latest first, as (id, time since the last update and the start of the last message)."""
    now = time.time()
    return [(id, f"{age(now - updated):>7}  {' '.join(message.split())}") for id, updated, message in chats()]


@extensible
def list_chats() -> None:
    """Write the table of saved chats, one per line, cut where it is laid out for a window."""
    if not (found := listing()):
        return ui.write("No saved chats")
    ui.write(ui.paint(f"{'id':10}  {'updated':>7}  last message", "muted"))
    for id, text in found:
        ui.write(f"{id}  {text}{ui.CUT}")


@command("redraw", "Clear the screen and draw the chat again")
def redraw(args: str = "") -> None:
    ui.clear()
    for event in events:
        (box.echo if event["kind"] == "in" else box.show)(event["text"])


@before("extensions.input.resized")
def resized(call: Call) -> None:
    """Replay the chat before the box on a full redraw."""
    if isinstance(sys.stdout, Recorder):
        redraw()


@extensible
def clone(source: Path) -> str:
    """Only the isolated settings and secrets belong in the new chat."""
    id = identifier()
    root = folder(id)
    root.mkdir(mode=0o700)
    try:
        config.write(root / "config.json", (source / "config.json").read_text(encoding="utf-8"))
        if (source / ".env").is_file():
            config.write(root / ".env", (source / ".env").read_text(encoding="utf-8"))
        write(fresh(id), [], [])
    except Exception:
        shutil.rmtree(root)
        raise
    return id


@extensible
def change(id: str = "", command: str = "") -> None:
    """Validate the destination before giving up this session."""
    if id:
        load(id, check=True)
    else:
        if config.local:
            id = clone(config.local)
        ui.clear()
    argv = ["--isolated"] if isolated else []
    if id:
        argv.extend(["resume", id])
        if command:
            argv.append(command)
    commands.restart(argv)


@command("clear", "Clear the screen and start a new chat", "new")
async def clear(args: str) -> None:
    if running:
        return change()
    ui.clear()
    await kernel.session()


@command("resume", "Continue a saved chat: resume, or resume <id> [command to run in it]")
async def resume(args: str) -> None:
    global first
    if not args:  # choose one in a dialog; without a terminal, or with nothing to choose, write the table
        if not (box.asking() and (choices := listing())):
            return list_chats()
        if not (args := await box.run(box.Box(label="Resume a chat", choices=choices))):
            return None
        return change(args)
    id, _, command = args.partition(" ")
    if running:
        return change(id, command)
    load(id)
    if config.local and (overrides or not (config.local / "config.json").exists()):
        config.save(overrides)
    first = command
    await kernel.session()


@before("extensions.commands.restart")
def stay(call: Call) -> None:
    """A reload goes on with the chat, when it is on disk; a command it was given is run in it."""
    if saved and call.kwargs.get("resume"):
        argv = call.args[0]
        argv[:0] = ["resume", meta["id"]]
        if isolated:
            argv.insert(0, "--isolated")


@after("core.kernel.start", order=1000)  # after the session is listening
async def run_first(call: Call) -> None:
    global first
    if first:
        task = start(kernel.attempt("/" + first.lstrip("/")))
        first = ""
        if not box.on_terminal():  # finish before piped input can reach EOF
            await task


@before("core.kernel.start")
def begin(call: Call) -> None:
    """An interactive session records the chat it was given, or opens its first one."""
    global running
    running = True
    if not box.on_terminal():
        return
    sys.stdout, sys.stderr = Recorder(sys.stdout, "out"), Recorder(sys.stderr, "err")
    if not meta:
        new()
    elif saved and events:
        redraw()


@before("extensions.input.trace")
def traced(call: Call) -> None:
    record("in", call.args[0])


@after("extensions.input.prompt")
def entered(call: Call) -> None:
    if isinstance(call.result, str):
        if not call.result.startswith("/"):  # a command is recorded when it is echoed
            record("in", call.result)
        if saved:
            save()


@after("core.kernel.message", order=-1)  # after validation, ahead of the agent
def first_message(call: Call) -> None:
    if meta and not saved:
        save()


@after("extensions.commands.shutdown")
def finish(call: Call) -> None:
    try:
        if not call.args[0]:
            farewell()
    finally:
        end()


@extensible
def farewell() -> None:
    """A session with a saved chat ends: say how to resume it."""
    if saved and isinstance(sys.stdout, Recorder):
        ui.terminal.write(f"To resume the conversation run:\n\x1b[1m{paths.COMMAND} resume {meta['id']}\x1b[0m\n")
