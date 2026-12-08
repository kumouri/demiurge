"""The claude-cli adapter (ADR 0006): scaffold layout, CLI wiring, billing scrub."""

import ast
import asyncio
import importlib.util
import json
import os
import tomllib
from pathlib import Path

import pytest
import yaml

from demiurge.adapters import get_adapter
from demiurge.adapters.claude_cli import scrubbed_env
from demiurge.mint import NeedStatement, mint


def _load_generated_server(scaffold_dir: Path):
    spec_module = importlib.util.spec_from_file_location(
        "generated_cli_server", scaffold_dir / "server.py"
    )
    server = importlib.util.module_from_spec(spec_module)
    spec_module.loader.exec_module(server)
    return server


def _minted_archon(tmp_path, **overrides):
    fields = {
        "id": "cli-target",
        "title": "CLI Target",
        "task": "Exercise the claude-cli adapter.",
        "why_persistent": "Recurring test fixture for CLI adapter scaffolding.",
        "capabilities": ["Respond to queries"],
    }
    fields.update(overrides)
    return mint(NeedStatement.model_validate(fields), tmp_path / "stable")


def test_scaffold_generates_a_runnable_project_layout(tmp_path):
    minted = _minted_archon(tmp_path)
    adapter = get_adapter("claude-cli")
    result = adapter.scaffold(minted.archon_dir, tmp_path / "scaffolds")

    assert result.scaffold_dir == tmp_path / "scaffolds" / "cli-target"
    server_source = (result.scaffold_dir / "server.py").read_text(encoding="utf-8")
    ast.parse(server_source)  # generated server must be syntactically valid Python

    project = tomllib.loads((result.scaffold_dir / "pyproject.toml").read_text(encoding="utf-8"))
    assert project["project"]["name"] == "cli-target-archon"
    assert any(dep.startswith("a2a-sdk") for dep in project["project"]["dependencies"])
    # the CLI is a subprocess, not an import — the SDK dependency must be gone
    assert not any(dep.startswith("claude-agent-sdk") for dep in project["project"]["dependencies"])

    spec = yaml.safe_load((result.scaffold_dir / "archon.agf.yaml").read_text(encoding="utf-8"))
    assert spec["metadata"]["id"] == "cli-target"
    readme = (result.scaffold_dir / "README.md").read_text(encoding="utf-8")
    assert "CLI Target" in readme
    assert "subscription" in readme  # the billing model is the point — document it


def test_local_tools_flow_from_need_to_cli_allowed_tools(tmp_path):
    minted = _minted_archon(
        tmp_path,
        id="tooled-target",
        title="Tooled Target",
        local_tools=[
            {"alias": "shell", "name": "Bash(python *)"},
            {"alias": "WebSearch"},  # name defaults to the alias
        ],
        tool_grants=[
            {"alias": "notion", "server_ref": "notion-mcp", "allowed_tools": ["notion_search"]},
        ],
    )
    spec_doc = yaml.safe_load(minted.spec_path.read_text(encoding="utf-8"))
    local = spec_doc["action_space"]["local_tools"]
    assert [grant["alias"] for grant in local] == ["shell", "WebSearch"]

    adapter = get_adapter("claude-cli")
    result = adapter.scaffold(minted.archon_dir, tmp_path / "scaffolds")
    server = _load_generated_server(result.scaffold_dir)
    assert server.builtin_tools(spec_doc) == ["Bash(python *)", "WebSearch"]

    # MCP grants keep the claude-sdk operator contract, translated to CLI shape
    mapping_path = result.scaffold_dir / "mcp-servers.json"
    mapping_path.write_text(
        json.dumps({"notion": {"command": "npx", "args": ["-y", "notion-mcp"]}}),
        encoding="utf-8",
    )
    servers, allowed = server.mcp_options(spec_doc, config_path=mapping_path)
    assert servers == {"notion": {"command": "npx", "args": ["-y", "notion-mcp"]}}
    assert allowed == ["mcp__notion__notion_search"]

    cli_config = server.write_cli_mcp_config(servers, path=result.scaffold_dir / "cli.json")
    assert json.loads(cli_config.read_text(encoding="utf-8")) == {"mcpServers": servers}


def test_build_cli_command_composes_the_one_shot_invocation(tmp_path):
    minted = _minted_archon(tmp_path)
    adapter = get_adapter("claude-cli")
    result = adapter.scaffold(minted.archon_dir, tmp_path / "scaffolds")
    server = _load_generated_server(result.scaffold_dir)

    command = server.build_cli_command(
        cli_bin="claude",
        user_request="do the thing",
        instructions="You are a test Archon.",
        model="claude-sonnet-5",
        allowed_tools=["Bash", "mcp__notion__notion_search"],
        mcp_config_file=tmp_path / "cli.json",
        permission_mode=None,
    )
    assert command[:3] == ["claude", "-p", "do the thing"]
    assert command[command.index("--model") + 1] == "claude-sonnet-5"
    assert command[command.index("--allowedTools") + 1] == "Bash,mcp__notion__notion_search"
    assert "--strict-mcp-config" in command
    assert command[command.index("--append-system-prompt") + 1] == "You are a test Archon."

    bare = server.build_cli_command(
        cli_bin="claude",
        user_request="hi",
        instructions="x",
        model=None,
        allowed_tools=[],
        mcp_config_file=None,
        permission_mode=None,
    )
    for flag in ("--model", "--allowedTools", "--mcp-config", "--permission-mode", "--add-dir"):
        assert flag not in bare


def test_build_cli_command_add_dir_widens_the_scaffold_cwd_confinement(tmp_path):
    # The delegated subprocess's cwd is always pinned to the scaffold dir (see _invoke), so by
    # default a spec's Read/Grep/Glob grant can't reach anything else on disk regardless of what
    # the grant text promises. --add-dir is the operator's per-deploy opt-in to wider real access.
    minted = _minted_archon(tmp_path)
    adapter = get_adapter("claude-cli")
    result = adapter.scaffold(minted.archon_dir, tmp_path / "scaffolds")
    server = _load_generated_server(result.scaffold_dir)

    command = server.build_cli_command(
        cli_bin="claude",
        user_request="do the thing",
        instructions="You are a test Archon.",
        model=None,
        allowed_tools=[],
        mcp_config_file=None,
        permission_mode=None,
        add_dirs=["/repo/root", "/other/dir"],
    )
    add_dir_index = command.index("--add-dir")
    assert command[add_dir_index + 1 : add_dir_index + 3] == ["/repo/root", "/other/dir"]


def test_invoke_reads_add_dirs_from_the_env_var(tmp_path, monkeypatch):
    minted = _minted_archon(tmp_path)
    adapter = get_adapter("claude-cli")
    result = adapter.scaffold(minted.archon_dir, tmp_path / "scaffolds")
    server = _load_generated_server(result.scaffold_dir)
    spec = yaml.safe_load(server.SPEC_PATH.read_text(encoding="utf-8"))
    executor = server.ArchonExecutor(spec)

    seen: dict = {}

    async def fake_exec(*command, **kwargs):
        seen["command"] = command

        class _Proc:
            returncode = 0

            async def communicate(self):
                return b"ok", b""

        return _Proc()

    monkeypatch.setenv(server.ADD_DIR_ENV, os.pathsep.join(["/repo/root", "/scratch"]))
    monkeypatch.setattr("asyncio.create_subprocess_exec", fake_exec)
    result_text = asyncio.run(executor._invoke("do the thing"))

    assert result_text == "ok"
    command = list(seen["command"])
    add_dir_index = command.index("--add-dir")
    assert command[add_dir_index + 1 : add_dir_index + 3] == ["/repo/root", "/scratch"]


def test_deploy_time_model_override_beats_the_spec(tmp_path):
    # The deploy-time knob (any archon on any model; parallel instances on different models): a
    # --model passed at deploy overrides whatever the spec declared. Without it, the spec's model
    # still wins — so existing deployments are unchanged.
    minted = _minted_archon(tmp_path)
    adapter = get_adapter("claude-cli")
    result = adapter.scaffold(minted.archon_dir, tmp_path / "scaffolds")
    server = _load_generated_server(result.scaffold_dir)
    spec = yaml.safe_load((result.scaffold_dir / "archon.agf.yaml").read_text(encoding="utf-8"))
    spec["execution_policy"]["config"]["model"] = "claude-opus-4-8"

    assert server.ArchonExecutor(spec, "claude-fable-5")._model == "claude-fable-5"  # override wins
    assert server.ArchonExecutor(spec)._model == "claude-opus-4-8"  # else the spec's model


def test_env_scrub_drops_the_api_key(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-should-never-leak")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "subscription-token")
    env = scrubbed_env()
    assert "ANTHROPIC_API_KEY" not in env
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "subscription-token"


def test_scaffold_requires_a_minted_spec(tmp_path):
    adapter = get_adapter("claude-cli")
    with pytest.raises(FileNotFoundError, match="mint the Archon first"):
        adapter.scaffold(tmp_path / "missing-archon", tmp_path / "scaffolds")


# --- An Archon runs on its spec, never on the operator's context (ADR 0007) -------------------


def _scaffolded_server(tmp_path):
    minted = _minted_archon(tmp_path)
    result = get_adapter("claude-cli").scaffold(minted.archon_dir, tmp_path / "scaffolds")
    return _load_generated_server(result.scaffold_dir)


def test_build_cli_command_isolates_the_archon_from_operator_context(tmp_path):
    # Measured on claude 2.1.335: without these, every delegation loaded the operator's user
    # CLAUDE.md, each CLAUDE.md above the scaffold, the operator's auto-memory, user hooks and
    # plugins, every skill on the machine, and the operator's account MCP connectors.
    server = _scaffolded_server(tmp_path)
    command = server.build_cli_command(
        cli_bin="claude",
        user_request="hi",
        instructions="x",
        model=None,
        allowed_tools=[],
        mcp_config_file=None,
        permission_mode=None,
    )
    sources = command[command.index("--setting-sources") + 1]
    assert sources == "project,local"  # the scaffold's own .claude/settings.json still applies
    assert "--disable-slash-commands" in command
    assert "--strict-mcp-config" in command  # no granted servers means no servers at all

    legacy = server.build_cli_command(
        cli_bin="claude",
        user_request="hi",
        instructions="x",
        model=None,
        allowed_tools=[],
        mcp_config_file=None,
        permission_mode=None,
        isolated=False,
    )
    for flag in ("--setting-sources", "--disable-slash-commands", "--strict-mcp-config"):
        assert flag not in legacy


def test_archon_env_switches_off_operator_instructions(tmp_path, monkeypatch):
    server = _scaffolded_server(tmp_path)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-should-never-leak")
    monkeypatch.delenv(server.OPERATOR_CONTEXT_ENV, raising=False)
    env = server.archon_env()
    assert "ANTHROPIC_API_KEY" not in env
    for name in server.ISOLATION_ENV:
        assert env[name] == "1", name
    assert set(server.ISOLATION_ENV) >= {
        "CLAUDE_CODE_DISABLE_CLAUDE_MDS",
        "CLAUDE_CODE_DISABLE_AUTO_MEMORY",
        "CLAUDE_CODE_DISABLE_GIT_INSTRUCTIONS",
    }

    monkeypatch.setenv(server.OPERATOR_CONTEXT_ENV, "1")  # the documented opt-out
    opted_out = server.archon_env()
    assert "ANTHROPIC_API_KEY" not in opted_out  # billing scrub is never optional
    for name in server.ISOLATION_ENV:
        assert name not in opted_out or opted_out[name] == os.environ.get(name)


def test_invoke_runs_isolated_by_default(tmp_path, monkeypatch):
    server = _scaffolded_server(tmp_path)
    spec = yaml.safe_load(server.SPEC_PATH.read_text(encoding="utf-8"))
    executor = server.ArchonExecutor(spec)
    seen: dict = {}

    async def fake_exec(*command, **kwargs):
        seen["command"], seen["env"] = list(command), kwargs["env"]

        class _Proc:
            returncode = 0

            async def communicate(self):
                return b"ok", b""

        return _Proc()

    monkeypatch.delenv(server.OPERATOR_CONTEXT_ENV, raising=False)
    monkeypatch.setattr("asyncio.create_subprocess_exec", fake_exec)
    asyncio.run(executor._invoke("do the thing"))
    assert "--setting-sources" in seen["command"]
    assert seen["env"]["CLAUDE_CODE_DISABLE_CLAUDE_MDS"] == "1"

    monkeypatch.setenv(server.OPERATOR_CONTEXT_ENV, "1")
    asyncio.run(executor._invoke("do the thing"))
    assert "--setting-sources" not in seen["command"]


# --- A granted tool works by its full path as well as its short name --------------------------


def _tool_grant_spec(rule):
    return {"action_space": {"local_tools": [{"alias": "shoot", "name": rule}, {"alias": "Read"}]}}


def test_bash_grant_by_relative_path_also_grants_its_full_paths_posix(tmp_path):
    server = _scaffolded_server(tmp_path)
    real = tmp_path / "real-archon"
    (real / "tools").mkdir(parents=True)
    (real / "tools" / "shoot.py").write_text("print('x')\n", encoding="utf-8")
    cwd = tmp_path / "scaffold"
    (cwd / "archons").mkdir(parents=True)
    try:
        (cwd / "archons" / "x").symlink_to(real, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable on this host")

    rules = server.builtin_tools(
        _tool_grant_spec("Bash(python archons/x/tools/shoot.py *)"), cwd=cwd, windows=False
    )
    via_cwd = (cwd / "archons/x/tools/shoot.py").as_posix()
    resolved = (real / "tools" / "shoot.py").resolve().as_posix()
    assert rules[0] == "Bash(python archons/x/tools/shoot.py *)"  # the spec's own rule first
    for form in (via_cwd, resolved):
        assert f"Bash(python {form} *)" in rules
        assert f'Bash(python "{form}" *)' in rules
    assert 'Bash(python "archons/x/tools/shoot.py" *)' in rules
    assert rules[-1] == "Read"
    assert len(rules) == len(set(rules))


def test_bash_grant_full_path_twins_on_windows_spell_every_separator(tmp_path):
    server = _scaffolded_server(tmp_path)
    cwd = tmp_path / "scaffold"
    (cwd / "archons" / "x" / "tools").mkdir(parents=True)
    (cwd / "archons" / "x" / "tools" / "shoot.py").write_text("", encoding="utf-8")
    rules = server.builtin_tools(
        _tool_grant_spec("Bash(python archons/x/tools/shoot.py *)"), cwd=cwd, windows=True
    )
    assert 'Bash(python "archons\\x\\tools\\shoot.py" *)' in rules
    absolute = (cwd / "archons/x/tools/shoot.py").resolve().as_posix()
    assert f"Bash(python {absolute} *)" in rules
    backslashed = absolute.replace("/", "\\")
    assert f'Bash(python "{backslashed}" *)' in rules
    if absolute[1:3] == ":/":  # a drive path also gets its Git Bash spelling
        msys = "/" + absolute[0].lower() + absolute[2:]
        assert f"Bash(python {msys} *)" in rules


def test_grants_without_a_relative_file_path_pass_through_unchanged(tmp_path):
    server = _scaffolded_server(tmp_path)
    for rule in ("Bash(python *)", "Bash(python archons/missing.py *)", "Bash", "WebSearch"):
        rules = server.builtin_tools(_tool_grant_spec(rule), cwd=tmp_path, windows=True)
        assert rules == [rule, "Read"], rule
    # no cwd given: the spec's grants exactly as written (the pre-existing contract)
    spec = _tool_grant_spec("Bash(python archons/x/tools/shoot.py *)")
    assert server.builtin_tools(spec) == ["Bash(python archons/x/tools/shoot.py *)", "Read"]
