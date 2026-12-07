import argparse
from pathlib import Path
from unittest.mock import Mock

import pytest

from agent import cli


def test_supervisor_gives_children_exclusive_rotating_logs(monkeypatch, tmp_path):
    supervisor_log = tmp_path / "agent.log"
    children = [Mock(pid=i, **{"poll.return_value": 1}) for i in (1, 2, 3)]
    spawn = Mock(side_effect=children)
    monkeypatch.setattr(cli.subprocess, "Popen", spawn)
    monkeypatch.setattr(cli.signal, "signal", Mock())

    args = argparse.Namespace(sandbox="docker", lease=600, max_steps=20, hibernate="stop",
                              no_approval=False, log_file=supervisor_log, concurrency=3)
    assert cli._supervise_workers(args) == 1
    paths = [Path(call.args[0][-1]) for call in spawn.call_args_list]
    assert paths == [tmp_path / f"agent.worker-{i}.log" for i in (1, 2, 3)]
    assert all(call.args[0][-2] == "--log-file" for call in spawn.call_args_list)
    assert supervisor_log not in paths


@pytest.mark.parametrize("argv", [["worker", "--once"], ["worker", "--loop"], ["run", "--sandbox", "docker", "hi"]])
def test_docker_commands_refuse_an_unsafe_sandbox_network(monkeypatch, capsys, argv):
    monkeypatch.setattr(cli.config, "SANDBOX_NETWORK", "bridge")
    monkeypatch.setattr(cli.config, "ANTHROPIC_API_KEY", "test-key")
    for name in ("DockerSandbox", "AnthropicLLM"):
        monkeypatch.setattr(cli, name, Mock(side_effect=AssertionError(f"must refuse before creating {name}")))
    monkeypatch.setattr(cli.db, "connect", Mock(side_effect=AssertionError("must refuse before connecting")))
    assert cli.main(argv) == 2
    assert "SANDBOX_NETWORK" in capsys.readouterr().err
