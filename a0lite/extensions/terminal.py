"""The terminal tool: shell commands in a bash that stays between calls, in a pseudo-terminal of its own.

The shell's prompt is a marker no output can hold, so the end of a command and its exit code are known
and not guessed. A command that runs long or asks something does not hang the agent: control goes back
with what was printed so far, and the agent waits on, types an answer or resets the session.
"""

import asyncio
import codecs
import contextlib
import os
import pty
import re
import secrets
import shlex
import signal
import tempfile
import termios
import time
from pathlib import Path

from core import config, ui
from core.commands import command
from core.extensions import Call, after, extensible

from . import agent, session, tools
from . import input as box
from .progress import WIDE, span
from .tools import Result, shorten, tool

TIMES = {  # seconds until control goes back: without any output, without new output, in total, quiet at a question
    "run": (30, 30, 240, 2),
    "wait": (120, 60, 600, 2),
}
TIMEOUT_HINT = "Same session, omit command. Wait by default, background=true to notify on completion, reset=true to kill session."
SHOWN = 100  # characters of a command in the list of sessions, where no window cuts it
HEAD = "#   BG  Time      Command"  # of that list
GRACE = 1  # seconds a background command is followed, so one that ends or fails at once is answered at once
DIALOG = re.compile(r"y/n|yes/no|:\s*$|\?\s*$", re.I)  # what a last line looks like when a program asks
CODES = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]|[\x00-\x08\x0b-\x0c\x0e-\x1f\x7f]")

shells: dict[int, "Shell"] = {}  # by session number


def clean(text: str) -> str:
    """Terminal output as plain text: without control codes, and of a line that was redrawn only its last state."""
    return "\n".join(line.rstrip("\r").rsplit("\r", 1)[-1] for line in CODES.sub("", text).split("\n"))


@extensible
def spawn(marker: str) -> tuple[list[str], dict[str, str]]:
    """What a session runs, and its environment: a bash whose prompt is `marker`, the exit code and `]`."""
    env = os.environ | {"PS1": marker + "$?]", "PS2": "", "HISTFILE": "/dev/null", "PAGER": "cat", "GIT_PAGER": "cat"}
    return ["bash", "--noprofile", "--norc", "--noediting"], env


class Shell:
    """A bash in a pseudo-terminal. It is busy from a command until its prompt comes back."""

    def __init__(self) -> None:
        marker = f"[a0:{secrets.token_hex(4)}:"
        self.prompt = re.compile(re.escape(marker) + r"(\d+)\]$")
        with tempfile.NamedTemporaryFile(prefix="a0lite-", suffix=".sh", delete=False) as script:
            self.script = Path(script.name)
        self.raw = self.pending = self.text = ""  # output: not looked at yet, the unfinished last line, for the model
        self.busy, self.status, self.code = True, "0", None  # the first prompt ends the start
        self.turn = asyncio.Lock()  # calls to one shell take turns, in the order they came
        self.started = False  # whether its first prompt was waited for
        self.exported = True  # whether the marker still sits in the environment, for every command to see
        self.background = False  # whether the agent was promised a message when what runs here ends
        self.command, self.since = "", 0.0  # what was last run here, and when it started
        argv, env = spawn(marker)
        self.pid, self.master = pty.fork()
        if not self.pid:  # the child becomes the shell, with the pseudo-terminal as its terminal
            try:
                mode = termios.tcgetattr(0)
                mode[3] &= ~termios.ECHO  # what is typed is not printed back
                termios.tcsetattr(0, termios.TCSANOW, mode)
                termios.tcsetwinsize(0, (25, 80))
                os.execvpe(argv[0], argv, env)
            finally:
                os._exit(127)
        os.set_blocking(self.master, False)
        self.decode = codecs.getincrementaldecoder("utf-8")("replace").decode
        self.loop = asyncio.get_running_loop()
        self.loop.add_reader(self.master, self.receive)

    def receive(self) -> None:
        try:
            data = os.read(self.master, 65536)
        except BlockingIOError:
            return
        except OSError:
            data = b""
        self.raw += self.decode(data)
        if not data:  # the shell and all that it started are gone
            self.loop.remove_reader(self.master)

    def send(self, text: str) -> None:
        os.write(self.master, text.encode())

    def absorb(self) -> bool:
        """Take in what arrived: whole lines are kept for the model. True when anything came."""
        came, self.raw = self.raw, ""
        *lines, self.pending = (self.pending + came).split("\n")
        self.text = shorten(self.text + "".join(clean(line) + "\n" for line in lines))
        tail = clean(self.pending)
        if found := self.prompt.search(tail):
            self.busy, self.status, self.pending = False, found[1], tail[: found.start()]
        if len(self.pending) > tools.LIMIT:
            self.pending = shorten(self.pending)  # keep the tail, where a prompt may have begun
        return bool(came)

    def exited(self) -> int | None:
        """The exit code of the shell once it is gone."""
        if self.code is None:
            pid, status = os.waitpid(self.pid, os.WNOHANG)
            self.code = os.waitstatus_to_exitcode(status) if pid else None
        return self.code

    async def close(self) -> None:
        """End the shell: it is asked to hang up, which it passes on to what it started, then killed. A shell that
        waits for a command ends without telling it, so what runs in the foreground is told here, once the shell is
        gone and cannot go on with the rest of the script."""
        job = None
        with contextlib.suppress(OSError):
            job = os.tcgetpgrp(self.master)
        for sign in (signal.SIGHUP, signal.SIGKILL):
            for _ in range(20):
                if self.exited() is not None:
                    break
                os.kill(self.pid, sign)
                await asyncio.sleep(0.05)  # not time.sleep: the session goes on while the shell dies
        self.hang(job)

    def kill(self) -> None:
        """End the shell at once, without waiting for it, where waiting changes nothing: the chat is over."""
        job = None
        with contextlib.suppress(OSError):
            job = os.tcgetpgrp(self.master)
        os.kill(self.pid, signal.SIGKILL)
        self.hang(job)

    def hang(self, job: int | None = None) -> None:
        """Tell what runs in the foreground, and take the terminal apart."""
        with contextlib.suppress(OSError):
            job and os.killpg(job, signal.SIGHUP)
        with contextlib.suppress(OSError):
            self.loop.remove_reader(self.master)
            os.close(self.master)
        self.script.unlink(missing_ok=True)


async def follow(shell: Shell, mode: str) -> Result:
    """Collect output until the command ends or it is time to hand control back; the text for the model.

    It went well with exit code 0, badly with another or when the shell is gone, and goes on otherwise.
    """
    first, between, total, dialog = TIMES[mode]
    start = last = time.monotonic()
    got = False
    while True:
        now = time.monotonic()
        if shell.absorb():
            last, got = now, True
        tail = clean(shell.pending)
        asks = DIALOG.search(tail.strip() or shell.text.strip().rpartition("\n")[2])
        if not shell.busy:
            note = "" if shell.status == "0" else f"[exit code {shell.status}]"
        elif (code := shell.exited()) is not None:
            note = f"[The shell exited with code {code}. The next command starts a new one.]"
        elif now - start > total:
            note = f"[Still running after {total}s. {TIMEOUT_HINT}]"
        elif not got and now - start > first:
            note = f"[No output for {first}s. {TIMEOUT_HINT}]"
        elif got and now - last > between:
            note = f"[No new output for {between}s. {TIMEOUT_HINT}]"
        elif got and now - last > dialog and asks:
            note = "[It seems to wait for an answer. Type one with `input` alone, \"\\n\" for Enter, or call without arguments to wait if it does not.]"
        else:
            await asyncio.sleep(0.05)
            continue
        result, shell.text, shell.pending = (shell.text + tail).strip("\n"), "", ""
        ok = shell.status == "0" if not shell.busy else False if shell.exited() is not None else None
        return Result(f"{result}\n{note}".strip() or "[no output]", ok)


PARAMETERS = {
    "type": "object",
    "properties": {
        "command": {"type": "string", "description": "Shell command or script, any length"},
        "input": {"type": "string", "description": "Text typed into running program, Enter added; \"\\n\" is Enter alone"},
        "reset": {"type": "boolean", "description": "End session and all in it first"},
        "session": {"type": "integer", "description": "Session number, default 0; other number is other shell"},
        "background": {"type": "boolean", "description": "Run command in background, or move running session to background without command"},
    },
}


WORDS = re.compile(r"""'[^']*'?|"(?:\\.|[^"\\])*"?|&&|[^\s|;&()'"]+|\s+|.""")  # of a command line: quoted text, words, and what parts them


def colored(text: str) -> str:
    """A command in its colors: what is run in blue, options in purple, quoted text in green, the rest muted."""
    out, lead = [], True  # lead: the next word is what is run
    for word in WORDS.findall(text):
        quoted, option = word[0] in "'\"", word[0] == "-"
        named = lead and not quoted and not option and "=" not in word and word[0] not in "|;&()"
        color = "green" if quoted else "blue" if named else "purple" if option else "muted"
        lead = word in ("|", ";", "(", "&&") or lead and (word.isspace() or "=" in word)  # behind `A=1` it still comes
        out.append(word if word.isspace() else ui.paint(word, color))
    return "".join(out)


@after("extensions.tools.title")
def title(call: Call) -> None:
    name, args = call.args
    if name == "terminal" and not args.get("command") and not args.get("input"):
        action = "Reset" if args.get("reset") else "Background" if args.get("background") else "Waiting for"
        call.result = f"{action} session {args.get('session', 0)}"


@after("extensions.progress.tint")
def syntax(call: Call) -> None:
    """A command in its step's row is colored."""
    step, text = call.args
    if step.tool == "terminal":
        call.result = colored(text)


@tool("terminal", lambda: config.prompt("terminal"), PARAMETERS)
async def terminal(command: str = "", input: str = "", reset: bool = False, session: int = 0, background: bool = False) -> str | Result:
    session = int(str(session))
    reset = str(reset).lower() in ("true", "1", "yes")
    background = str(background).lower() in ("true", "1", "yes")
    shell = shells.get(session)
    if shell and (reset or shell.exited() is not None):
        await shell.close()
        shell = None
    if not shell:
        shell = shells[session] = Shell()
    async with shell.turn:
        return await call(shell, command, input, reset, background)


async def call(shell: Shell, command: str, input: str, reset: bool, background: bool = False) -> str | Result:
    """One call in a shell that no other call is using."""
    if not shell.started:
        await follow(shell, "run")  # until its first prompt
        shell.started = True
    shell.absorb()  # a command left running may have ended since
    if shell.busy and input:  # what runs is answered, whatever else the call names
        command = ""
    if command and shell.busy:
        return Result("[A command is still running in this session: answer it with `input` alone, wait for it by calling without arguments, or reset.]", False)
    if command:
        shell.script.write_text("export -n PS1\n" * shell.exported + command + "\n", encoding="utf-8")  # after the first command no command sees the marker, which names the prompt
        shell.exported = False
        shell.send(f". {shlex.quote(str(shell.script))}\n")  # typed as one short line, whatever the command holds
    elif input:
        shell.send(input.removesuffix("\\n").removesuffix("\n") + "\n")  # "\n" is Enter alone, also when a model writes the two characters
    elif not shell.busy and not (shell.text + shell.pending).strip():  # output of a command that ended between calls is still handed over
        return "[The session was reset.]" if reset else "[Nothing is running in this session.]"
    if not shell.busy and (command or input):  # it starts now
        shell.busy, shell.command, shell.since = True, command or input, time.monotonic()
    shell.background = shell.background or background and shell.busy
    try:
        if background:  # its output stays in the shell, for the message that comes when it ends
            return await asyncio.wait_for(follow(shell, "run"), GRACE)
        return await follow(shell, "run" if command or input else "wait")
    except TimeoutError:
        return Result("[Running in the background. A message comes when it ends.]", None)
    except asyncio.CancelledError:  # the user interrupted the turn: Ctrl+C for what runs, and its output so far is kept
        shell.send("\x03")
        shell.absorb()
        text, shell.text, shell.pending = (shell.text + clean(shell.pending)).strip("\n"), "", ""
        raise asyncio.CancelledError(*[text] * bool(text)) from None
    finally:  # what ended in a call was handed over there, and needs no message
        shell.background = shell.background and shell.busy and shell.exited() is None


@extensible
def running() -> dict[int, Shell]:
    """The sessions in which a command runs, by number."""
    for shell in shells.values():
        shell.absorb()  # one that ended since it was last looked at no longer runs
    return {number: shell for number, shell in sorted(shells.items()) if shell.started and shell.busy and shell.exited() is None}


@extensible
def listing(screen: bool = False) -> list[str]:
    """The sessions in which a command runs as a table, under HEAD: the number, `Y` when in the background, how long
    it has run, and the command on one line as a step shows it. Plain, the command is its first SHOWN characters;
    for the `screen` it has its colors and is cut where the window ends."""
    rows = []
    for number, shell in running().items():
        text, lead = tools.flat(shell.command), f" {'NY'[shell.background]:<3} {span(time.monotonic() - shell.since):<9} "
        if screen:
            rows.append(ui.paint(f"{number:<3}", "1") + lead + colored(text[:WIDE]) + ui.CUT)
        else:
            rows.append(f"{number:<3}" + lead + (text if len(text) <= SHOWN else text[:SHOWN] + "…"))
    return [ui.paint(HEAD, "highlight", True) if screen else HEAD] * bool(rows) + rows


@after("extensions.compact.summary")
def remind(call: Call) -> None:
    """A compaction: the summary is followed by the sessions that still run, which it may not name."""
    if lines := listing():
        call.result += "\n\nterminal sessions still running:\n" + "\n".join(lines)


@command("terminals", "List the terminal sessions that run a command", "terminal", options={"kill": "End one or all of them: kill <session>|all"})
def terminals(args: str) -> None:
    if not args:
        return ui.write("\n".join(listing(session.local())) or "No running terminals")
    verb, _, which = args.partition(" ")
    ended = [number for number in running() if which.strip() in ("all", str(number))]
    if verb == "kill" and which.strip() == "all" and not ended:
        return ui.write("No running terminals")
    if verb != "kill" or not ended:
        raise ValueError("Give a session that runs a command: terminals kill <session>|all")
    for number in ended:
        shells.pop(number).kill()
    agent.note(f"/terminals {args}", f"Ended terminal session{'s' * (len(ended) > 1)} {', '.join(map(str, ended))}")
    box.refresh()


@after("extensions.chat.end")
def close(call=None) -> None:
    """Shells end with the chat they belong to, and with the process."""
    while shells:
        _, shell = shells.popitem()
        shell.kill()
