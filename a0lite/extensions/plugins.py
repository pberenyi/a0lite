"""`/plugins`: the plugins that are there, turned on and off, checked at their source, installed, updated and removed."""

import asyncio
import json
import operator
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from core import config, paths, plugins, ui
from core.commands import command
from core.extensions import Call, after, extensible

from . import agent, commands, header, session
from . import input as box

RECORD = ".install.json"  # in an installed plugin: the source it came from and its revision there
NAME = re.compile(r"[a-z_][a-z0-9_]*/[a-z_][a-z0-9_]*")  # a plugin is imported under its name
COMPARE = {">=": operator.ge, "<=": operator.le, "==": operator.eq, "!=": operator.ne, ">": operator.gt, "<": operator.lt}
OPTIONS = {
    "list": "Write the plugins and whether they are on",
    "on": "Turn a plugin on: on <author/repo>",
    "off": "Turn a plugin off: off <author/repo>",
    "check": "Show a plugin and what it depends on, installing nothing: check <source>",
    "install": "Install a plugin and what it depends on: install [-y] <source>",
    "update": "Download installed plugins again: update [<author/repo>]",
    "remove": "Delete an installed plugin: remove <author/repo>",
}
CAUTION = (
    "A plugin is code of someone else. It runs with your permissions and reaches your files and keys,"
    " from the moment it is installed. Install only what you trust."
)


def version(text: str) -> tuple[int, ...]:
    """A version such as `1.2.0` as numbers to compare; zeros at its end say nothing."""
    numbers = [int(number) for number in re.findall(r"\d+", text)]
    while numbers and not numbers[-1]:
        numbers.pop()
    return tuple(numbers)


@extensible
def satisfies(have: str, wanted: str) -> bool:
    """Whether a version meets a requirement such as `>=1.2,<2` or `1.2.*`: comparisons joined by commas, a bare version is `>=`."""

    def meets(clause: str) -> bool:
        found = re.fullmatch(r"\s*(>=|<=|==|!=|>|<)?\s*(\d[\w.*]*)\s*", clause)
        if not found:
            return False
        compare, asked = found[1] or ">=", found[2]
        if asked.endswith(".*"):  # a wildcard stands for the versions that begin with the numbers it names
            equal = version(have)[: len(version(asked[:-2]))] == version(asked[:-2])
            return not equal if compare == "!=" else equal
        return COMPARE[compare](version(have), version(asked))

    return all(meets(clause) for clause in wanted.split(",") if clause.strip() not in ("", "*"))


def source(text: str) -> str:
    """A plugin source in full, `kind:author/repo[@ref]`: without a kind it is on GitHub."""
    return text if ":" in text else f"github:{text}"


def slug(src: str) -> str:
    """The name a plugin from this source has unless its plugin.json gives one: lowercase, `_` for all a name cannot hold."""
    return re.sub(r"[^a-z0-9_/]", "_", src.partition(":")[2].partition("@")[0].lower())


def record(plugin: plugins.Plugin) -> dict:
    """What was noted when the plugin was installed; nothing for one that was put there by hand or is built in."""
    file = plugin.path / RECORD
    return json.loads(file.read_text(encoding="utf-8")) if file.is_file() else {}


def on() -> set[str]:
    return {plugin.name for plugin in plugins.enabled()}


@extensible
def installed(src: str) -> plugins.Plugin | None:
    """The plugin that came from this source, or else the one with the name the source would get."""
    found, repo = plugins.found(), src.partition("@")[0].lower()
    return next((p for p in found.values() if record(p).get("source", "").partition("@")[0].lower() == repo), found.get(slug(src)))


def fits(meta: dict) -> list[str]:
    """What to say when a plugin.json asks for another A0 Lite than this one."""
    return [] if satisfies(header.version(), meta.get("a0lite", "")) else [f"needs A0 Lite {meta['a0lite']}, this is {header.version()}"]


@extensible
def problems(plugin: plugins.Plugin) -> list[str]:
    """What may keep an installed plugin from working: the A0 Lite it asks for, a plugin it needs that is missing, off or old."""
    found = fits(plugin.meta)
    for needed, wanted in plugin.meta.get("dependencies", {}).items():
        if not (other := installed(source(needed))):
            found.append(f"needs {needed}, which is not installed")
        elif other.name not in on():
            found.append(f"needs {other.name}, which is off")
        elif not satisfies(have := other.meta.get("version", ""), wanted):
            found.append(f"needs {other.name} {wanted}, installed is {have or 'without a version'}")
    return found


@extensible
def warnings() -> list[str]:
    """The problems of all plugins that are on, one line each."""
    return [f"Warning: {plugin.name} {problem}" for plugin in plugins.enabled() for problem in problems(plugin)]


def absent(names) -> list[tuple[str, str]]:
    wanted = config.load().get("plugins", {})
    return [(name, f"not installed: plugins install {name}") for name, enabled in wanted.items() if enabled and name not in names]


@extensible
def listing() -> list[tuple[str, str]]:
    """Every plugin as (name, what to show beside it): on or off, version, title, problems, description. Dialog and list show these."""
    rows, found, enabled = [], plugins.found(), on()
    for plugin in found.values():
        state, meta = "on " if plugin.name in enabled else "off", plugin.meta
        trouble = "".join(f" ! {problem}" for problem in problems(plugin)) if plugin.name in enabled else ""
        about = " · ".join(filter(None, [meta.get("title", "") + trouble, meta.get("description", "")]))  # problems ahead of what may be cut
        rows.append((plugin.name, f"{state}  {meta.get('version', ''):<8}{about}"))
    return rows + absent(found)


@extensible
def switch(name: str, to: bool) -> None:
    """Turn a plugin on or off. Only what differs from the further config roots is saved; the rest is taken out."""
    if name not in plugins.found():
        raise LookupError(f"No plugin {name}")
    config.forget("plugins", name)
    if (name in on()) != to:
        config.save({"plugins": {name: to}})


@extensible
def changed(line: str, result: str) -> None:
    """After plugins changed: the conversation is told, with what is wrong now, and a session starts again to load them."""
    agent.note(f"/plugins {line}", "\n".join([result, *warnings()]))
    if session.local():
        commands.reload("")
    ui.write("A running session loads it with /reload")


@extensible
async def choose() -> None:
    """The dialog of all plugins: Enter turns the highlighted one on or off, at once. Closing it reloads after a change."""
    was = on()

    def toggle(dialog: box.Box, key: str) -> bool:
        if key != "enter":
            return False
        if (shown := box.completions(dialog)) and (name := shown[dialog.picked()][0]) in plugins.found():
            switch(name, name not in on())
            dialog.choices = listing()
        return True

    await box.run(box.Box(label="Plugins: Enter turns on or off, Esc closes", choices=listing(), on_key=toggle))
    if on() != was:
        changed("", "\n".join(f"{name} is {'on' if name in on() else 'off'}" for name in sorted(on() ^ was)))


@extensible
async def manifest(src: str, ask: bool = True) -> dict:
    """The plugin.json of a plugin at its source, read without installing it. Each kind of source is an extension.

    With `ask` a source the user did not name itself, a dependency, asks for nothing: where a token would be
    needed it just fails, so no missing name can bring a question.
    """
    raise LookupError(f"Unknown plugin source: {src}")


@extensible
async def download(src: str, folder: Path) -> str:
    """Put the files of a plugin from its source into a new folder; the revision they have there, such as a commit."""
    raise LookupError(f"Unknown plugin source: {src}")


@extensible
async def scan(src: str, wanted: str = "", depth: int = 0, rows: list[dict] | None = None) -> list[dict]:
    """A plugin source and all it depends on as rows, the plugin first, read from their plugin.json without installing.

    A row has `source`, `depth`, `name`, `meta`, `installed` (the plugin, when it is), `error` (why it cannot be
    installed) and `warnings` (what may keep it from working, which stops nothing). A source is looked at once.
    """
    rows = [] if rows is None else rows
    if any(row["source"] == src for row in rows):
        return rows
    have = installed(src)
    rows.append(row := {"source": src, "depth": depth, "name": slug(src), "meta": {}, "installed": have, "error": "", "warnings": []})
    try:
        row["meta"] = meta = have.meta if have else await manifest(src, ask=depth == 0)
    except Exception as e:
        row["error"] = str(e)
        return rows
    row["name"] = name = have.name if have else meta.get("name") or slug(src)
    if not have and not NAME.fullmatch(name):
        row["error"] = "its name must be author/repo in lowercase letters, digits and _"
    elif not have and name in plugins.found():
        row["error"] = "another plugin has this name"
    row["warnings"] += fits(meta) + ["is turned off"] * bool(have and name not in on())
    if not satisfies(meta.get("version", ""), wanted):
        row["warnings"].append(f"{wanted} is asked for, this is {meta.get('version') or 'without a version'}")
    for needed, version in meta.get("dependencies", {}).items():
        await scan(source(needed), version, depth + 1, rows)
    return rows


@extensible
def report(rows: list[dict]) -> str:
    """The rows of a scan as a tree: name, version, title and state, the warnings of each under it."""
    lines = []
    for row in rows:
        state = f"cannot be installed: {row['error']}" if row["error"] else "installed" if row["installed"] else "not installed"
        about = " ".join(filter(None, (row["meta"].get("version"), row["meta"].get("title"))))
        lines.append(f"{'  ' * row['depth']}{row['name']}  {about}  ({state})")
        lines += [f"{'  ' * row['depth']}  Warning: {warning}" for warning in row["warnings"]]
    return "\n".join(lines)


@extensible
async def place(src: str, name: str, known: str = "") -> str:
    """Download a plugin to `plugins/<name>` of the global config root, replacing what is there, and run its `install.py`.

    Returns its revision. When that is the known one, nothing is changed.
    """
    target = paths.personal() / "plugins" / name
    with tempfile.TemporaryDirectory() as folder:
        new = Path(folder) / "plugin"
        if (revision := await download(src, new)) == known:
            return revision
        (new / RECORD).write_text(json.dumps({"source": src, "revision": revision}), encoding="utf-8")
        shutil.rmtree(target, ignore_errors=True)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(new, target)
    if (target / "install.py").is_file():  # the plugin's own setup, in this Python, with the installer's uv in reach
        if known and box.asking() and await box.run(box.Box(label=f"install.py of {name} runs with your permissions. Run it?", choices=[("run", ""), ("skip", "")])) != "run":
            ui.write(f"install.py of {name} skipped")
            return revision
        env = {**os.environ, "PATH": f"{paths.HOME / 'bin'}{os.pathsep}{os.environ.get('PATH', '')}"}
        script = [sys.executable, "install.py"]
        ran = await asyncio.to_thread(subprocess.run, script, cwd=target, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True)
        ui.write("\n".join(filter(None, ((ran.stdout + ran.stderr).strip(), f"Warning: install.py of {name} failed" * bool(ran.returncode)))), end="")
    return revision


@extensible
async def install(src: str, yes: bool = False) -> int | None:
    """Install a plugin and what it depends on, after showing what that is. Warnings do not stop it; the user decides."""
    rows = await scan(src)
    new = [row for row in rows if not row["installed"] and not row["error"]]
    ui.write(report(rows))
    if not new:
        ui.write("Nothing to install")
        return int(bool(rows[0]["error"]))
    ui.write(ui.paint(CAUTION, "warning"))
    if not yes:
        if not box.asking():
            ui.write("Nothing was installed. With -y it is.")
            return 1
        choices = [("install", ", ".join(row["name"] for row in new)), ("cancel", "")]
        if await box.run(box.Box(label="Install? " + CAUTION, choices=choices)) != "install":
            return None
    for row in new:
        await place(row["source"], row["name"])
    changed(f"install {src}", "Installed " + ", ".join(row["name"] for row in new))


@extensible
async def update(name: str = "") -> None:
    """Bring an installed plugin, or all of them, to what its source has now."""
    if name and name not in plugins.found():
        raise LookupError(f"No plugin {name}")
    new = []
    for plugin in (p for p in plugins.found().values() if name in ("", p.name)):
        if src := (noted := record(plugin)).get("source"):
            new += [plugin.name] * (await place(src, plugin.name, noted["revision"]) != noted["revision"])
        elif name:
            raise LookupError(f"{name} was not installed from a source")
    changed(f"update {name}".strip(), "Updated " + ", ".join(new)) if new else ui.write("Nothing to update")


@extensible
def remove(name: str) -> None:
    """Delete a plugin that was installed into the global config root. One from elsewhere, such as a built-in one, can only be turned off."""
    if not (plugin := plugins.found().get(name)):
        raise LookupError(f"No plugin {name}")
    if not plugin.path.is_relative_to(paths.personal() / "plugins"):
        raise ValueError(f"{name} is in {plugin.path.parent.parent}, not installed: it can be turned off")
    shutil.rmtree(plugin.path)
    config.forget("plugins", name)
    changed(f"remove {name}", f"Removed {name}")


@after("core.kernel.start", order=1)  # under the header
def missing(call: Call) -> None:
    """Plugins that the config turns on and that are not there are named when a session starts."""
    if box.on_terminal() and (rows := absent({plugin.name for plugin in plugins.loaded})):
        ui.write(ui.paint("▲ ", "warning") + ui.paint("Plugins " + "; ".join(text for _, text in rows), "muted"))


@command("plugins", "List plugins and turn them on or off", "plugin", options=OPTIONS)
@extensible
async def manage(args: str) -> int | None:
    """The command: without arguments the dialog, or the list where nobody can be asked."""
    words = [word for word in args.split() if word != "-y"]
    action, name = (*words, "", "")[:2]
    if not name and action not in ("", "list", "update"):
        raise ValueError(f"Which plugin? plugins {action} <author/repo>")
    if action in ("on", "off"):
        switch(name, action == "on")
        return changed(f"{action} {name}", f"{name} is {action}")
    if action == "check":
        return ui.write(report(await scan(source(name))))
    if action == "install":
        return await install(source(name), "-y" in args.split())
    if action == "update":
        return await update(name)
    if action == "remove":
        return remove(name)
    if action not in ("", "list"):
        raise ValueError(f"plugins {action} is not known: on, off, check, install, update, remove")
    if action or not box.asking():
        return ui.write("\n".join(f"{name:<24} {text}{ui.CUT}" for name, text in listing()) or "No plugins")
    await choose()
