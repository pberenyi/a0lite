"""Configuration: the `config.json` and `.env` files of all config roots, merged, the closest root winning.

A process keeps its settings. An optional local layer receives both settings and secrets.
"""

import copy
import fcntl
import json
import os
import re
import tempfile
from contextlib import contextmanager
from pathlib import Path

from core import paths
from core.extensions import UNSET, Call, before, extensible


started: dict[str, str] = {}  # the environment this process was started with, before .env files joined it
layers: dict[Path, dict] | None = None  # retained so forgetting a setting reveals the next layer
settings: dict = {}
local: Path | None = None


def merge(base: dict, new: dict) -> dict:
    """Put new values into base, going into dicts that both have."""
    for key, value in new.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            merge(base[key], value)
        else:
            base[key] = value
    return base


def closest() -> Path:
    """The config root settings are saved to: the local layer or the user's own for the closest folder that has any root, else the global one."""
    if local:
        return local
    first = paths.roots()[0]
    if first == paths.ROOT:
        return paths.personal()
    return first if first.is_relative_to(paths.HOME / "config") else paths.personal(first.parent)


def variable(line: str) -> tuple[str, str]:
    """Name and value of a .env line such as `NAME=value`, `export NAME="value"` or `NAME=value # comment`; an empty name for any other."""
    name, equals, value = line.strip().removeprefix("export ").partition("=")
    if not equals or name.strip().startswith("#"):
        return "", ""
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return name.strip(), value[1:-1]  # quoted: a # inside stays
    value = value.split(" #", 1)[0].strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1]
    return name.strip(), value


@contextmanager
def locked():
    """Serialize shared edits on the stable home directory while individual files are replaced."""
    paths.HOME.mkdir(parents=True, exist_ok=True)
    directory = os.open(paths.HOME, os.O_RDONLY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        yield
    finally:
        os.close(directory)


@extensible
def write(file: Path, text: str) -> None:
    """Replace the text of a file in one step and keep its mode."""
    file.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=file.parent, delete_on_close=False) as new:
        new.write(text.encode("utf-8"))
        new.close()
        if file.exists():
            os.chmod(new.name, file.stat().st_mode)
        os.replace(new.name, file)


def parse(text: str, source: str) -> dict:
    """Read one JSON object, naming its source on failure."""
    try:
        values = json.loads(text)
    except ValueError as error:
        raise ValueError(f"{source}: {error}") from error
    if not isinstance(values, dict):
        raise ValueError(f"Expected a JSON object in {source}")
    return values


def read(file: Path) -> dict:
    """A settings file, empty if absent."""
    return parse(file.read_text(encoding="utf-8"), str(file)) if file.is_file() else {}


def update(edit=None, *, persist=True) -> None:
    """Merge the layers at startup and after local edits. Apply edits separately to the latest file on disk."""
    global layers, settings
    if layers is None:
        files = (root / "config.json" for root in reversed(paths.roots()))
        layers = {file: read(file) for file in files}
    if local and (file := local / "config.json") not in layers:
        layers[file] = read(file)
    if edit:
        file = closest() / "config.json"
        edit(layers.setdefault(file, {}))
    merged = {}
    for layer in layers.values():
        merge(merged, copy.deepcopy(layer))
    settings = merged
    if edit and persist:
        with locked():
            current = read(file)
            if edit(current) is not UNSET:
                write(file, json.dumps(current, indent=2) + "\n")


@extensible
def load() -> dict:
    """The config of this process as one dict, the caller's own: the files as it read them once, and what it changed since."""
    if layers is None:
        update()
    return copy.deepcopy(settings)


@extensible
def save(values: dict, *, persist: bool = True) -> None:
    """Merge values into this process and, by default, its writable config.json."""
    update(lambda layer: merge(layer, copy.deepcopy(values)), persist=persist)


@extensible
def forget(*keys: str) -> None:
    """Take the value under this path of keys out of this process's config and the saved config.json, so the further roots decide it again."""
    def remove(layer):
        for key in keys[:-1]:
            layer = layer.get(key, {})
        return layer.pop(keys[-1], UNSET)

    update(remove)


@extensible
def env() -> dict[str, str]:
    """The variables in the .env files of all config roots."""
    found = {}
    for root in reversed(paths.roots()):
        found.update(variables(root))
    if local:
        found.update(variables(local))
    return found


def variables(root: Path) -> dict[str, str]:
    """The variables of one root."""
    file = root / ".env"
    if not file.is_file():
        return {}
    text = file.read_text(encoding="utf-8")
    if "\0" in text:
        raise ValueError(f"Invalid environment in {file}")
    return {key: value for key, value in map(variable, text.splitlines()) if key}


@extensible
def set_env(name: str, value: str) -> None:
    """Set a variable for this process and keep it in the `.env` of the local or global root, readable by the user only."""
    os.environ[name] = value
    file = (local or paths.personal()) / ".env"
    with locked():
        kept = []
        if file.exists():
            kept = [line for line in file.read_text(encoding="utf-8").splitlines() if variable(line)[0] != name]
        line = value if re.fullmatch(r"[^\s\"'#]+", value) else f'"{value}"'  # quoted, a value with spaces or a # survives
        write(file, "\n".join([*kept, f"{name}={line}"]) + "\n")
        file.chmod(0o600)


@extensible
def prompt(name: str) -> str:
    """The text of `prompts/<name>.md` of the closest config root that has it, else of the plugin that brings it."""
    from core import plugins  # here, as it is built on this module

    folders = [*(root / "prompts" for root in paths.roots()), *plugins.folders("prompts")]
    file = next((file for folder in folders if (file := folder / f"{name}.md").is_file()), None)
    if file is None:
        raise LookupError(f"No prompt {name!r} in the prompts/ of any config root or loaded plugin")
    return file.read_text(encoding="utf-8").strip()


@extensible
def resolve(value: str) -> str:
    """A config value as it is meant: `$NAME` stands for the environment variable NAME."""
    return os.environ.get(value[1:], "") if value.startswith("$") else value


@before("core.kernel.run")
def load_env(call: Call) -> None:
    """Variables from .env files join the environment at boot; one that is already set stays."""
    started.update(os.environ)
    for name, value in env().items():
        os.environ.setdefault(name, value)

