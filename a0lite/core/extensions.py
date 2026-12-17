"""Extension system: any @extensible function can be extended before, after and around its call.

    @after("core.commands.list_commands")
    def my_extension(call): ...

    @wrap("extensions.llm.send")
    async def locked(call, proceed):
        async with lock:
            return await proceed()

@before extensions run ahead of the original function, @after extensions behind it, @wrap extensions around all of that.
Within each kind the lower `order` runs first.
"""

import importlib
import inspect
import sys
import types
from dataclasses import dataclass, field
from functools import partial, wraps
from pathlib import Path
from typing import Any, Callable

UNSET: Any = object()  # Call.result until the original function or an extension sets it

Registry = dict[str, list[tuple[int, Callable]]]  # target -> [(order, extension)] sorted by order
_before: Registry = {}
_after: Registry = {}
_wrap: Registry = {}


@dataclass
class Call:
    """One call of an @extensible function, handed to each of its extensions to inspect and change."""

    func: Callable  # the original function
    args: tuple  # change before the call to alter its input
    kwargs: dict
    result: Any = UNSET  # set before the call to skip the original; change after it to alter the output
    exception: BaseException | None = None  # what the original raised, a cancellation too; set to raise it, clear after the call to swallow it
    _extras: dict[str, Any] = field(default_factory=dict)  # free space for extensions, lives for this call


def _extend(registry: Registry, target: str, order: int):
    def register(extension: Callable) -> Callable:
        entries = registry.setdefault(target, [])
        entries.append((order, extension))
        entries.sort(key=lambda entry: entry[0])  # stable: equal orders keep load order
        return extension

    return register


def before(target: str, order: int = 0):
    """Run the decorated function before the @extensible function named `module.qualname`."""
    return _extend(_before, target, order)


def after(target: str, order: int = 0):
    """Run the decorated function after the @extensible function named `module.qualname`."""
    return _extend(_after, target, order)


def wrap(target: str, order: int = 0):
    """Run the decorated `function(call, proceed)` around the @extensible function and its other extensions.

    `proceed()` runs them and returns or raises as the call would; what the function returns or raises is how the call ends.
    """
    return _extend(_wrap, target, order)


def extensible(func: Callable) -> Callable:
    """Let extensions run around `func`. Async functions also accept async extensions, and their wraps are async."""
    target = f"{func.__module__}.{func.__qualname__}".replace(".<locals>", "")

    def check(call: Call) -> Any:
        if call.exception:
            raise call.exception
        return None if call.result is UNSET else call.result

    @wraps(func)
    def sync_wrapper(*args, **kwargs):
        call = Call(func, args, kwargs)

        def run() -> Any:
            call.result, call.exception = UNSET, None  # anew, for a wrap that proceeds again
            for _, ext in _before.get(target, ()):
                ext(call)
            check(call)
            if call.result is UNSET:
                try:
                    call.result = func(*call.args, **call.kwargs)
                except BaseException as e:  # an interruption too: the extensions behind it see how the call ended
                    call.exception = e
            for _, ext in _after.get(target, ()):
                ext(call)
            return check(call)

        for _, ext in reversed(_wrap.get(target, ())):  # the lowest order is the outermost
            run = partial(ext, call, run)
        return run()

    @wraps(func)
    async def async_wrapper(*args, **kwargs):
        call = Call(func, args, kwargs)

        async def run() -> Any:
            call.result, call.exception = UNSET, None  # anew, for a wrap that proceeds again
            for _, ext in _before.get(target, ()):
                if inspect.isawaitable(pending := ext(call)):
                    await pending
            check(call)
            if call.result is UNSET:
                try:
                    call.result = await func(*call.args, **call.kwargs)
                except BaseException as e:  # an interruption too: what runs behind sees how the call ended
                    call.exception = e
            for _, ext in _after.get(target, ()):
                if inspect.isawaitable(pending := ext(call)):
                    await pending
            return check(call)

        for _, ext in reversed(_wrap.get(target, ())):  # the lowest order is the outermost
            run = partial(ext, call, run)
        return await run()

    return async_wrapper if inspect.iscoroutinefunction(func) else sync_wrapper


def package(name: str, folders: list[Path]) -> None:
    """Make `name` importable as a package whose modules are looked for in these folders, the first that has one."""
    module = sys.modules[name] = types.ModuleType(name)
    module.__path__ = [str(folder) for folder in folders]
    parent, _, child = name.rpartition(".")
    if parent:
        setattr(sys.modules[parent], child, module)  # so `import a.b` gives an `a` that has `b`


@extensible
def configure(argv: list[str]) -> None:
    """Apply launch settings before selecting plugins."""


def modules(name: str) -> None:
    """Import the extension files of a package once, closest copy first for each name."""
    folders = importlib.import_module(name).__path__
    files = [file for folder in reversed(folders) for file in sorted(Path(folder).glob("[!_]*.py"))]  # the furthest root first
    for stem in dict.fromkeys(file.stem for file in files):  # each name once: the import finds the closest file
        try:
            importlib.import_module(f"{name}.{stem}")
        except Exception as e:
            print(f"a0lite: extension {name}.{stem} failed to load: {e!r}", file=sys.stderr)


def load(argv: list[str] | None = None) -> None:
    """Import every extension module of the hierarchy once; each registers itself via @before / @after."""
    from core import paths, plugins  # here, as they are built on this module

    package("extensions", [root / "extensions" for root in paths.roots()])  # one namespace across all roots
    package("plugins", [])
    modules("extensions")
    configure(argv if argv is not None else [])
    packages = []
    plugins.loaded[:] = plugins.enabled()
    for plugin in plugins.loaded:  # one folder each: a plugin is never mixed from several roots
        author, repo = plugin.name.split("/")
        if not hasattr(sys.modules["plugins"], author):
            package(f"plugins.{author}", [])
        package(f"plugins.{author}.{repo}", [plugin.path])
        if (plugin.path / "extensions").is_dir():
            packages.append(f"plugins.{author}.{repo}.extensions")
    for name in packages:
        modules(name)
