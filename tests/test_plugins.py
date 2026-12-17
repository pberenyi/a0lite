"""Plugins: what is on and what is off, the closest copy, trust, versions, and installing from a source served by the test."""

import io
import json
import os
import re
import sys
import tarfile
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from core import commands, config, extensions, paths

REPOS = {  # what the served GitHub has: repository -> revision and files
    "Jack/Tools": ("aaa1111", {
        "plugin.json": json.dumps({"name": "jack/tools", "version": "1.0", "a0lite": ">=99", "dependencies": {"jack/library": ">=2"}}),
        "install.py": "import pathlib, sys\npathlib.Path('ran').write_text(sys.executable)\nprint('set up')",
    }),
    "jack/library": ("bbb2222", {"plugin.json": json.dumps({"version": "1.5"}), "extensions/ext.py": "LOADED = True"}),
    "jack/bad-name": ("ccc3333", {"plugin.json": json.dumps({"name": "Bad Name"})}),
}
SECRET = {"jack/library": "token key"}  # private: found only with this header


class GitHub(BaseHTTPRequestHandler):
    def do_GET(self):
        raw = re.fullmatch(r"/([^/]+/[^/]+)/HEAD/plugin.json", self.path)
        packed = re.fullmatch(r"/repos/([^/]+/[^/]+)/tarball/", self.path)
        repo = (raw or packed)[1]
        if repo not in REPOS or SECRET.get(repo, self.headers["Authorization"]) != self.headers["Authorization"]:
            return self.send_error(404)
        revision, files = REPOS[repo]
        body = io.BytesIO()
        if raw:
            body.write(files["plugin.json"].encode())
        else:
            with tarfile.open(fileobj=body, mode="w:gz") as archive:
                for name, text in files.items():
                    info = tarfile.TarInfo(f"{repo.replace('/', '-')}-{revision}/{name}")
                    info.size = len(text)
                    archive.addfile(info, io.BytesIO(text.encode()))
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body.getvalue())

    def log_message(self, *args):
        pass


class PluginsTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.cwd = self.home / "work"
        self.enterContext(mock.patch.object(paths, "HOME", self.home / ".a0lite"))
        self.enterContext(mock.patch.object(config, "layers", None))  # a process that has read no config yet
        self.enterContext(mock.patch.dict(sys.modules))
        self.enterContext(mock.patch.dict(os.environ, HOME=str(self.home)))
        self.addCleanup(extensions._before.clear)
        self.addCleanup(extensions._after.clear)
        self.addCleanup(extensions._wrap.clear)
        self.addCleanup(os.chdir, os.getcwd())
        (self.cwd / ".a0lite").mkdir(parents=True)
        paths.personal().mkdir(parents=True)
        os.chdir(self.cwd)

    def write(self, path: str, text: str = "") -> None:
        file = self.home / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)

    def load(self):
        extensions.load()
        import extensions.plugins as manager

        self.written = []
        extensions.before("core.ui.write")(lambda call: setattr(call, "result", self.written.append(call.args[0])))
        return manager

    def test_bundled_extensions_never_import_a_plugin(self):
        for file in (paths.ROOT / "extensions").glob("*.py"):  # or turning the plugin off would break them
            self.assertIsNone(re.search(r"^\s*(from|import) plugins\b", file.read_text(), re.M), file.name)

    def test_tips_come_from_config_roots_and_plugins_that_are_on_and_show_under_a_running_answer(self):
        self.write(".a0lite/config/.a0lite/tips.txt", "  My   own tip \n\nMy own tip\n" + "long " * 60)
        self.write(".a0lite/config/.a0lite/plugins/acme/tools/tips.txt", "Tip of a plugin")
        self.write(".a0lite/config/.a0lite/config.json", '{"plugins": {"a0lite/goal": false}}')
        self.load()
        import extensions.progress as progress

        tips = sys.modules["plugins.a0lite.tips.extensions.tips"]
        found = tips.tips()
        self.assertEqual((found[0], found.count("My own tip"), "Tip of a plugin" in found), ("My own tip", 1, True))
        self.assertIn("Change how much of a tool call is shown with /verbosity", found)  # the plugin's own
        self.assertFalse([tip for tip in found if "/goal" in tip])  # a plugin that is off brings none
        self.assertEqual(progress.rows(), [])  # nothing runs: no tip
        running = mock.patch.multiple(progress, ticker=True, line=lambda text: text)  # as while an answer is made
        with running, mock.patch.object(tips.time, "time", return_value=0):
            self.assertEqual(progress.rows()[-2:], ["Working", " └ Tip: My own tip"])
        with running, mock.patch.object(tips.time, "time", return_value=tips.EVERY):
            under = progress.rows()[-2:]  # the next one, a long one: on two rows, cut behind them
            self.assertTrue(under[0].startswith(" └ Tip: long long") and under[1].startswith("   long"), under)
        tips.show()
        self.assertEqual(self.written[-1].split("\n")[0], "My own tip")

    def test_session_start_uses_the_plugins_loaded_at_boot(self):
        self.write(".a0lite/config/.a0lite/config.json", '{"plugins": {"a0lite/goal": true, "acme/missing": true, "a0lite/gemini": false}}')
        manager = self.load()
        self.assertNotIn("gemini", config.load()["providers"])
        with mock.patch.object(manager.box, "on_terminal", return_value=True), mock.patch.object(manager.plugins, "found", side_effect=AssertionError):
            manager.missing(None)
        self.assertIn("plugins install acme/missing", self.written[0])
        self.assertNotIn("a0lite/goal", self.written[0])

    def test_what_is_off_brings_nothing_and_the_closest_copy_is_the_whole_plugin(self):
        self.write(".a0lite/config/.a0lite/plugins/acme/tools/extensions/ext.py", "LEVEL = 'home'")
        self.write(".a0lite/config/.a0lite/plugins/acme/tools/helpers/old.py")
        self.write("work/.a0lite/plugins/acme/tools/extensions/ext.py", "LEVEL = 'project'")
        self.write(".a0lite/config/.a0lite/plugins/acme/off/plugin.json", '{"disabled": true, "dependencies": {"acme/Tools": ">=1", "x/y": ""}}')
        self.write(".a0lite/config/.a0lite/plugins/acme/off/extensions/ext.py", "raise RuntimeError('off')")
        self.write(".a0lite/config/.a0lite/plugins/acme/off/skills/hidden/SKILL.md")
        self.write(".a0lite/config/.a0lite/plugins/acme/off/prompts/hidden.md", "hidden")
        self.write(".a0lite/config/.a0lite/config.json", '{"plugins": {"a0lite/goal": false}}')
        manager = self.load()
        import extensions.skills as skills
        from core import plugins

        self.assertEqual(sys.modules["plugins.acme.tools.extensions.ext"].LEVEL, "home")  # the project is not trusted yet
        self.assertEqual([p.name for p in plugins.enabled()][:2], ["a0lite/acp", "a0lite/anthropic"])
        self.assertIsNone(commands.find("goal"))  # a built-in plugin that is off: no command, no prompt
        self.assertIsNotNone(commands.find("transcript"))
        self.assertEqual(config.load()["providers"]["codex"]["api"], "codex")  # a plugin brings its own preset
        with self.assertRaises(LookupError):
            config.prompt("goal")
        self.assertNotIn("plugins.acme.off.extensions.ext", sys.modules)
        self.assertNotIn("hidden", skills.discover())

        manager.switch("acme/off", True)
        saved = paths.personal() / "config.json"  # without a trusted project, settings are the user's
        self.assertEqual(json.loads(saved.read_text())["plugins"], {"a0lite/goal": False, "acme/off": True})
        self.assertNotIn("hidden", skills.discover())  # what is loaded stays as it was until a restart
        problems = manager.problems(plugins.found()["acme/off"])
        self.assertEqual(problems, ["needs acme/tools >=1, installed is without a version", "needs x/y, which is not installed"])
        manager.switch("acme/off", False)  # as the plugin says itself: nothing to save
        manager.switch("a0lite/goal", True)
        self.assertEqual(json.loads(saved.read_text())["plugins"], {})

        paths.set_trust(self.cwd, True)
        manager.switch("acme/tools", False)  # for this project only, kept outside of it
        self.assertEqual(json.loads((paths.personal(self.cwd) / "config.json").read_text()), {"plugins": {"acme/tools": False}})
        manager.switch("acme/tools", True)
        for name in [name for name in sys.modules if name.startswith("plugins")]:
            del sys.modules[name]  # as a restart
        manager.switch("acme/off", True)
        self.write(".a0lite/config/.a0lite/plugins/acme/off/extensions/ext.py", "")
        extensions.load()
        self.assertEqual(config.prompt("hidden"), "hidden")
        self.assertIn("hidden", skills.discover())
        self.assertEqual(sys.modules["plugins.acme.tools.extensions.ext"].LEVEL, "project")
        with self.assertRaises(ImportError):  # the further copy adds no files to the closer one
            import plugins.acme.tools.helpers.old  # noqa: F401

    def test_versions_meet_requirements(self):
        manager = self.load()
        for have, wanted, met in (("1.2", ">=1.2,<2", True), ("2.0", ">=1.2,<2", False), ("1.2.0", "==1.2", True), ("1.3", "1.2", True),
                                  ("1.1", "1.2", False), ("0.1", "", True), ("0.1", "*", True), ("1.0", "!=1", False), ("1", "what", False)):
            self.assertEqual(manager.satisfies(have, wanted), met, (have, wanted))

    async def test_a_plugin_is_checked_installed_with_what_it_needs_updated_and_removed(self):
        manager = self.load()
        import extensions.github as github
        from core import plugins

        server = ThreadingHTTPServer(("127.0.0.1", 0), GitHub)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        github.RAW = github.API = f"http://127.0.0.1:{server.server_port}"

        await manager.manage("check Jack/Tools")  # the private dependency is not found without a token
        self.assertIn("jack/tools  1.0  (not installed)\n  Warning: needs A0 Lite >=99, this is ", self.written[-1])
        self.assertIn("\n  jack/library    (cannot be installed: GitHub answered 404 for jack/library", self.written[-1])
        await manager.manage("check jack/bad-name")
        self.assertIn("cannot be installed: its name must be author/repo", self.written[-1])
        self.assertTrue(self.written[-1].startswith("Bad Name "))

        import extensions.input as box

        asked = []  # at a terminal a token is asked for, tried, and gone when the command is done
        with mock.patch.object(box, "asking", lambda: True), mock.patch.object(box, "run", mock.AsyncMock(side_effect=lambda b: asked.append(b.secret) or "key")):
            await manager.manage("check jack/library")
        self.assertEqual((asked, github.token), ([True], ""))
        self.assertEqual(self.written[-1], "jack/library  1.5  (not installed)")

        os.environ["GITHUB_TOKEN"] = "key"
        self.assertEqual(await manager.manage("install Jack/Tools"), 1)  # nobody to ask, and no -y
        self.assertIn("  jack/library  1.5  (not installed)\n    Warning: >=2 is asked for, this is 1.5", self.written[-3])
        self.assertEqual(plugins.found().keys() & {"jack/tools", "jack/library"}, set())
        self.assertIsNone(await manager.manage("install -y Jack/Tools"))  # warnings do not stop it
        tools = plugins.found()["jack/tools"]
        self.assertEqual(tools.path, paths.personal() / "plugins/jack/tools")
        self.assertEqual(manager.record(tools), {"source": "github:Jack/Tools", "revision": "aaa1111"})
        self.assertEqual((tools.path / "ran").read_text(), sys.executable)  # its install.py, in this Python
        self.assertIn("set up", self.written)
        self.assertIn("Installed jack/tools, jack/library\nWarning: jack/tools needs A0 Lite >=99", self.written[-2])
        self.assertIn("Warning: jack/tools needs jack/library >=2, installed is 1.5", self.written[-2])
        self.assertEqual(manager.installed("github:jack/tools@v2").name, "jack/tools")

        await manager.manage("update")
        self.assertEqual(self.written[-1], "Nothing to update")
        with mock.patch.dict(REPOS, {"jack/library": ("ddd4444", {"plugin.json": '{"version": "2.0"}'})}):
            await manager.manage("update jack/library")
        self.assertTrue(self.written[-2].startswith("Updated jack/library\n"))
        self.assertNotIn("needs jack/library", self.written[-2])  # which is new enough now
        self.assertFalse((plugins.found()["jack/library"].path / "extensions").exists())  # replaced, not merged
        await manager.manage("remove jack/library")
        self.assertNotIn("jack/library", plugins.found())
        with self.assertRaises(ValueError):
            await manager.manage("remove a0lite/goal")  # built in: it can be turned off


if __name__ == "__main__":
    unittest.main()
