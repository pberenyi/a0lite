# Plugins DOX

## Purpose

The contract every plugin follows, and the plugins bundled with A0 Lite. A plugin is a set of extensions, skills and prompts that is installed, updated and turned on and off as one.

## Local Contracts

### Layout

- A plugin lives in `plugins/<author>/<repo>/` of any config root. Both names are lowercase Python names (letters, digits, `_`), because the plugin is imported as `plugins.<author>.<repo>`, and together, as `author/repo`, they are the plugin's name everywhere: in `/plugins`, in the config, in dependencies that are installed.
- `plugin.json` in that folder describes it. Every key is optional:

| Key | Meaning |
| --- | --- |
| `name` | `author/repo`, the folder it is installed to. Without it the name comes from the source: lowercase, `_` for every other character, so `Jack/My-Lib` is `jack/my_lib` |
| `title`, `description` | What `/plugins` shows |
| `version` | Numbers separated by dots, such as `1.2.0` |
| `a0lite` | The A0 Lite versions it works with, as a requirement such as `>=0.3,<1` |
| `dependencies` | Plugins it needs: `{"jack/library": ">=1.2,<2"}`, source to requirement. A source is `author/repo` on GitHub, or `kind:author/repo` |
| `disabled` | `true`: the plugin is off until it is turned on |

- A requirement is comparisons joined by commas (`>=`, `<=`, `==`, `!=`, `>`, `<`); a bare version means `>=`, an empty one or `*` anything. A requirement that is not met is a warning to the user and never stops an install or a start.
- `extensions/*.py` is loaded at boot under the rules in [../extensions/AGENTS.md](../extensions/AGENTS.md), after the `extensions/` folders of the config roots, the plugins in alphabetical order. `skills/<name>/SKILL.md` is a skill and `prompts/<name>.md` a prompt the plugin brings; a config root's skill or prompt of the same name replaces it. Any other folder is the plugin's own code, imported absolutely (`import plugins.author.repo.helpers.crypto`) or relatively (`from ..helpers import crypto`). An `__init__.py` in the plugin's folder is not run.
- `install.py`, when the plugin has one, is run once after it is installed or updated: with A0 Lite's Python, in the plugin's folder, without a terminal. On an update it runs only once the user agrees to it, where one can be asked. That is where a plugin installs what it needs; nothing of it enters this repository's `pyproject.toml`. The environment A0 Lite runs in is made by uv and has no pip, and the uv of the installer is on `PATH` for the script:

```python
import subprocess, sys

subprocess.run(["uv", "pip", "install", "--python", sys.executable, "requests"], check=True)
```

- An extension can also install what it misses when its import fails, the same way. The environment is made anew when A0 Lite is installed again, and that fallback brings the packages back.

### On and off

- A plugin is on unless its `plugin.json` says `disabled`, and `plugins` in `config.json` overrides that by name: `{"plugins": {"jack/library": false}}`. The config roots merge as always, the closest winning, so a project can turn off what the user has on. `/plugins` saves a toggle only where it differs from what the further roots say.
- A plugin that is off is not there: none of its extensions is imported, its skills and prompts are not read, and `import plugins.<author>.<repo>` fails. Which plugins are on is found once at boot, so a change takes effect at the next start or `/reload`.
- When several config roots hold the same plugin, the closest root's folder is the whole plugin; files of the others are never used. A closer copy is how a bundled plugin is replaced or updated.

### Installing

- `a0lite plugins install <source>` puts a plugin and what it depends on into `plugins/` of the global config root, `~/.a0lite/config/.a0lite/plugins`, the only place plugins are installed to. A `plugins/` folder in a project's `.a0lite` is loaded too, for a plugin that is developed or kept with the project on purpose. See [../extensions/AGENTS.md](../extensions/AGENTS.md), Plugins and GitHub, for the commands.
- A plugin is third-party code that runs with the user's permissions. Installing says so and asks, unless `-y` is given.
- GitHub is the only kind of source. Another kind is an extension of `extensions.plugins.manifest` and `extensions.plugins.download` that handles its own `kind:` prefix.

## Child DOX Index

| Child | Scope |
| --- | --- |
| [a0lite/AGENTS.md](a0lite/AGENTS.md) | The bundled plugins: `acp`, `pipe`, `anthropic`, `codex`, `gemini`, `goal`, `transcript`, `image`, `heal`, `update`, `tips` |
