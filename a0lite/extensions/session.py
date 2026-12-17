"""Sessions: a running session takes messages from outside, such as commands from the shell of its own agent.

Each session listens on a private Unix socket under `/tmp`. A connection carries JSON objects, one a line, in
both directions. `{"command": line}` runs the command inside the session and is answered with what it wrote:
`a0lite --session=<id> <command>` and `A0LITE_SESSION=<id> a0lite <command>` send that. A message with a
`type` is an extension's, see `receive`.
"""

import asyncio
import contextvars
import hashlib
import json
import os
import socket
import stat
from pathlib import Path
from typing import Callable

from core import commands, config, paths, ui
from core.commands import command
from core.extensions import Call, after, before, extensible

from . import chat
from . import input as box

target = ""  # the session to which this process sends its command
INSTANCE = hashlib.sha256(os.fsencode(paths.HOME.resolve())).hexdigest()[:16]
FOLDER = Path(f"/tmp/a0lite-{os.geteuid()}-{INSTANCE}")
LIMIT = 16 * 2**20  # bytes one message may have
server: asyncio.Server | None = None  # what this session listens with
listener: socket.socket | None = None  # claimed before reading a saved chat
listening: Path | None = None  # its socket
connections: set[asyncio.StreamWriter] = set()
captured: contextvars.ContextVar[list[str] | None] = contextvars.ContextVar("captured", default=None)  # output of a command from outside


def local() -> bool:
    """Whether what runs now was asked for in the session itself: not from outside, and not in a one-shot command."""
    return bool(box.boxes) and captured.get() is None


def folder() -> Path:
    """Only use a private directory owned by this user, never a symlink in shared /tmp."""
    FOLDER.mkdir(mode=0o700, exist_ok=True)
    info = FOLDER.lstat()
    if info.st_uid != os.geteuid() or info.st_mode != (stat.S_IFDIR | 0o700):
        raise PermissionError(f"Unsafe session directory: {FOLDER}")
    return FOLDER


def file(id: str) -> Path:
    if "/" in id:
        raise ValueError("Invalid session id")
    return folder() / f"{id}.sock"


def running(id: str) -> bool:
    """Whether a session answers under this id. The socket of one that does not is removed."""
    with config.locked():
        return probe(file(id))


def probe(path: Path) -> bool:
    with socket.socket(socket.AF_UNIX) as client:
        client.setblocking(False)
        try:
            client.connect(str(path))
            return True
        except BlockingIOError:  # a full queue is still a live session
            return True
        except FileNotFoundError:
            return False
        except ConnectionRefusedError:
            path.unlink(missing_ok=True)
            return False


@after("extensions.chat.old")
def kept(call: Call) -> None:
    """A chat that is open in a running session is not old, however long nothing was written to it."""
    call.result = [folder for folder in call.result if not running(folder.name)]


@extensible
async def receive(message: dict, reply: Callable[[dict], None]) -> None:
    """One message from outside. Here `{"command": line}`: it runs, and what it wrote goes back with its exit code.

    An extension takes the messages of its own `type` in a `@before` that sets the result, and answers with
    `reply(message)`, as often as it likes and for as long as the connection is open.
    """
    output: list[str] = []
    captured.set(output)
    try:
        if not isinstance(message.get("command"), str):
            raise ValueError("A message without a `command` needs a `type` that an extension takes")
        code = await commands.run(message["command"])
    except Exception as e:
        output.append(f"Error: {e}\n")
        code = 1
    reply({"output": "".join(output), "code": code if isinstance(code, int) else 0})
    box.refresh()  # the command may have changed what is shown around the box


async def answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """A connection from outside: each line is a message, handled on its own, so one can arrive while another is answered."""
    handling: set[asyncio.Task] = set()
    connections.add(writer)
    try:
        while (line := await reader.readline()) and not writer.is_closing():
            try:
                message = json.loads(line)
                if not isinstance(message, dict):
                    raise ValueError("Expected a JSON object")
            except ValueError as e:  # one broken line ends no connection: the rest goes on
                writer.write(chat.line({"output": f"Error: {e}\n", "code": 1}).encode())
                continue
            handling.add(task := chat.start(receive(message, lambda message: writer.write(chat.line(message).encode()))))
            task.add_done_callback(handling.discard)
        await asyncio.gather(*handling, return_exceptions=True)  # what is still answered when the other side is done sending
    except ConnectionError:  # the other side is gone before its answer, as when a command ended the shell it was sent from
        pass
    finally:
        connections.discard(writer)
        writer.close()


async def send(id: str, line: str) -> int:
    """Run a command line in the session with this id and print what it wrote; its exit code."""
    try:
        reader, writer = await asyncio.open_unix_connection(str(file(id)), limit=LIMIT)
    except OSError:
        ui.write(f"No running session {id}", error=True)
        return 1
    try:
        writer.write(json.dumps({"command": line}).encode() + b"\n")
        await writer.drain()
        reply = json.loads(await reader.readline() or '{"output": "", "code": 0}')  # nothing comes from one that restarted or left
    finally:
        writer.close()
    ui.write(reply["output"], end="")
    return reply["code"]


@before("core.extensions.configure")
def launch(call: Call) -> None:
    """Route one launch to a running session or configure this process before loading plugins."""
    global target
    argv = call.args[0]
    command, overrides = [], None
    named, isolated = None, False
    for arg in argv:
        if arg.startswith("--session="):
            named = arg.partition("=")[2]
        elif not command and arg == "--isolated":
            isolated = True
        elif not command and arg.startswith("--config="):
            overrides = config.merge(overrides or {}, config.parse(arg.partition("=")[2], "--config"))
        elif not command and (arg == "--config" or arg.startswith("--isolated=")):
            raise ValueError("Use --isolated or --config='{...}'")
        else:
            command.append(arg)
    argv[:] = command
    if isolated or overrides is not None:
        if named:
            raise ValueError("Launch options cannot change a running session")
        named = ""
    target = os.environ.get("A0LITE_SESSION", "") if named is None else named
    if not target or not command:
        os.environ.pop("A0LITE_SESSION", None)
        chat.launch(command, isolated, overrides or {})


@before("core.kernel.run")
async def forward(call: Call) -> None:
    if target and call.args[0]:
        call.result = await send(target, " ".join(call.args[0]))


@before("core.ui.write", order=-1000)  # ahead of all that reacts to output on the screen
def capture(call: Call) -> None:
    if (output := captured.get()) is not None:
        text = str(call.args[0] if call.args else call.kwargs.get("text", "")) + call.kwargs.get("end", "\n")
        output.append(ui.MARK.sub("", text))  # as it is, like all that is written where nobody lays it out
        call.result = None


@before("extensions.input.asking")
def no_asking(call: Call) -> None:
    if captured.get() is not None:
        call.result = False  # whoever sent the command is not at the session's keyboard


@before("extensions.input.run")
def no_dialog(call: Call) -> None:
    if captured.get() is not None:
        raise RuntimeError("This command asks something, which it cannot do from outside the session. Give it arguments.")


@before("core.kernel.answer")
@before("core.kernel.start")
def own(call: Call) -> None:
    captured.set(None)  # an answer or a session start asked for from outside is the session's from here on, and is shown there


def claim(id: str, *, check: bool = False) -> None:
    """Check and listen together: asyncio would otherwise replace another process's socket."""
    global listening, listener
    with config.locked():
        path = file(id)
        if probe(path):
            raise RuntimeError(f"The chat {id} is open in another session")
        if check:
            return
        listener = socket.socket(socket.AF_UNIX)
        listener.bind(str(path))
        listening = path
        listening.chmod(0o600)
        listener.listen()


@before("extensions.chat.load")
def in_use(call: Call) -> None:
    id = call.args[0]
    if id.isalnum() and id != chat.meta.get("id"):
        claim(id, check=call.kwargs.get("check", False))


@after("extensions.chat.end")
def leave(call: Call | None = None) -> None:
    global server, listening, listener
    if not listener:
        return
    if listening:
        listening.unlink(missing_ok=True)
    if server:
        server.close()
        for writer in connections:
            writer.close()
    else:
        listener.close()
    server = listening = listener = None
    os.environ.pop("A0LITE_SESSION", None)


@after("core.kernel.start")
async def serve(call: Call) -> None:
    """Even an in-memory conversation has a session for shell callbacks and provider headers."""
    global server
    if server:
        return
    id = chat.meta.get("id") or chat.identifier()
    if not listener:
        claim(id)
    server = await asyncio.start_unix_server(answer, sock=listener, limit=LIMIT)
    os.environ["A0LITE_SESSION"] = id
    os.environ["A0LITE"] = paths.COMMAND  # how a shell reaches a0lite, also where it is not on PATH


@command("sessions", "List the running sessions")
def sessions(args: str) -> None:
    ids = [found.stem for found in sorted(folder().glob("*.sock")) if running(found.stem)]
    ui.write("\n".join(ids) or "No running sessions")
