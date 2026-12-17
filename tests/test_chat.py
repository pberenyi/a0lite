"""Chats on disk, and the name of the shell command."""

import asyncio
import io
import json
import os
import select
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from core import commands, config, extensions, paths


class ChatTest(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(mock.patch.object(paths, "HOME", self.home / ".a0lite"))
        self.enterContext(mock.patch.object(config, "layers", None))  # a process that has read no config yet
        self.enterContext(mock.patch.dict(sys.modules))
        self.addCleanup(extensions._before.clear)
        self.addCleanup(extensions._after.clear)
        self.addCleanup(extensions._wrap.clear)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.home)
        extensions.load()
        import extensions.chat as chat

        self.chat = chat
        self.env = dict(os.environ, HOME=str(self.home), A0LITE_HOME=str(paths.HOME))
        self.env.pop("A0LITE_SESSION", None)

    def launch(self, *args, text="", ok=True):
        result = subprocess.run([sys.executable, paths.ROOT / "__main__.py", *args], input=text, capture_output=True, text=True, env=self.env, timeout=10)
        self.assertEqual(result.returncode, 0 if ok else 1, result.stderr)
        if ok:
            self.assertEqual(result.stderr, "")
        return result.stdout if ok else result.stderr

    def test_piped_session_answers_while_waiting_for_a_line(self):
        with subprocess.Popen([sys.executable, paths.ROOT / "__main__.py"], env=self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as process:
            process.stdin.write(b"/sessions\n/cw")
            process.stdin.flush()
            self.assertTrue(select.select([process.stdout], [], [], 10)[0])
            id = process.stdout.readline().decode().strip()
            self.assertEqual(self.launch("--session=" + id, "cwd"), f"{self.home}\n")
            output, _ = process.communicate(b"d\r\n/cwd", timeout=10)
            self.assertEqual(output.decode().splitlines(), [str(self.home)] * 2)

    def test_launch_settings(self):
        file = paths.personal() / "config.json"
        file.parent.mkdir(parents=True)
        file.write_text('{"provider":"openrouter","model":"default"}')
        run = self.launch
        for bad in ("[]", "{"):
            self.assertIn("--config", run("--isolated", "--config=" + bad, ok=False))
        self.assertIn("running session", run("--session=parent", "--isolated", "model", ok=False))
        self.assertIn("No chat", run("--isolated", '--config={"model":"private"}', "resume", "missing", ok=False))
        self.assertFalse((paths.HOME / "chats").exists())
        self.assertEqual(run('--config={"model":"temporary"}', "model"), "temporary\n")
        run('--config={"model":"temporary"}', "verbosity", "minimal")
        self.assertEqual(json.loads(file.read_text()), {"provider": "openrouter", "model": "default", "verbosity": "minimal"})
        normal = file.read_text()
        values = {"model": "private", "plugins": {"a0lite/goal": False}}
        run("--isolated", "--config=" + json.dumps(values), "new")
        folder, = (paths.HOME / "chats").iterdir()
        local = folder / "config.json"
        self.assertEqual(json.loads(local.read_text()), values)
        self.assertIn("/goal ", run("help"))
        self.assertNotIn("/goal ", run("resume", folder.name, "help"))
        self.assertEqual(run("resume", folder.name, "model"), "private\n")
        run("resume", folder.name, "model", "changed")
        self.assertEqual(json.loads(local.read_text()), dict(values, model="changed"))
        self.assertEqual(file.read_text(), normal)

    def test_new_and_clear_clone_only_the_isolated_layer(self):
        run = self.launch
        run("--isolated", '--config={"provider":"openrouter","model":"private"}', text="/model changed\n")
        folder, = (paths.HOME / "chats").iterdir()
        local = folder / "config.json"
        (folder / ".env").write_text("TEST_CHAT_ONLY=enabled\n")
        (folder / "messages.jsonl").write_text('{"role":"user","content":"original"}\n')
        run("resume", folder.name, text="/title Original\n/new\n/title Second\n/clear\n/title Third\n")
        chats = {config.read(d / "meta.json")["title"]: d for d in folder.parent.iterdir()}
        self.assertEqual(set(chats), {"Original", "Second", "Third"})
        for title in ("Second", "Third"):
            new = chats[title]
            self.assertEqual(config.read(new / "config.json"), config.read(local))
            self.assertEqual(config.variables(new), {"TEST_CHAT_ONLY": "enabled"})
            self.assertEqual((new / ".env").stat().st_mode & 0o777, 0o600)
            self.assertFalse((new / "messages.jsonl").exists())
        run("resume", chats["Third"].name, "model", "other")
        self.assertEqual(run(text=f"/resume {folder.name} model\n/model\n"), "changed\nchanged\n")
        self.assertFalse((paths.personal() / ".env").exists())

    def test_piped_switch_reloads_plugins_and_leaves_isolated_secrets_behind(self):
        self.chat.write(self.chat.fresh("normal"), [], [])
        private = self.chat.folder("private")
        self.chat.write(self.chat.fresh("private"), [], [])
        (private / "config.json").write_text('{"plugins":{"a0lite/goal":false}}')
        (private / ".env").write_text("TEST_CHAT_ONLY=yes\n")
        folder = paths.personal() / "extensions"
        folder.mkdir(parents=True)
        (folder / "probe.py").write_text("""from core import config, ui
from core.commands import command
@command("probe", "Which layer is active?")
def probe(args):
    ui.write("private" if config.resolve("$TEST_CHAT_ONLY") else "normal")
""")
        self.assertEqual(self.launch(text="/resume private probe\n/resume normal probe\n"), "private\nnormal\n")
        self.assertNotIn("/goal ", self.launch(text="/resume private help\n"))
        self.assertIn("/goal ", self.launch("resume", "private", text="/plugins on a0lite/goal\n/new\n/help\n"))
        self.assertIn("/goal ", self.launch(text="/clear\n/help\n"))

    def test_chat_is_saved_with_the_first_message_and_loads_again(self):
        chat = self.chat
        chat.new()
        chat.record("out", "header\n")
        chat.box.history.extend(str(n) for n in range(12))
        folder = self.home / ".a0lite" / "chats" / chat.meta["id"]
        self.assertFalse(folder.exists())
        from extensions import agent, compact

        with mock.patch.object(compact, "limits", return_value={"limit": 1}), self.assertRaisesRegex(RuntimeError, "context limit"):
            asyncio.run(chat.kernel.message("too much"))
        self.assertFalse(folder.exists())
        with mock.patch.object(agent, "work", mock.AsyncMock()):
            asyncio.run(chat.kernel.message("hello"))
        chat.record("in", "hello\u2028there\x85")  # line breaks of other kinds end no record
        self.assertEqual(json.loads((folder / "meta.json").read_text())["cwd"], str(self.home))
        id, events = chat.meta["id"], list(chat.events)
        chat.events.clear()
        chat.box.history.clear()
        chat.load(id)
        self.assertEqual(chat.events, events)
        self.assertEqual(chat.box.history, [str(n) for n in range(2, 12)])

    def test_session_directory_is_private_and_local(self):
        from extensions import session

        path = session.file("shared")
        self.assertEqual(path.parent.parent, Path("/tmp"))
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
        with self.assertRaises(ValueError):
            session.file("../other")
        with mock.patch.object(session, "FOLDER", self.home / "unsafe"):
            session.FOLDER.symlink_to(path.parent)
            with self.assertRaises(PermissionError):
                session.file("shared")
            session.FOLDER.unlink()
            session.FOLDER.mkdir()
            session.FOLDER.chmod(0o755)
            with self.assertRaises(PermissionError):
                session.sessions("")

    def test_resume_claims_the_chat_before_reading_history(self):
        from extensions import session

        chat = self.chat
        chat.write(chat.fresh("shared"), [], [])

        def read(path):
            self.assertIn("open in another session", self.launch("resume", path.name, ok=False))
            return []

        with mock.patch.dict(os.environ), mock.patch.object(chat, "history", side_effect=read) as history:
            try:
                chat.load("shared")
                history.assert_called_once()
                self.assertTrue(session.running("shared"))
            finally:
                chat.end()
        self.assertFalse(session.running("shared"))
        self.launch("resume", "shared")

    def test_refused_switch_leaves_the_running_chat_alone(self):
        from extensions import agent, session

        chat = self.chat
        chat.new()
        chat.write(chat.fresh("target"), [], [])
        target = chat.folder("target")
        current = chat.folder()
        chat.record("out", "here")
        agent.keep({"role": "user", "content": "hi"})
        agent.attach({"type": "text", "text": "pending"})
        with mock.patch.object(chat.commands, "restart") as restart:
            with self.assertRaises(LookupError):
                chat.change("missing")
            with mock.patch.object(session, "probe", return_value=True), self.assertRaises(RuntimeError):
                chat.change("target")
            (target / "config.json").write_text("{}")
            for name, bad in (("messages.jsonl", "{"), ("messages.jsonl", "{}"), ("inputs.json", "[1]"), ("scrollback.jsonl", "{}"),
                              ("meta.json", "{}"), (".env", "BAD=\0"), ("config.json", "[]")):
                file = target / name
                original = file.read_text() if file.exists() else ""
                file.write_text(bad)
                with self.subTest(name=name), self.assertRaises(ValueError):
                    chat.change("target", "title wrong")
                file.write_text(original)
            restart.assert_not_called()
        self.assertEqual((chat.folder(), chat.saved, chat.first), (current, False, ""))
        self.assertEqual((chat.events[0]["text"], agent.messages[0]["content"]), ("here", "hi"))
        self.assertTrue(agent.attachments)

    def test_chat_work_ends_on_clear_reload_and_exit(self):
        from extensions import background, session, steer, terminal, wait
        from extensions import commands as builtins

        chat = self.chat

        async def run():
            chat.new()
            await chat.kernel.start()
            for action in ("clear", "reload", "exit"):
                socket, server = session.listening, session.server
                self.assertTrue(socket.exists())
                terminal.shells[1] = shell = mock.Mock(background=True)
                background.waited(None)
                wait.wait("10")
                timer, watch = wait.timer, background.watch
                steer.message("old chat")
                if action != "exit":
                    with mock.patch.object(os, "execve") as execute:
                        await commands.run(action)
                        self.assertIs(execute.call_args.args[2], config.started)
                    chat.new()
                    await chat.kernel.start()
                else:
                    builtins.shutdown(False)
                await asyncio.sleep(0)
                self.assertFalse(socket.exists() or server.is_serving())
                self.assertTrue(watch.cancelled() and timer.cancelled())
                shell.kill.assert_called_once()
                self.assertFalse(chat.tasks)
                sent.assert_not_awaited()

        with mock.patch.dict(os.environ), mock.patch.object(steer, "send") as sent, mock.patch.object(chat.ui, "clear"), mock.patch.object(chat.ui, "write"):
            asyncio.run(run())

    def test_saved_chats_are_listed_latest_first_with_their_last_message(self):
        chat = self.chat
        ids = []
        for stamp, inputs in ((1000, ["first", "/help"]), (2000, ["/init"])):
            ids.append(chat.identifier())
            chat.write(chat.fresh(ids[-1]), inputs, [])
            os.utime(chat.folder(ids[-1]) / "scrollback.jsonl", (stamp, stamp))
        self.assertEqual(chat.chats(), [(ids[1], 2000, ""), (ids[0], 1000, "first")])
        (chat.folder(ids[-1]) / "inputs.json").write_text("null")
        self.assertEqual(chat.chats(), [(ids[0], 1000, "first")])

    def test_cleanup_asks_and_deletes_the_chats_nothing_was_written_to_for_the_days_given(self):
        import extensions.input as box
        import extensions.session as session

        chat, folders = self.chat, []
        for days in (40, 20, 10, 0):
            id = chat.identifier()
            chat.write(chat.fresh(id), [], [])
            folder = chat.folder(id)
            (folder / "uploads").mkdir()
            for file in (*folder.iterdir(), folder):
                os.utime(file, (file.stat().st_mtime - days * 86400,) * 2)
            folders.append(folder)
        chat.new()
        chat.save()  # the open chat stays however old it is
        os.utime(chat.folder() / "scrollback.jsonl", (0, 0))
        asked = mock.AsyncMock(side_effect=["cancel", "delete"])
        with (
            mock.patch.object(box, "asking", lambda: True),
            mock.patch.object(box, "run", asked),
            mock.patch.object(session, "running", lambda id: id == folders[1].name),  # open in another session
            mock.patch("sys.stdout", io.StringIO()) as out,
        ):
            asyncio.run(commands.run("/cleanup 15"))
            self.assertEqual([folder.exists() for folder in folders], [True] * 4)
            asyncio.run(commands.run("/cleanup 15"))
            self.assertEqual([folder.exists() for folder in folders], [False, True, True, True])
            self.assertIn("older than 15 days", asked.call_args.args[0].label)
            box.asking = lambda: False  # nobody to ask: it runs
            asyncio.run(commands.run("cleanup"))
            self.assertEqual([folder.exists() for folder in folders], [False, True, False, True])
            self.assertEqual(out.getvalue(), "Chats deleted: 1\nChats deleted: 1\n")
        self.assertTrue(chat.folder().exists())
        with self.assertRaises(ValueError):
            asyncio.run(commands.run("cleanup soon"))

    def test_cwd_echoes_only_in_the_session(self):
        chat = self.chat
        chat.new()
        path = str(self.home)
        stream = io.StringIO()
        with (
            mock.patch.object(chat.box, "boxes", [chat.box.Box()]),
            mock.patch.object(chat.box, "echo") as echo,
            mock.patch.object(sys, "stdout", chat.Recorder(stream, "out")),
        ):
            asyncio.run(commands.run("/cwd"))
        echo.assert_called_once_with("/cwd")
        self.assertEqual(chat.events, [{"kind": "in", "text": "/cwd"}, {"kind": "out", "text": path + "\n"}])

        stream = io.StringIO()
        with mock.patch.object(sys, "stdout", stream):
            asyncio.run(commands.run("cwd"))
        self.assertEqual(stream.getvalue(), path + "\n")

    def test_age_shows_the_two_largest_units(self):
        spans = {42: "42s", 125: "2m 5s", 3 * 3600 + 60: "3h 1m", 6 * 86400 + 5 * 3600: "6d 5h"}
        spans |= {16 * 86400: "2w 2d", 45 * 86400: "1mo 2w", 400 * 86400: "1y 1mo"}
        for seconds, text in spans.items():
            self.assertEqual(self.chat.age(seconds), text)

    def test_recorder_passes_text_on_and_records_whole_lines(self):
        chat = self.chat
        chat.new()
        stream = mock.Mock()
        recorder = chat.Recorder(stream, "out")
        for text in ("one", "\n", "two\nthr"):
            recorder.write(text)
        self.assertEqual([event["text"] for event in chat.events], ["one\n", "two\n"])
        self.assertEqual(stream.write.call_count, 3)

    def test_a_command_is_echoed_when_it_first_shows_something(self):
        import contextvars

        import extensions.input as box

        chat = self.chat
        chat.new()
        screen = self.enterContext(mock.patch.object(box.ui, "terminal", io.StringIO()))
        self.enterContext(mock.patch.object(os, "get_terminal_size", return_value=os.terminal_size((80, 24))))
        recorder = chat.Recorder(box.Screen(), "out")
        box.typed.set("/help")
        contextvars.Context().run(recorder.write, "of another task\n")  # as a turn that writes meanwhile: not the command's
        self.assertNotIn("/help", screen.getvalue())
        recorder.write("its output\n")
        recorder.write("more\n")
        self.assertEqual(screen.getvalue().count("/help"), 1)
        self.assertLess(screen.getvalue().index("/help"), screen.getvalue().index("its output"))
        self.assertEqual([event["text"] for event in chat.events], ["of another task\n", "/help", "its output\n", "more\n"])
        box.typed.set("/model")  # a dialog that was left shows nothing, and a command that echoes its call says it itself
        box.echo("/model gpt")
        self.assertEqual((box.typed.get(), screen.getvalue().count("/model")), ("", 1))

    def test_a_window_with_a_new_width_gets_the_chat_drawn_again_once_it_rests(self):
        import extensions.input as box

        chat = self.chat
        chat.new()
        chat.events[:] = [{"kind": "in", "text": "question"}, {"kind": "out", "text": "answer\n"}]
        screen = self.enterContext(mock.patch.object(box.ui, "terminal", io.StringIO()))
        self.enterContext(mock.patch.object(os, "get_terminal_size", return_value=os.terminal_size((80, 24))))
        box.resized()  # outside a session nothing is cleared: the scrollback is the user's shell
        self.assertEqual(screen.getvalue(), "")
        with mock.patch.object(sys, "stdout", chat.Recorder(box.Screen(), "out")):
            box.resized()
        self.assertRegex(screen.getvalue(), r"(?s)^\x1b\[2J\x1b\[3J.*question.*answer")
        recorder = chat.Recorder(box.Screen(), "out")  # what was written with a mark is recorded whole, and laid out for every window
        with mock.patch.object(box.ui, "marked", True), mock.patch.object(sys, "stdout", recorder):
            box.ui.write("a **bold** reply of the model\n\n- one", mark="md")
            box.ui.write(f"a row that is cut{box.ui.CUT} 9s")
            self.assertEqual([event["text"].count("\n") for event in chat.events[2:]], [3, 1])
            screen.seek(0), screen.truncate()
            with mock.patch.object(os, "get_terminal_size", return_value=os.terminal_size((16, 24))):
                box.resized()
        rows = [box.CODE.sub("", row).replace("\x1b[K", "").strip() for row in screen.getvalue().split("\r\n")]
        self.assertEqual(rows[-6:-1], ["a bold reply", "of the model", "", "• one", "a row that… 9s"])

        async def drag() -> None:
            for _ in range(3):
                box.resizing()
            await asyncio.sleep(0.05)

        self.enterContext(mock.patch.object(box, "SETTLE", 0.01))
        self.enterContext(mock.patch.object(box, "window", os.terminal_size((80, 40))))
        with mock.patch.object(box, "resized") as resized, mock.patch.object(box, "refresh") as refresh:
            asyncio.run(drag())  # height only
            asyncio.run(drag())  # unchanged
            refresh.assert_called_once_with()
            resized.assert_not_called()
            with mock.patch.object(os, "get_terminal_size", return_value=os.terminal_size((50, 24))):
                asyncio.run(drag())
            resized.assert_called_once_with()  # a drag is one resize
            resized.reset_mock()
            with mock.patch.object(box, "boxes", [box.Box(drawn=[1] * 25)]):
                box.window = os.terminal_size((80, 40))
                box.settled()  # part of the old menu is now in scrollback
            resized.assert_called_once_with()


class LauncherTest(unittest.TestCase):
    def test_shortest_name_that_leads_to_this_installation(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.dict(os.environ, PATH=str(folder)))
        self.assertTrue(paths.launcher().endswith("__main__.py"))
        for name, text in (("a0lite", f'exec python "{paths.ROOT}/__main__.py"'), ("a0", "another tool")):
            (folder / name).write_text(text)
            (folder / name).chmod(0o755)
        self.assertEqual(paths.launcher(), "a0lite")
        (folder / "a0").write_text(f'exec python "{paths.ROOT}/__main__.py"')
        self.assertEqual(paths.launcher(), "a0")
