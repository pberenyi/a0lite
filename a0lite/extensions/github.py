"""Plugins from GitHub, the source `github:author/repo[@ref]`: their plugin.json and their files, private ones by token."""

import asyncio
import io
import json
import os
import re
import shutil
import tarfile
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

from core.extensions import Call, after, before

from . import input as box

RAW = "https://raw.githubusercontent.com"  # files of a repository
API = "https://api.github.com"
token = ""  # one the user was asked for, while the command runs that needed it; never saved


def repository(src: str) -> tuple[str, str] | None:
    """`author/repo` and the ref of a GitHub source, None for a source of another kind."""
    kind, _, rest = src.partition(":")
    repo, _, ref = rest.partition("@")
    if kind != "github":
        return None
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
        raise ValueError(f"Not a plugin: {rest}. It is named author/repo")
    return repo, ref


def get(url: str) -> bytes:
    key = token or os.environ.get("GITHUB_TOKEN", "")
    headers = {"User-Agent": "a0lite", **({"Authorization": f"token {key}"} if key else {})}
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60) as reply:
        return reply.read()


async def fetch(url: str, repo: str, ask: bool = True) -> bytes:
    """What GitHub has at a URL. Where it finds nothing and no token is set, the user is asked for one: it may be private."""
    global token
    try:
        return await asyncio.to_thread(get, url)
    except urllib.error.HTTPError as e:
        e.close()
        if ask and e.code in (401, 404) and not token and not os.environ.get("GITHUB_TOKEN") and box.asking():
            label = f"GitHub answered {e.code} for {repo}. A token that can read it, used now and not kept"
            if token := (await box.run(box.Box(label=label, secret=True)) or "").strip():
                return await fetch(url, repo)
        hint = "no such repository or plugin.json, or it needs a token: GITHUB_TOKEN" if e.code in (401, 404) else e.reason
        raise LookupError(f"GitHub answered {e.code} for {repo}: {hint}") from None


@before("extensions.plugins.manifest")
async def manifest(call: Call) -> None:
    if found := repository(call.args[0]):
        repo, ref = found
        call.result = json.loads(await fetch(f"{RAW}/{repo}/{ref or 'HEAD'}/plugin.json", repo, call.kwargs.get("ask", True)))


@before("extensions.plugins.download")
async def download(call: Call) -> None:
    """The repository as GitHub packs it: one folder named after repository and commit, which becomes the plugin's."""
    if found := repository(call.args[0]):
        repo, ref = found
        packed = await fetch(f"{API}/repos/{repo}/tarball/{ref}", repo)
        with tarfile.open(fileobj=io.BytesIO(packed)) as archive, tempfile.TemporaryDirectory() as folder:
            archive.extractall(folder, filter="data")
            (top,) = Path(folder).iterdir()
            shutil.move(top, call.args[1])
        call.result = top.name.rpartition("-")[2]


@after("extensions.plugins.manage")
def forget(call: Call) -> None:
    global token
    token = ""
