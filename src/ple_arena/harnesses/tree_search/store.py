from __future__ import annotations

import re
import shlex

from ple_arena.interface import Bridge, ExecResult

_BRANCH = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")


class GitStore:
    kind = "git"

    def __init__(self, bridge: Bridge) -> None:
        self._bridge = bridge

    async def start(self) -> bool:
        init = await self._bridge.exec("git init -b draft")
        if init.exit_code != 0:
            fallback = await self._bridge.exec("git init")
            if fallback.exit_code != 0 or not await self._repo_is_workdir():
                return False
            named = await self._bridge.exec("git checkout -b draft")
            if named.exit_code != 0:
                return False
        if not await self._repo_is_workdir():
            return False
        commands = (
            "git config --local user.email tree-search@ple-arena.local",
            "git config --local user.name tree_search",
            "git config --local commit.gpgsign false",
        )
        for command in commands:
            if (await self._bridge.exec(command)).exit_code != 0:
                return False
        return True

    async def save(self, branch: str) -> None:
        quoted = shlex.quote(_branch_name(branch))
        await _ok(self._bridge, f"git checkout -B {quoted}", f"checkout {branch} failed")
        await _ok(self._bridge, "git add -A", "git add failed")
        await _ok(self._bridge, f"git commit -m {quoted} --allow-empty", f"commit {branch} failed")

    async def checkout(self, branch: str) -> None:
        quoted = shlex.quote(_branch_name(branch))
        await _ok(self._bridge, f"git checkout {quoted}", f"checkout {branch} failed")

    async def prune(self, branch: str) -> None:
        quoted = shlex.quote(_branch_name(branch))
        await _ok(self._bridge, f"git branch -D {quoted}", f"prune {branch} failed")

    async def _repo_is_workdir(self) -> bool:
        result = await self._bridge.exec("pwd && git rev-parse --show-toplevel")
        if result.exit_code != 0:
            return False
        lines = [line.strip() for line in result.output.splitlines() if line.strip()]
        return len(lines) >= 2 and lines[0] == lines[-1]


class SnapshotStore:
    kind = "directory snapshots"

    def __init__(self, bridge: Bridge, deliverables: tuple[str, ...], workdir: str) -> None:
        self._bridge = bridge
        self._deliverables = deliverables
        self._workdir = workdir

    async def save(self, branch: str) -> None:
        _branch_name(branch)
        for relative in self._deliverables:
            data = await self._bridge.read_file(_in_workdir(self._workdir, relative))
            if data is None:
                msg = f"missing {relative} while saving {branch}"
                raise OSError(msg)
            target = _in_workdir(self._workdir, f".tree_search/snapshots/{branch}/{relative}")
            if not await self._bridge.write_file(target, data):
                msg = f"snapshot write failed for {relative}"
                raise OSError(msg)

    async def checkout(self, branch: str) -> None:
        _branch_name(branch)
        for relative in self._deliverables:
            source = _in_workdir(self._workdir, f".tree_search/snapshots/{branch}/{relative}")
            data = await self._bridge.read_file(source)
            if data is None:
                msg = f"missing snapshot {branch}/{relative}"
                raise OSError(msg)
            if not await self._bridge.write_file(_in_workdir(self._workdir, relative), data):
                msg = f"checkout write failed for {relative}"
                raise OSError(msg)

    async def prune(self, branch: str) -> None:
        relative = f".tree_search/snapshots/{_branch_name(branch)}"
        await _ok(self._bridge, f"rm -rf -- {shlex.quote(relative)}", f"prune {branch} failed")


Store = GitStore | SnapshotStore


async def open_store(bridge: Bridge, workdir: str, deliverables: tuple[str, ...]) -> Store:
    version = await bridge.exec("git --version")
    if version.exit_code != 0 or version.timed_out:
        return SnapshotStore(bridge, deliverables, workdir)
    git = GitStore(bridge)
    if await git.start():
        return git
    return SnapshotStore(bridge, deliverables, workdir)


def _branch_name(branch: str) -> str:
    if _BRANCH.fullmatch(branch) is None:
        msg = f"bad branch name: {branch}"
        raise ValueError(msg)
    return branch


def _in_workdir(workdir: str, relative: str) -> str:
    return f"{workdir.rstrip('/')}/{relative}"


async def _ok(bridge: Bridge, command: str, message: str) -> ExecResult:
    result = await bridge.exec(command)
    if result.exit_code != 0 or result.timed_out:
        detail = result.output.strip() or message
        raise OSError(detail)
    return result
