# This source file is part of the Heartwood open-source project
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
# SPDX-License-Identifier: MIT

from __future__ import annotations

import argparse
import importlib.util
import io
import json
import subprocess
import tarfile
from pathlib import Path
from types import ModuleType

import pytest

_WAIT_FOR_GATEWAY = [
    "kubectl",
    "--context",
    "kind-test",
    "wait",
    "--namespace",
    "heartwood-sessions",
    "--for=condition=Ready",
    "--timeout=300s",
    "pod/hw-gw-test",
]


_SCHEDULING_EVENTS = [
    "kubectl", "--context", "kind-test", "get", "events", "--namespace", "test-session",
    "--request-timeout=5s", "--field-selector=reason=FailedScheduling", "--output=json",
]  # fmt: skip


_KIND_VERSION = '{"serverVersion": {"gitVersion": "v1.33.1"}}'


def _arguments(output: Path, **changes: object) -> argparse.Namespace:
    """The arguments of a run on the kind cluster ``test``."""
    fields = {
        "context": "kind-test",
        "output": output,
        "runtime_manifests": None,
        "attended": False,
    }
    return argparse.Namespace(**{**fields, **changes})


@pytest.fixture
def qualifier(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    script = Path(__file__).resolve().parents[1] / "qualify-kubernetes-worker.py"
    monkeypatch.syspath_prepend(str(script.parent))
    spec = importlib.util.spec_from_file_location(script.stem, script)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "_native", lambda: None)
    return module


@pytest.fixture
def calico(qualifier: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    """Let the cluster of a run show Calico as its network plugin."""
    monkeypatch.setattr(qualifier, "_network_plugin", lambda _cluster: "calico-node:1")


@pytest.mark.parametrize(
    ("launch_error", "cleanup_error", "reported_error"),
    [
        pytest.param(RuntimeError, None, RuntimeError, id="lost-launch-response"),
        pytest.param(RuntimeError, ValueError, RuntimeError, id="cleanup-failure"),
        pytest.param(KeyboardInterrupt, None, KeyboardInterrupt, id="interrupted-launch"),
        pytest.param(RuntimeError, KeyboardInterrupt, RuntimeError, id="interrupted-cleanup"),
        pytest.param(RuntimeError, SystemExit, RuntimeError, id="exited-cleanup"),
    ],
)
@pytest.mark.usefixtures("calico")
def test_failed_launch_still_deletes_the_session(
    qualifier: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    launch_error: type[BaseException],
    cleanup_error: type[BaseException] | None,
    reported_error: type[BaseException],
) -> None:
    (tmp_path / "images.json").write_text('{"image_references": {"controller": "test-image"}}')
    events: list[str] = []

    def output(arguments: list[str], **_options: object) -> str:
        if arguments[3:] == ["version", "--output=json"]:
            return _KIND_VERSION
        if arguments[0] == "kubectl":
            assert "--for=delete" not in arguments
            if "--wait=false" in arguments:
                events.append("remove launcher")
            if "clusterrole/hw-qualification-fixture" in arguments:
                events.append("remove cluster fixture")
        return "{}"

    def launch(_cluster: object, kind: str) -> None:
        events.append(kind)
        if kind == "session.launch":
            raise launch_error("synthetic launch failure")
        if cleanup_error is not None:
            raise cleanup_error("synthetic cleanup failure")

    monkeypatch.setattr(qualifier, "_output", output)
    monkeypatch.setattr(qualifier, "_launch", launch)
    with pytest.raises(reported_error, match="synthetic launch failure"):
        qualifier.run(_arguments(tmp_path))

    assert events == [
        "session.launch",
        "session.delete",
        "remove launcher",
        "remove cluster fixture",
    ]


@pytest.mark.parametrize("cases_failed", [False, True], ids=["passed-cases", "failed-cases"])
@pytest.mark.usefixtures("calico")
def test_interrupted_cleanup_propagates_after_running_cases(
    qualifier: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cases_failed: bool,
) -> None:
    (tmp_path / "images.json").write_text('{"image_references": {"controller": "test-image"}}')
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w"):
        pass

    events: list[str] = []

    def launch(_cluster: object, kind: str) -> dict[str, str]:
        events.append(kind)
        if kind == "session.delete":
            raise KeyboardInterrupt("synthetic cleanup interruption")
        assert kind == "session.launch"
        return {"namespace": "test-session", "gateway_service_account": "hw-gw-test"}

    def output(arguments: list[str], **options: object) -> str:
        if arguments[3:] == ["version", "--output=json"]:
            return _KIND_VERSION
        if arguments == _WAIT_FOR_GATEWAY:
            events.append("gateway ready")
        if arguments == _SCHEDULING_EVENTS:
            assert options["timeout"] == 10
            events.append("capture scheduling")
            return '{"items":[]}'
        return "{}"

    def run(command: list[str], **_options: object) -> subprocess.CompletedProcess[bytes]:
        returncode = int(cases_failed and "pytest" in command)
        return subprocess.CompletedProcess(command, returncode, stdout=archive.getvalue())

    monkeypatch.setattr(qualifier, "_output", output)
    monkeypatch.setattr(qualifier, "_launch", launch)
    monkeypatch.setattr(
        qualifier, "_fixture_objects", lambda *_args: events.append("create fixture")
    )
    monkeypatch.setattr(qualifier, "_cluster_record", lambda *_args: {})
    monkeypatch.setattr(qualifier.subprocess, "run", run)
    with pytest.raises(KeyboardInterrupt, match="synthetic cleanup interruption"):
        qualifier.run(_arguments(tmp_path))
    assert events == [
        "session.launch",
        "gateway ready",
        "create fixture",
        *(["capture scheduling"] if cases_failed else []),
        "session.delete",
    ]


@pytest.mark.parametrize(
    "diagnostic_error",
    [
        pytest.param(None, id="events-captured"),
        pytest.param(
            subprocess.TimeoutExpired(_SCHEDULING_EVENTS, 10, stderr="private diagnostic text"),
            id="events-timed-out",
        ),
        pytest.param(KeyboardInterrupt(), id="events-interrupted"),
        pytest.param(SystemExit(2), id="events-exited"),
    ],
)
@pytest.mark.usefixtures("calico")
def test_failed_gateway_wait_still_deletes_the_session(
    qualifier: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    diagnostic_error: BaseException | None,
) -> None:
    (tmp_path / "images.json").write_text('{"image_references": {"controller": "test-image"}}')
    events: list[str] = []
    wait_error = subprocess.CalledProcessError(1, _WAIT_FOR_GATEWAY)
    artifact = tmp_path / "worker-scheduling-events.jsonl"
    private = "synthetic private event text"
    pod = {"kind": "Pod", "namespace": "test-session", "name": "research--probe-0123456789ab"}
    event = {
        "involvedObject": pod, "reason": "FailedScheduling", "type": "Warning",
        "message": f"0/1 nodes are available: 1 Insufficient cpu. {private}",
    }  # fmt: skip

    def output(arguments: list[str], **options: object) -> str:
        if arguments[3:] == ["version", "--output=json"]:
            return _KIND_VERSION
        if arguments == _WAIT_FOR_GATEWAY:
            events.append("gateway wait")
            raise wait_error
        if arguments == _SCHEDULING_EVENTS:
            events.append("capture scheduling")
            assert options["timeout"] == 10
            if diagnostic_error is not None:
                raise diagnostic_error
            return json.dumps(
                {"items": [event, {**event, "involvedObject": {**pod, "name": "unrelated"}}]}
            )
        if arguments[3:] == ["wait", "--for=delete", "namespace/test-session", "--timeout=540s"]:
            events.append("wait for namespace deletion")
        if "--wait=false" in arguments:
            events.append("remove launcher")
        if "clusterrole/hw-qualification-fixture" in arguments:
            events.append("remove cluster fixture")
        return "{}"

    def launch(_cluster: object, kind: str) -> dict[str, str]:
        events.append(kind)
        if kind == "session.delete":
            assert artifact.exists() is (diagnostic_error is None)
        return {"namespace": "test-session", "gateway_service_account": "hw-gw-test"}

    monkeypatch.setattr(qualifier, "_output", output)
    monkeypatch.setattr(qualifier, "_launch", launch)
    monkeypatch.setattr(
        qualifier, "_fixture_objects", lambda *_args: pytest.fail("fixture started")
    )
    with pytest.raises(subprocess.CalledProcessError) as raised:
        qualifier.run(_arguments(tmp_path))
    assert raised.value is wait_error
    assert events == [
        "session.launch",
        "gateway wait",
        "capture scheduling",
        "session.delete",
        "wait for namespace deletion",
        "remove launcher",
        "remove cluster fixture",
    ]
    if diagnostic_error is None:
        assert json.loads(artifact.read_text()) == {
            "namespace": "test-session",
            "name": "research--probe-0123456789ab",
            "type": "Warning",
            "message": "insufficient cpu",
        }
    else:
        assert capsys.readouterr().err == "Worker scheduling diagnostics unavailable\n"


@pytest.mark.parametrize(
    ("kind", "status", "body", "removed"),
    [
        pytest.param("session.delete", 404, '{"error": "no session"}', True, id="no-session"),
        pytest.param("session.delete", 404, '{"error": "other"}', False, id="other-404"),
        pytest.param("session.delete", 404, "not found", False, id="page-404"),
        pytest.param("session.delete", 403, '{"error": "no session"}', False, id="forbidden"),
        pytest.param("session.launch", 404, '{"error": "no session"}', False, id="launch-404"),
    ],
)
def test_a_missing_session_counts_as_deleted(
    qualifier: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    status: int,
    body: str,
    removed: bool,
) -> None:
    monkeypatch.setattr(qualifier, "_call", lambda *_args: {"status": status, "body": body})
    if removed:
        assert qualifier._launch(None, kind) == {}
    else:
        with pytest.raises(RuntimeError, match=f"answered {status}"):
            qualifier._launch(None, kind)


_GKE_VERSION = '{"serverVersion": {"gitVersion": "v1.36.4-gke.1469000"}}'


@pytest.mark.parametrize(
    "changes",
    [{}, {"attended": True}, {"runtime_manifests": Path("inventory.json")}],
    ids=["neither", "without-inventory", "unattended"],
)
def test_a_gke_run_needs_an_attended_run_and_an_inventory(
    qualifier: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    changes: dict[str, object],
) -> None:
    (tmp_path / "images.json").write_text('{"image_references": {"controller": "test-image"}}')
    (tmp_path / "inventory.json").write_text("{}")
    if "runtime_manifests" in changes:
        changes["runtime_manifests"] = tmp_path / "inventory.json"
    requests: list[list[str]] = []

    def output(arguments: list[str], **_options: object) -> str:
        requests.append(arguments)
        assert arguments == ["kubectl", "--context", "gke-test", "version", "--output=json"]
        return _GKE_VERSION

    monkeypatch.setattr(qualifier, "_output", output)
    monkeypatch.setattr(qualifier, "_launch", lambda *_args: pytest.fail("session launched"))
    with pytest.raises(SystemExit, match="--attended and --runtime-manifests"):
        qualifier.run(_arguments(tmp_path, context="gke-test", **changes))
    assert len(requests) == 1


class _Stop(BaseException):
    """Ends a run after its removal, before its evidence is written."""


_CONTROLLER_EXEC = [
    "kubectl", "--context", "gke-test", "exec", "--namespace", "heartwood-sessions",
    "hw-qualification-controller", "--",
]  # fmt: skip
_CONTROLLER_IMAGE = "registry.test/controller@sha256:" + "1" * 64


def _attended_run(
    qualifier: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    announcement: str,
    *,
    match: str | None = None,
) -> tuple[list[object], list[dict[str, object]]]:
    """Run an attended run on a GKE server with ``announcement`` on standard input.

    The run ends at its removal, or with the ``SystemExit`` that ``match`` describes.
    Return the commands and steps in their order, and the options of each removal.
    """
    (tmp_path / "images.json").write_text(
        json.dumps({"image_references": {"controller": _CONTROLLER_IMAGE}})
    )
    (tmp_path / "inventory.json").write_text('{"node": {}}')
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w"):
        pass
    steps: list[object] = []
    removals: list[dict[str, object]] = []

    def output(arguments: list[str], **_options: object) -> str:
        steps.append(arguments)
        if arguments[3:] == ["version", "--output=json"]:
            return _GKE_VERSION
        if arguments[-2:] == ["rev-parse", "HEAD"]:
            return "a" * 40 + "\n"
        if arguments[-1] == "--porcelain":
            return ""
        return "{}"

    def run(command: list[str], **_options: object) -> subprocess.CompletedProcess[bytes]:
        steps.append(command)
        return subprocess.CompletedProcess(command, 0, stdout=archive.getvalue())

    def fixture(_cluster: object, _launched: object, built: dict[str, object]) -> None:
        assert built["runtime_manifests"] == {"node": {}}
        steps.append("create fixture")

    def launch(_cluster: object, kind: str) -> dict[str, str]:
        steps.append(kind)
        return {"namespace": "hw-s-test", "gateway_service_account": "hw-gw-test"}

    def remove(*_args: object, **options: object) -> bool:
        removals.append(options)
        raise _Stop

    monkeypatch.setattr(qualifier, "_output", output)
    monkeypatch.setattr(qualifier, "_launch", launch)
    monkeypatch.setattr(qualifier, "_fixture_objects", fixture)
    monkeypatch.setattr(qualifier, "_cluster_record", lambda *_args: {})
    monkeypatch.setattr(qualifier, "_remove", remove)
    monkeypatch.setattr(qualifier.subprocess, "run", run)
    monkeypatch.setattr(qualifier, "_retain_scheduling_failures", lambda *_args: None)
    monkeypatch.setattr(qualifier, "_network_plugin", lambda _cluster: "anetd:1")
    monkeypatch.setattr(qualifier.sys, "stdin", io.StringIO(announcement))
    arguments = _arguments(
        tmp_path, context="gke-test", attended=True, runtime_manifests=tmp_path / "inventory.json"
    )
    with pytest.raises(_Stop if match is None else SystemExit, match=match):
        qualifier.run(arguments)
    return steps, removals


def test_an_attended_run_runs_in_the_announced_directory_and_leaves_the_controller(
    qualifier: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    directory = "/qualification/output/1765900000.1"
    steps, removals = _attended_run(qualifier, tmp_path, monkeypatch, f" {directory}\n")
    printed = capsys.readouterr().out
    assert dict(line.split("=", 1) for line in printed.splitlines()[:-1]) == {
        "GKE_SESSION_NAMESPACE": "hw-s-test",
        "GKE_GATEWAY_NAMESPACE": "heartwood-sessions",
        "GKE_GATEWAY_POD": "hw-gw-test",
        "GKE_GATEWAY_CONTAINER": "gateway",
        "GKE_CONTROLLER_NAMESPACE": "heartwood-sessions",
        "GKE_CONTROLLER_POD": "hw-qualification-controller",
        "GKE_CONTROLLER_CONTAINER": "controller",
        "GKE_CONTROLLER_ACCOUNT": "hw-gw-test",
        "GKE_CONTROLLER_IMAGE": _CONTROLLER_IMAGE,
    }
    created = steps.index(
        [*_CONTROLLER_EXEC, qualifier._PYTHON, "-I", "-c", qualifier._MAKE_DIRECTORY, directory]
    )
    assert steps.index("create fixture") < created
    (suite,) = [step for step in steps if isinstance(step, list) and "pytest" in step]
    assert steps.index(suite) > created
    environment = [
        "env",
        "GITHUB_RUN_ID=1765900000",
        "GITHUB_RUN_ATTEMPT=1",
        "GITHUB_SHA=" + "a" * 40,
        "HW_QUALIFICATION_OUTPUT=" + directory,
    ]
    assert suite[: len(_CONTROLLER_EXEC) + len(environment)] == [*_CONTROLLER_EXEC, *environment]
    assert "pythonpath=/opt/qualification /opt/qualification/tests" in suite
    assert suite[suite.index("gke_session_receipt") - 1] == "-p"
    assert f"--junitxml={directory}/junit.xml" in suite
    (retained,) = [step for step in steps if isinstance(step, list) and "tar" in step]
    assert f"--directory={directory}" in retained
    # Only the session is removed; the controller stays for the collector.
    assert removals == [{"launch_attempted": True, "fixture": False}]


@pytest.mark.parametrize(
    "announcement",
    [
        "",
        "\n",
        "/qualification/output/0.1\n",
        "/qualification/output/7.2\n",
        "/qualification/output/7\n",
        "/qualification/other/7.1\n",
        "/qualification/output/7.1/..\n",
    ],
    ids=["closed", "empty", "zero", "other-attempt", "no-attempt", "other-root", "traversal"],
)
def test_an_attended_run_refuses_another_directory_and_still_removes_the_session(
    qualifier: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, announcement: str
) -> None:
    steps, removals = _attended_run(
        qualifier, tmp_path, monkeypatch, announcement, match="announces a directory"
    )
    commands = [step for step in steps if isinstance(step, list)]
    assert not [command for command in commands if qualifier._MAKE_DIRECTORY in command]
    assert not [command for command in commands if "pytest" in command]
    assert removals == [{"launch_attempted": True, "fixture": False}]


def test_an_attended_run_refuses_an_announcement_too_late_for_the_controllers_lifetime(
    qualifier: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The announcement comes after the controller's lifetime can no longer hold the cases.
    late = qualifier._LIFETIME_SECONDS - qualifier._SUITE_SECONDS + 1
    readings = [0.0]
    monkeypatch.setattr(qualifier.time, "monotonic", lambda: readings.pop(0) if readings else late)
    steps, removals = _attended_run(
        qualifier,
        tmp_path,
        monkeypatch,
        "/qualification/output/7.1\n",
        match="ends before the cases",
    )
    commands = [step for step in steps if isinstance(step, list)]
    assert not [command for command in commands if qualifier._MAKE_DIRECTORY in command]
    assert removals == [{"launch_attempted": True, "fixture": False}]


def test_an_attended_run_needs_a_clean_checkout(
    qualifier: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "images.json").write_text('{"image_references": {"controller": "test-image"}}')
    (tmp_path / "inventory.json").write_text("{}")

    def output(arguments: list[str], **_options: object) -> str:
        if arguments[3:] == ["version", "--output=json"]:
            return _GKE_VERSION
        if arguments[-1] == "--porcelain":
            return " M deploy/qualify-kubernetes-worker.py\n"
        return "a" * 40 if arguments[-1] == "HEAD" else "{}"

    monkeypatch.setattr(qualifier, "_output", output)
    monkeypatch.setattr(qualifier, "_network_plugin", lambda _cluster: "anetd:1")
    monkeypatch.setattr(qualifier, "_launch", lambda *_args: pytest.fail("session launched"))
    arguments = _arguments(
        tmp_path, context="gke-test", attended=True, runtime_manifests=tmp_path / "inventory.json"
    )
    with pytest.raises(SystemExit, match="clean checkout"):
        qualifier.run(arguments)


@pytest.mark.parametrize("launcher", [False, True, "failing"])
def test_teardown_removes_the_controller_and_the_objects_around_it(
    qualifier: ModuleType, monkeypatch: pytest.MonkeyPatch, launcher: bool | str
) -> None:
    commands: list[list[str]] = []
    deletions: list[str] = []

    def output(arguments: list[str], **_options: object) -> str:
        if arguments[3:5] == ["get", "pod"]:
            assert arguments[5:] == [
                "hw-qualification-launcher", "--namespace", "heartwood-sessions",
                "--ignore-not-found", "--output=name",
            ]  # fmt: skip
            return "pod/hw-qualification-launcher\n" if launcher else ""
        commands.append(arguments)
        return ""

    def launch(_cluster: object, kind: str) -> dict[str, str]:
        deletions.append(kind)
        if launcher == "failing" and len(deletions) == 1:
            raise RuntimeError("The control service answered 500")
        return {}

    monkeypatch.setattr(qualifier, "_output", output)
    monkeypatch.setattr(qualifier, "_launch", launch)
    if launcher == "failing":
        with pytest.raises(RuntimeError):
            qualifier.teardown(argparse.Namespace(context="gke-test"))
        namespaced, cluster = commands
        assert "pod/hw-qualification-launcher" not in namespaced
        assert "pod/hw-qualification-controller" in namespaced
        assert "clusterrolebinding/hw-qualification-fixture" in cluster
        commands.clear()
    qualifier.teardown(argparse.Namespace(context="gke-test"))
    # A run stopped before it deleted its session leaves the launcher, through which the
    # session is deleted; the controller and the objects around it go in every case.
    assert deletions == ["session.delete"] * (2 if launcher == "failing" else int(bool(launcher)))
    namespaced, cluster = commands
    assert namespaced[:4] == ["kubectl", "--context", "gke-test", "delete"]
    assert {"pod/hw-qualification-controller", "pod/hw-qualification-launcher"} <= {*namespaced}
    assert "validatingwebhookconfiguration/hw-qualification-delete-conflict" in cluster


class _FixtureCluster:
    """Records the objects that the fixture applies."""

    context = "gke-test"

    def __init__(self) -> None:
        self.applied: list[dict[str, object]] = []

    def apply(self, *documents: dict[str, object]) -> None:
        self.applied.extend(documents)

    def kubectl(self, *_arguments: str) -> str:
        return "synthetic-token"


def test_the_control_plane_proxy_reaches_only_the_webhook_port(
    qualifier: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    certificate = {"tls.crt": "certificate", "tls.key": "key", "ca.crt": "authority"}
    monkeypatch.setattr(qualifier, "_provider_certificate", lambda *_args: certificate)
    monkeypatch.setattr(qualifier, "_researcher_password", lambda *_args: "password")
    cluster = _FixtureCluster()
    launched = {
        "namespace": "hw-s-test",
        "session": "test",
        "gateway_service_account": "hw-gw-test",
        "openshell_endpoint": "https://openshell.hw-s-test.svc.cluster.local:8080",
    }
    references = dict.fromkeys(
        [
            *("controller", "worker", "gateway", "supervisor", "sandbox"),
            *("symlink_workspace", "replacement_worker"),
        ],
        "registry.test/image@sha256:" + "1" * 64,
    )
    built = {"image_references": references, "worker_interpreter": "/usr/bin/python3"}
    qualifier._fixture_objects(cluster, launched, built)
    (policy,) = [
        item
        for item in cluster.applied
        if item["kind"] == "NetworkPolicy"
        and item["metadata"]["name"] == "hw-qualification-provider"
    ]
    sources, proxy = policy["spec"]["ingress"]
    assert {port["port"] for port in sources["ports"]} == {19671, 19672}
    assert proxy == {
        "from": [
            {
                "namespaceSelector": {
                    "matchLabels": {"kubernetes.io/metadata.name": "kube-system"}
                },
                "podSelector": {"matchLabels": {"k8s-app": "konnectivity-agent"}},
            }
        ],
        "ports": [{"protocol": "TCP", "port": 19674}],
    }
    (controller,) = [
        item
        for item in cluster.applied
        if item["metadata"]["name"] == "hw-qualification-controller"
    ]
    env = {item["name"]: item["value"] for item in controller["spec"]["containers"][0]["env"]}
    # An attended run names its run only when the suite starts.
    assert "GITHUB_RUN_ID" not in env
    assert env["HW_QUALIFICATION_OUTPUT"] == "/qualification/output"


class _RecordCluster:
    context = "gke-test"

    def __init__(self, daemonsets: list[str]) -> None:
        self.daemonsets = daemonsets

    def json(self, *arguments: str) -> dict[str, object]:
        kind = arguments[0]
        if kind == "daemonsets":
            return {
                "items": [
                    {
                        "metadata": {"name": name},
                        "spec": {"template": {"spec": {"containers": [{"image": f"{name}:1"}]}}},
                    }
                    for name in self.daemonsets
                ]
            }
        if kind == "namespace":
            return {"metadata": {"labels": {}}}
        return {"items": []}

    def kubectl(self, *_arguments: str) -> str:
        return _GKE_VERSION


@pytest.mark.parametrize(
    ("daemonsets", "plugin"),
    [
        (["kube-proxy", "anetd"], "anetd:1"),
        (["calico-node"], "calico-node:1"),
        (["kube-proxy"], None),
    ],
    ids=["dataplane-v2", "calico", "none"],
)
def test_the_cluster_record_names_the_network_plugin_that_runs(
    qualifier: ModuleType, daemonsets: list[str], plugin: str | None
) -> None:
    launched = {
        "namespace": "hw-s-test",
        "session": "test",
        "launch_requests": 1,
        "namespace_uid": "uid",
        "kube_system_uid": "system",
        "gateway_service_account": "hw-gw-test",
    }
    cluster = _RecordCluster(daemonsets)
    if plugin is None:
        with pytest.raises(RuntimeError, match="no known NetworkPolicy plugin"):
            qualifier._network_plugin(cluster)
        return
    assert qualifier._network_plugin(cluster) == plugin
    record = qualifier._cluster_record(cluster, launched, plugin)
    assert record["network_plugin"] == plugin
    assert record["cluster"] == "gke-test"
    assert record["kubernetes"] == "v1.36.4-gke.1469000"


def test_a_cluster_without_a_known_network_plugin_gets_no_session(
    qualifier: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "images.json").write_text('{"image_references": {"controller": "test-image"}}')
    requests: list[list[str]] = []

    def output(arguments: list[str], **_options: object) -> str:
        requests.append(arguments)
        if arguments[3:] == ["version", "--output=json"]:
            return _KIND_VERSION
        assert arguments[3:5] == ["get", "daemonsets"]
        return '{"items": [{"metadata": {"name": "kube-proxy"}}]}'

    monkeypatch.setattr(qualifier, "_output", output)
    monkeypatch.setattr(qualifier, "_launch", lambda *_args: pytest.fail("session launched"))
    with pytest.raises(RuntimeError, match="no known NetworkPolicy plugin"):
        qualifier.run(_arguments(tmp_path))
    assert len(requests) == 2


@pytest.mark.parametrize("matches", [True, False], ids=["same-image", "other-image"])
def test_a_pushed_image_is_referenced_by_the_registry_digest_of_the_local_image(
    qualifier: ModuleType, monkeypatch: pytest.MonkeyPatch, matches: bool
) -> None:
    image, digest = "sha256:" + "a" * 64, "sha256:" + "b" * 64
    commands: list[list[str]] = []

    def output(arguments: list[str], **_options: object) -> str:
        commands.append(arguments)
        return digest + "\n" if "imagetools" in arguments else ""

    def identity(reference: str, architecture: str) -> dict[str, object]:
        assert (reference, architecture) == (
            f"registry.test/project/heartwood-worker@{digest}",
            "amd64",
        )
        return {
            "manifests": {digest: "{}"},
            "config_id": image if matches else "sha256:" + "c" * 64,
        }

    monkeypatch.setattr(qualifier, "_output", output)
    monkeypatch.setattr(qualifier, "registry_identity", identity)
    tag = "registry.test/project/heartwood-worker:qualification-aaaaaaaaaaaa"
    if matches:
        assert (
            qualifier._push(image, "registry.test/project", "heartwood-worker")
            == f"registry.test/project/heartwood-worker@{digest}"
        )
    else:
        with pytest.raises(RuntimeError, match="another image"):
            qualifier._push(image, "registry.test/project", "heartwood-worker")
    assert commands[:2] == [["docker", "tag", image, tag], ["docker", "push", tag]]


class _Builder:
    """The Docker qualification's build steps, which write each image identifier."""

    def __init__(self, manifest: dict[str, object]) -> None:
        self.manifest = manifest

    def verified_gateway(self, _artifacts: Path) -> tuple[dict[str, object], dict[str, str]]:
        return self.manifest, {"gateway": "record"}

    def timestamp(self) -> str:
        return "2026-12-17T00:00:00Z"

    def digest(self, _path: Path) -> str:
        return "source-digest"

    def embedded_build_records(self, _image: str) -> dict[str, object]:
        return {}

    def run(self, command: list[str]) -> None:
        iidfile = Path(command[command.index("--iidfile") + 1])
        iidfile.write_text("sha256:" + iidfile.name.removesuffix("-image-id").ljust(64, "0"))


def test_a_registry_run_pushes_the_built_images_and_keeps_the_chart_pins(
    qualifier: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = Path(__file__).resolve().parents[2]
    manifest = json.loads((root / "images/worker/candidate/gateway.json").read_text())
    published = {
        "worker": "ghcr.io/test/heartwood-worker@sha256:" + "a" * 64,
        "gateway": "ghcr.io/test/openshell-gateway@sha256:" + "b" * 64,
    }
    pushed: list[tuple[str, str, str]] = []

    def output(arguments: list[str], **_options: object) -> str:
        if arguments[:3] == ["docker", "image", "inspect"] and "--format" in arguments:
            return "sha256:" + "c" * 64 + "\n"
        if arguments[:3] == ["docker", "image", "inspect"]:
            inspected = {
                "Id": arguments[-1] if arguments[-1].startswith("sha256:") else "sha256:local",
                "Config": {"Labels": {}, "WorkingDir": "/workspace-link"},
                "RepoDigests": [],
            }
            return json.dumps([inspected])
        assert arguments[:2] == ["docker", "run"]
        return "symlink\n" if "/workspace-link" in arguments[-1] else "/usr/bin/python3\n"

    def push(image: str, registry: str, repository: str) -> str:
        pushed.append((image, registry, repository))
        return f"{registry}/{repository}@{image}"

    monkeypatch.setattr(qualifier, "_native", lambda: _Builder(manifest))
    monkeypatch.setattr(qualifier, "_output", output)
    monkeypatch.setattr(qualifier, "_push", push)
    output_directory = tmp_path / "output"
    qualifier.images(
        argparse.Namespace(
            gateway_artifacts=tmp_path,
            output=output_directory,
            worker_image=published["worker"],
            runtime_image="ghcr.io/test/heartwood-runtime@sha256:" + "d" * 64,
            published_gateway=published["gateway"],
            cluster=None,
            registry="registry.test/project/qualification",
        )
    )
    written = json.loads((output_directory / "images.json").read_text())
    registry = "registry.test/project/qualification"
    assert pushed == [
        (written["images"][name], registry, repository)
        for name, repository in (
            ("controller", "heartwood-qualification-controller"),
            ("symlink_workspace", "heartwood-symlink-workspace"),
            ("replacement_worker", "heartwood-worker"),
        )
    ]
    assert written["image_references"] == {
        **published,
        "controller": f"{registry}/heartwood-qualification-controller@"
        + written["images"]["controller"],
        "symlink_workspace": f"{registry}/heartwood-symlink-workspace@"
        + written["images"]["symlink_workspace"],
        "replacement_worker": f"{registry}/heartwood-worker@"
        + written["images"]["replacement_worker"],
        "supervisor": manifest["images"]["supervisor"],
        "sandbox": manifest["images"]["sandbox"],
    }
    assert written["openshell_repository"] == ""
    assert written["invocation"]["registry"] == registry
    assert written["invocation"]["cluster"] is None
    assert written["worker_interpreter"] == "/usr/bin/python3"


def test_a_registry_run_keeps_the_chart_pins_of_the_gateway_build(qualifier: ModuleType) -> None:
    root = Path(__file__).resolve().parents[2]
    manifest = json.loads((root / "images/worker/candidate/gateway.json").read_text())
    pinned = qualifier._chart_openshell_images(manifest)
    assert pinned == {name: manifest["images"][name] for name in ("supervisor", "sandbox")}
    other = {
        **manifest,
        "images": {**manifest["images"], "sandbox": "registry.test/sandbox@sha256:" + "0" * 64},
    }
    with pytest.raises(RuntimeError, match="other OpenShell images"):
        qualifier._chart_openshell_images(other)
