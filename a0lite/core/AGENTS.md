# Core DOX

## Purpose

The kernel. It knows the config hierarchy, loads extensions and dispatches; it does not implement features.

## Ownership

| File | Owns |
| --- | --- |
| `extensions.py` | `extensible`, `before`, `after`, `wrap`, `Call`, `UNSET`, `package()` and `load(argv)` with its `configure(argv)` hook |
| `__init__.py` | `VERSION`, the only place the version is written |
| `paths.py` | `ROOT` (the installation: the folder that holds `core/`), `HOME` (`~/.a0lite`, or the folder `A0LITE_HOME` names, read once at import: another instance, with its own state), `personal()`, `projects()`, `trust()`, `set_trust()`, `roots()`, `launcher()` and `COMMAND` |
| `config.py` | `config.json`, `.env` and `prompts/` of all config roots: reading, merging, saving |
| `plugins.py` | `Plugin`, `found()`, `enabled()`, `loaded`, `folders()`: the plugins of all config roots and which are on |
| `kernel.py` | `main`, `run`, the session (`session`, `start`), the turn (`answer`, `answered`, `busy`, `turn`) and the dispatch chain `attempt` → `handle` → `message` |
| `commands.py` | `Command`, `list_commands`, `command`, `find`, `run` |
| `ui.py` | `write` and `read`, the only way text goes out and comes in; `fail`, `clear`, `terminal`, `number`, `COLORS` and `paint` |

## Local Contracts

### Extension system

- `@extensible` makes a function extendable under the target name `module.qualname`, for example `core.commands.list_commands` or `some.module.Class.method`.
- `@before(target, order=0)` and `@after(target, order=0)` register `extension(call)` to run ahead of or behind the original function. The side is never derived from `order`: `order` only sorts extensions on the same side, lowest first and any integer allowed, so `@after(target, order=-99999)` runs after the original but ahead of the other after-extensions. Equal orders run in load order: the `extensions/` folders first, a closer config level later, then the plugins in alphabetical order.
- Each extension receives the same `Call`:
  - `call.args`, `call.kwargs`: change them in a `@before` extension to alter the input
  - `call.result`: `UNSET` until set. Set it in a `@before` extension and the original function is skipped; change it in an `@after` extension to alter the output
  - `call.exception`: an exception raised by the original function is stored here and raised after the last extension, unless an extension clears it. Setting it raises it. Of an async function a cancellation is stored too, so the extensions behind it run when the call is interrupted and see how it ended; `call.result` is `UNSET` then, as after any exception
  - `call.func`: the original function, for an extension that wants to call it itself
  - `call._extras`: free space shared by all extensions of this one call, gone when the call returns
- `@wrap(target, order=0)` registers `extension(call, proceed)` to run around the function and all its `@before` and `@after` extensions, for what must hold around the whole call whatever happens in it: a lock, a timeout, a `with`. `proceed()` runs them and returns the result or raises, as the call would; what the wrap returns or raises is how the call ends, so one that only stands around it ends with `return proceed()`. It may change `call.args` first, skip `proceed()`, or call it again, which runs everything anew. The lowest `order` is the outermost wrap.
- An exception raised by a `@before` or `@after` extension is not caught: the extensions behind it do not run, the wraps around it see it.
- A sync function takes sync extensions only. An async function takes sync and async extensions; its wraps are async and await `proceed()`.
- The registry is filled once by `load()`. Nothing unregisters.

### Config roots (`paths.py`)

- `projects(cwd)` lists folders requiring trust from the working directory upwards, closest first. A folder qualifies with `.a0lite`, `AGENTS.md` or `.agents/skills`. The instance home and `~/.agents/skills` are global and never trigger a trust question.
- `personal(folder)` is the user's own config root for a folder, `~/.a0lite/config/<the folder's full path>/.a0lite`: the tree mirrors the file system. Without a folder it is the one for `/`, `~/.a0lite/config/.a0lite`, the global root, which applies everywhere. Code reaches the global root as `paths.personal()`.
- `trust(project)` is the user's answer about a project folder, by its path in `~/.a0lite/trust.json`: `True`, `False`, or `None` while the user was not asked. `set_trust(project, trusted)` writes the answer there. A folder cannot write it itself.
- `roots(cwd)` lists the config roots, closest first: for the working directory and each parent up to `/` the user's own root, then the folder's `.a0lite` when the folder is trusted; last the installation. Only folders that exist. `~/.a0lite` itself is never a project's `.a0lite`.
- `roots(skills=True)` also includes each trusted folder's `.agents` after its `.a0lite`, and `~/.agents` once immediately before the installation. Only skill discovery uses this list.

### Config (`config.py`)

- The first `update()` or `load()` reads each `config.json` into `layers`. `update()` merges them into `settings` once and again on local `save` or `forget`. Dicts merge key by key and the closer root wins. Other processes’ changes wait for restart (Zen 14). Each `load()` returns a deep copy and runs its hooks afresh. Ask for settings when needed, never at import.
- `closest()` is the config root settings are saved to: the local layer when selected, otherwise the user’s own root for the closest folder that has any root, falling back to the global root. `save(values)` merges values into the config of this process and into that `config.json`, which it reads anew for it, so what another process saved there meanwhile stays. `forget(*keys)` takes the value under a path of keys out of both, so the further roots decide it again, as this process knows them. A0 Lite never writes into a project's `.a0lite`.
- `save(values, persist=False)` edits the in-memory layer only. Subsequent saves apply just their own edits to disk.
- Launch selects `config.local` once before plugin discovery. Its settings and secrets take precedence over all config roots.
- `.env` files hold `NAME=value` lines; `export`, quotes around the value, `#` comment lines and a ` #` comment behind an unquoted value are accepted. `env()` merges them like the config. At boot (`core.kernel.run`) `env()` joins `os.environ`; a variable that is already set in the environment stays. `started` keeps the environment as it was before that, for reloads and workers that must read their own config roots.
- `set_env(name, value)` sets the variable in this process and writes it to the `.env` of the local layer or, by default, the global root, replacing an earlier line for it; the file gets mode `600`.
- `resolve(value)`: a config value starting with `$` names an environment variable, anything else is taken as written. Secrets are stored in `.env` and referred to from `config.json`; code that needs one calls `resolve`.
- `prompt(name)` is the text of `prompts/<name>.md` of the closest config root that has it, the installation's by default, and else of the plugin that brings it. Every prompt that is sent is read through it.
- Hold `locked()` from reading the latest `config.json`, `.env` or `trust.json` through replacing it. Writers share an exclusive `flock` on the instance home directory.
- `write(file, text)` replaces a whole file atomically using a unique temporary file beside it. It keeps existing permissions and creates new files private. Chat logs append except when replaced whole.

### Plugins (`plugins.py`)

- `found()` returns every `plugins/<author>/<repo>/` folder of the config roots as a `Plugin` (`name` as `author/repo`, `path`, `meta` from its `plugin.json`, empty without one), by name in alphabetical order. Of a plugin that several roots hold, the closest root's folder is the plugin.
- `enabled()` lists the plugins that are on: `plugins.<name>` of the merged config decides, and where it says nothing the plugin is on unless its `plugin.json` has `disabled`.
- `loaded` is the list of `enabled()` as `extensions.load()` found it, fixed until the process starts again. `folders(name)` lists the folders of that name the loaded plugins bring, such as `skills` and `prompts`. Whatever a plugin brings is read through `loaded` or `folders()`, so plugins are looked for once (Zen 6) and one that is off brings nothing; `found()` reads the disk and `enabled()` asks the config of this process, for `/plugins`. Neither is `@extensible`: they decide what loads before any extension exists, and one that changed them later would only make `/plugins` show what does not load.
- `extensions.load()` makes `extensions` one package over the `extensions/` folders of all roots, and each enabled plugin a package of its one folder (`package`), so a plugin is never mixed from several roots and one that is off cannot be imported. `package` also makes each package an attribute of its parent, so `import plugins.author.repo.module` works as a statement. It imports the extension files of the roots, then those of each enabled plugin. Root extensions register before plugin selection. `configure(argv)` consumes launch options and applies settings before `plugins.enabled()`. Only plugin imports can rely on the plugin namespace being populated.

### Dispatch

- `kernel.run(argv)` runs once per process: with arguments it runs them as one command and returns its exit code, 1 with the error written when the command raises; without, it is `kernel.session()`.
- `kernel.session()` calls `start()` and then hands every `ui.read()` to `attempt()`, a message by way of `answer()`, until `read()` returns `None`. A command that begins a session in a process that has none calls it, as `resume` does.
- `kernel.attempt(text)` is `handle(text)` with an exception written as an error, so the session continues.
- A command is handled before the next input is read. A message is handled by `kernel.answer(text)`, in the task `kernel.turn`, and `kernel.answered()` waits for it. `answer(text, strict=True)` runs literal message text and leaves exceptions on the task for callers that report their own errors. `answer` returns the task it started, even if a queued turn has since taken its place. There is one turn at a time: `answer` called while a message is being answered waits for that turn first, whoever calls it; one that wants the answer interrupted cancels `kernel.turn` before. A reader that can read during an answer skips `answered()` (a `@before` that sets the result); commands then run while the message is answered, and the reader holds the next message back until the answer is done. `kernel.busy()` says whether a message is being answered; cancelling `kernel.turn` interrupts it.
- `kernel.handle(text)`: text starting with `/` goes to `commands.run`, anything else to `kernel.message`, which is empty until an agent extension fills it.
- `ui.number(count)` shows nonnegative counts exactly through 999. Above that use K, M, B, T, Q in powers of 1000, then scientific notation. Round half up to one decimal below 10 and whole numbers above, promoting 999.5 to the next unit.
- `ui.read()` in core reads one stdin line. Wait for pipe input without blocking the event loop, even mid-line. Never buffer subsequent lines: a command can replace the process. `ui.write(text, error=False, end="\n", mark="")` writes to stdout or stderr, text and line end in one piece, and flushes; `end=""` continues the line, for text that arrives in pieces.
- Output is written as its source and laid out for the window by whoever takes it, again whenever the window changes width. `mark` names how a text is laid out, as `md` for markdown: the text goes out whole, in one write, with the mark ahead of it as `ESC _ name ESC \` (`ui.MARK`), an application command, which a terminal ignores. The unit is the write: a marked text starts on a new line (`ui.midline` says whether the output ends inside one) and nothing can come between its lines. `ui.CUT`, the mark without a name, stands inside a line: what is before it is cut to the window, what is behind it is kept. Marks are written only when `ui.marked` is set, by whoever lays output out; otherwise the text goes out as it is, without them, as for a program that reads it.
- `ui.terminal` is the real terminal. Write to it only what must not be recorded as scrollback: input boxes, status bars, control codes. Everything that scrolls goes through `ui.write`.
- `ui.clear()` clears the screen and its scrollback. Extensions that keep track of what is on screen extend it; nothing writes the clearing codes itself.
- `paths.COMMAND` is how a shell reaches this installation, found once at import by `launcher()`: `a0` or `a0lite` when that name on `PATH` leads here, as the launcher of `install.sh` or as the command pip wrote beside this Python, otherwise the full interpreter and entry point call. Every text that tells the user to run something uses it.

### Colors

- `ui.COLORS` maps a role to SGR codes: `primary` (default foreground) for main text, `highlight` (lavender `#b4befe`), `muted` (dim) for secondary text, `success` (the green of the palette below) and `error` (its red) for how something ended, `warning` (yellow) for what the user should look at while nothing has failed, `rule` (a gray of its own, not dimmed, since dimmed glyphs that touch show lighter spots where they meet) for lines, `userbg` (blue gray `#343946`) for the background of what the user types, `bar` (a gray background, since terminals do not dim a reversed cell) for a cell filled with a muted gray. Beside the roles it holds a palette of pastels, `red`, `orange`, `yellow`, `green`, `blue` and `purple` (Catppuccin Mocha, as the lavender is), for telling the parts of something apart, such as the words of a command; what a color means is said by a role, never by one of these. Extensions color text by role or from the palette, never with their own codes. The dict is the theme: whoever changes its values, any SGR codes, restyles everything painted from then on.
- `ui.paint(text, color, bold=False)` wraps text in a role's color, and returns it plain when stdout is not a terminal. `color` may be SGR codes in place of a name, for a shade computed from a color of `COLORS`, as a glow is.

### Commands

- `list_commands()` returns `{name: Command}` and is empty in core; the bundled `extensions/commands.py` puts the result in alphabetical order. Commands are added by extending it; `@command(name, description, *aliases, options=None)` does that for the decorated `fn(args: str)`.
- `Command.options` maps what the command's first argument may be to what that does, such as `{"off": "Take the trust back"}`; empty for a command without such words. It only tells: whoever lists commands offers the options, as the input box does behind the command and a space and `/help` does behind the description, and the command reads its arguments itself, as without them. A command names its fixed words there, not what is looked up when it runs, as a model id is, and not free text.
- A command registered later under the same name replaces the earlier one.
- `Command._extras` is free space for extensions and lives as long as the command, the whole process. Core never reads it.
- A command gets its arguments as one string: in a session what was typed behind the name, from a shell the words joined by single spaces (`kernel.run`). One that takes several words splits it itself; nothing hands a command a list.
- `commands.run(line)` accepts `name args`, `/name args` and `--name`. An unknown name raises. The command's return value is the process exit code in shell use: `None` or `0` for success.
- A command that cannot do what was asked raises with the message the user should read; it writes no error itself. Whoever ran it tells the user with `ui.fail(error)`, which writes `Error: <message>` to stderr, and gives exit code 1: `kernel.attempt` in a session, `kernel.run` in a shell. `session.py` answers a command sent to a session with the same text, which is for whoever sent it.

## Work Guidance

- Adding a feature here is the last resort. Add the smallest `@extensible` function that makes the feature possible and implement the feature in `extensions/`.
- A function that is a crossroad is `@extensible` (Zen 4). Not so where extensions cannot be loaded yet when it runs (`main`, `load`, `package`, `roots`, `projects`, `personal`, `paths.trust`, `launcher`, `plugins.found`, `plugins.enabled`), where it only registers (`before`, `after`, `wrap`, `command`), or for a helper of its module (`config.merge`, `config.closest`, `config.variable`, `config.locked`, `config.read`, `config.update`).
- Core imports the standard library and `core` only. No third-party imports, no imports from `extensions` or `plugins`, and no hook on a target outside `core`. The modules build on each other in this order: `extensions.py`, `paths.py`, `config.py`, `plugins.py`. Where one needs a later one, it imports it inside the function: `extensions.load` (`paths`, `plugins`), `paths.set_trust` (`config`), `config.prompt` (`plugins`).
- Each function has a one-line docstring that states its contract; it is the documentation extension authors read.
- Every dataclass has `_extras: dict[str, Any] = field(default_factory=dict)` as its last field (Zen 12). Core never reads or writes it; it belongs to extensions.

## Verification

- `uv run python -m unittest discover -t . tests`, from the repository
