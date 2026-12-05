import argparse
from pathlib import Path
from unittest.mock import Mock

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
