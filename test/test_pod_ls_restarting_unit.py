"""``pod ls`` and a pod whose unit is in its ``Restart=on-failure`` backoff.

Between a crash and the restart systemd shows the unit ``activating (auto-restart)``:
it comes back by itself, so the text listing must not print its HOME as one "left by a
pod that went away" with a reclaim line. The ``--json`` documents are read by other
tools and stay as they are. ``systemctl --user`` is faked at ``rt.systemctl`` the way
systemd answers: ``list-units --state=active`` lists only the active units.
"""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path

import pytest
from pod_helpers import (  # noqa: F401 -- the autouse fixtures register by import
    _cp,
    _isolate_pod_host_state,
    _systemd_backend,
)

from kiro_crew import cli_parser_admin
from kiro_crew.pod import cli as pod_cli
from kiro_crew.pod import runtime as rt
from kiro_crew.pod.config import PodConfig

#: Pod name -> the unit's ActiveState; a name with no entry has no unit.
STATES = {"busy": "active", "crashy": "activating", "failed-once": "failed"}


def _ls(argv: list[str]) -> None:
    parser = argparse.ArgumentParser()
    cli_parser_admin.register_pod_parser(parser.add_subparsers(dest="command"))
    pod_cli.dispatch(parser.parse_args(["pod", "ls", *argv]))


@pytest.fixture
def calls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Homes for a running pod, a restarting pod and two that really went away."""
    monkeypatch.setenv("KIROCREW_POD_ROOT", str(tmp_path / "pods"))
    monkeypatch.setattr(rt, "IS_LINUX", True)
    cfg = PodConfig.load()
    for n in (*STATES, "gone"):
        (cfg.pod_root / n).mkdir(parents=True)
    calls: list[list[str]] = []

    def name_of(unit: str) -> str:
        return unit[len(cfg.unit_prefix) + 1 : -len(".service")]

    def fake_systemctl(*args: str, timeout: int = 15) -> subprocess.CompletedProcess:
        calls.append(list(args))
        if args[0] == "list-units":
            rows = [
                f"{cfg.unit_prefix}@{n}.service loaded {s} running Kiro Crew pod {n}\n"
                for n, s in sorted(STATES.items())
                if s == "active"
            ]
            return _cp(stdout="".join(rows))
        if args[0] == "show":
            state = STATES.get(name_of(args[1]), "inactive")
            return _cp(stdout=f"ActiveState={state}\nNRestarts=0\n")
        return _cp(stdout="")

    monkeypatch.setattr(rt, "systemctl", fake_systemctl)
    monkeypatch.setattr(rt, "health", lambda c, n, p, timeout=3: 200)
    return calls


def _reclaim_names(text: str) -> list[str]:
    return [ln.split()[0] for ln in text.splitlines() if "reclaim: kirocrew pod down" in ln]


def test_a_restarting_pod_is_not_offered_for_reclaim(
    calls: list[list[str]], capsys: pytest.CaptureFixture
) -> None:
    _ls([])
    out = capsys.readouterr().out
    assert _reclaim_names(out) == ["failed-once", "gone"], out
    assert "2 orphaned pod HOME(s)" in out
    assert (
        "1 pod HOME(s) whose unit systemd still holds, so not orphaned "
        "(`activating`: starting, or restarting after a crash):"
    ) in out
    assert any(
        ln.split() == ["crashy", "activating", "logs:", "kirocrew", "pod", "logs", "crashy"]
        for ln in out.splitlines()
    ), out


def test_an_unanswered_unit_query_keeps_the_home_listed(
    calls: list[list[str]], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    def unanswered(c: PodConfig, n: str) -> tuple[str, int]:
        raise rt.PodError("`systemctl --user show` did not answer within 15s")

    monkeypatch.setattr(rt, "unit_state", unanswered)
    _ls([])
    assert _reclaim_names(capsys.readouterr().out) == ["crashy", "failed-once", "gone"]


def test_an_unknown_unit_state_keeps_the_home_listed(
    calls: list[list[str]], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    """``show`` printed no ActiveState line: no proof of a restart, so no HOME is held."""
    monkeypatch.setattr(rt, "unit_state", lambda c, n: ("unknown", 0))
    _ls([])
    assert _reclaim_names(capsys.readouterr().out) == ["crashy", "failed-once", "gone"]


@pytest.mark.parametrize("argv", [["--json"], ["--json", "--orphans"]])
def test_the_json_documents_are_unchanged_and_ask_no_unit_state(
    argv: list[str], calls: list[list[str]], capsys: pytest.CaptureFixture
) -> None:
    _ls(argv)
    doc = json.loads(capsys.readouterr().out)
    pods = doc["pods"] if isinstance(doc, dict) else doc
    assert [row["name"] for row in pods] == ["busy"]
    if isinstance(doc, dict):
        assert [(o["name"], o["unused"]) for o in doc["orphans"]] == [
            ("crashy", True),
            ("failed-once", True),
            ("gone", True),
        ]
    assert not [c for c in calls if c[0] == "show"]
