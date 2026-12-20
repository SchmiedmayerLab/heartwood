# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Checks of the rendered job service and the Funnel executor of each project."""

from __future__ import annotations

import base64
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from heartwood_platform.jobs.__main__ import Settings
from test_chart import _CHART, _TEMPLATE, _named, _render

_PROJECTS = ("demo", "other", "small", "idle", "brief")
_SERVER_RULES = [
    {"apiGroups": ["batch"], "resources": ["jobs"], "verbs": ["create", "list", "get", "delete"]},
    {"apiGroups": [""], "resources": ["persistentvolumeclaims"], "verbs": ["create"]},
    {"apiGroups": [""], "resources": ["pods"], "verbs": ["get", "list"]},
    {"apiGroups": [""], "resources": ["secrets"], "verbs": ["create", "delete"]},
]
_WORKER_RULES = [
    {"apiGroups": ["batch"], "resources": ["jobs"], "verbs": ["create"]},
    {"apiGroups": [""], "resources": ["pods"], "verbs": ["watch"]},
    {"apiGroups": [""], "resources": ["pods/log"], "verbs": ["get"]},
]


@pytest.fixture(scope="module")
def objects() -> list[dict[str, Any]]:
    return _render("values-kind.yaml")


def _server_config(objects: list[dict[str, Any]], project: str) -> dict[str, Any]:
    secret = _named(objects, "Secret", "funnel-server-config", f"hw-jobs-{project}")
    config = yaml.safe_load(base64.b64decode(secret["data"]["server.yaml"]))
    assert isinstance(config, dict)
    return config


def _worker_config(objects: list[dict[str, Any]], project: str) -> dict[str, Any]:
    config_map = _named(objects, "ConfigMap", "funnel-worker-config", f"hw-jobs-{project}")
    config = yaml.safe_load(config_map["data"]["worker.yaml"])
    assert isinstance(config, dict)
    return config


def _funnel_job(template: str, data: dict[str, Any], tmp_path: Path) -> dict[str, Any]:
    """Render a deployed Go template of Funnel with the data that Funnel supplies."""
    chart = tmp_path / str(len(list(tmp_path.iterdir())))
    templates = chart / "templates"
    templates.mkdir(parents=True)
    (chart / "Chart.yaml").write_text("apiVersion: v2\nname: funnel\nversion: 1.0.0\n")
    (templates / "job.yaml").write_text("{{ with .Values.task }}" + template + "{{ end }}")
    values = chart / "task.json"
    values.write_text(json.dumps({"task": data}))
    rendered = subprocess.run(
        ["helm", "template", "funnel", str(chart), "-f", str(values)],
        capture_output=True,
        text=True,
        check=True,
    )
    job = yaml.safe_load(rendered.stdout)
    assert isinstance(job, dict)
    return job


def _executor_job(
    kubernetes: dict[str, Any], tmp_path: Path, project: str, count: int
) -> dict[str, Any]:
    task = {
        "TaskId": "task",
        "JobId": 0,
        "JobsNamespace": f"hw-jobs-{project}",
        "Image": "example.test/task",
        "Command": ["true"],
        "Workdir": "/work",
        "Cpus": 1,
        "RamGb": 1,
        "GPUCount": count,
        "Tolerations": kubernetes.get("Tolerations", []),
        "NodeSelector": kubernetes.get("NodeSelector", {}),
    }
    return _funnel_job(kubernetes["ExecutorTemplate"], task, tmp_path)


def _worker_job(
    kubernetes: dict[str, Any], tmp_path: Path, project: str, count: int
) -> dict[str, Any]:
    task = {
        "TaskId": "task",
        "JobsNamespace": f"hw-jobs-{project}",
        "Image": "example.test/funnel",
        "WorkerCredentialSecret": "funnel-worker-credential-task",
        "GPUCount": count,
        "Tolerations": kubernetes.get("Tolerations", []),
        "NodeSelector": kubernetes.get("NodeSelector", {}),
    }
    return _funnel_job(kubernetes["WorkerTemplate"], task, tmp_path)


@pytest.mark.parametrize("project", _PROJECTS)
def test_each_project_has_a_restricted_jobs_namespace_with_quota_and_default_deny(
    objects: list[dict[str, Any]], project: str
) -> None:
    namespace = f"hw-jobs-{project}"
    labels = _named(objects, "Namespace", namespace)["metadata"]["labels"]
    assert labels["pod-security.kubernetes.io/enforce"] == "restricted"
    assert labels["heartwood.platform/jobs"] == "true"
    quota = _named(objects, "ResourceQuota", "jobs", namespace)["spec"]["hard"]
    assert {"requests.cpu", "limits.memory", "pods", "requests.storage"} <= set(quota)
    deny = _named(objects, "NetworkPolicy", "default-deny", namespace)["spec"]
    assert deny == {"podSelector": {}, "policyTypes": ["Ingress", "Egress"]}
    selected = [
        item["spec"]["podSelector"]
        for item in objects
        if item["kind"] == "NetworkPolicy" and item["metadata"]["namespace"] == namespace
    ]
    # No policy selects executor pods, so they reach nothing and nothing reaches them.
    assert {"matchLabels": {"heartwood.platform/role": "funnel-executor"}} not in selected
    assert len(selected) == 3


def test_the_server_is_reached_by_workers_and_the_job_service_only(
    objects: list[dict[str, Any]],
) -> None:
    policy = _named(objects, "NetworkPolicy", "funnel-server", "hw-jobs-demo")["spec"]
    sources = [(rule["from"], rule["ports"][0]["port"]) for rule in policy["ingress"]]
    assert sources[0] == (
        [{"podSelector": {"matchLabels": {"heartwood.platform/role": "funnel-worker"}}}],
        9090,
    )
    (jobs,) = sources[1][0]
    assert sources[1][1] == 8000
    assert jobs["namespaceSelector"] == {
        "matchLabels": {"kubernetes.io/metadata.name": "heartwood-platform"}
    }
    assert jobs["podSelector"]["matchLabels"]["app.kubernetes.io/component"] == "jobs"
    worker = _named(objects, "NetworkPolicy", "funnel-worker", "hw-jobs-demo")["spec"]
    assert worker["policyTypes"] == ["Egress"]
    destinations = [rule["ports"][0]["port"] for rule in worker["egress"]]
    # The server's gRPC port, the object store, DNS and the API server.
    assert destinations == [9090, 7070, 53, 443]


@pytest.mark.parametrize("project", _PROJECTS)
def test_roles_grant_the_recorded_verbs_and_no_secret_read(
    objects: list[dict[str, Any]], project: str
) -> None:
    namespace = f"hw-jobs-{project}"
    assert _named(objects, "Role", "funnel-server", namespace)["rules"] == _SERVER_RULES
    assert _named(objects, "Role", "funnel-worker", namespace)["rules"] == _WORKER_RULES
    executor = _named(objects, "ServiceAccount", "funnel-executor", namespace)
    assert executor["automountServiceAccountToken"] is False


@pytest.mark.parametrize("project", _PROJECTS)
def test_the_server_serves_tls_and_issues_per_task_worker_credentials(
    objects: list[dict[str, Any]], tmp_path: Path, project: str
) -> None:
    config = _server_config(objects, project)
    server = config["Server"]
    assert server["TLSCertFile"] == "/etc/funnel-tls/tls.crt"
    assert server["WorkerCredentialKeyFile"] == "/etc/funnel-worker-key/key"
    assert server["TaskAccess"] == "OwnerOrAdmin"
    # The job service is the only Basic user; there is no shared worker user.
    assert [(user["User"], user["Admin"]) for user in server["BasicAuth"]] == [("jobsvc", True)]
    template = _worker_job(config["Kubernetes"], tmp_path, project, 0)
    pod = template["spec"]["template"]["spec"]
    assert pod["hostUsers"] is False
    assert pod["serviceAccountName"] == "funnel-worker"
    # The worker moves files with presigned HTTPS URLs and trusts the platform CA alone.
    (worker,) = pod["containers"]
    assert {"name": "SSL_CERT_FILE", "value": "/etc/platform-ca/ca.crt"} in worker["env"]
    assert "WorkerCredentialSecret" in config["Kubernetes"]["WorkerTemplate"]
    deployment = _named(objects, "Deployment", "funnel-server", f"hw-jobs-{project}")
    volumes = {item["name"]: item for item in deployment["spec"]["template"]["spec"]["volumes"]}
    assert volumes["tls"]["secret"]["secretName"] == "funnel-server-tls"
    assert volumes["worker-key"]["secret"]["secretName"] == "funnel-worker-key"


@pytest.mark.parametrize("project", _PROJECTS)
def test_workers_hold_no_credential_and_executors_no_token(
    objects: list[dict[str, Any]], tmp_path: Path, project: str
) -> None:
    config = _worker_config(objects, project)
    assert config["RPCClient"] == {
        "ServerAddress": f"funnel-server.hw-jobs-{project}.svc:9090",
        "TLSCAFile": "/etc/platform-ca/ca.crt",
        "CredentialFile": "/etc/funnel-task/credential",
    }
    assert "Server" not in config
    template = _executor_job(config["Kubernetes"], tmp_path, project, 0)
    pod = template["spec"]["template"]["spec"]
    assert pod["automountServiceAccountToken"] is False
    assert pod["hostUsers"] is False
    assert pod["serviceAccountName"] == "funnel-executor"
    assert "volumes" not in pod
    assert template["metadata"]["labels"]["heartwood.platform/role"] == "funnel-executor"


@pytest.mark.parametrize("project", _PROJECTS)
def test_only_presigned_http_transfers_are_enabled(
    objects: list[dict[str, Any]], project: str
) -> None:
    for config in (_server_config(objects, project), _worker_config(objects, project)):
        assert {
            name: config[name]["Disabled"]
            for name in ("AmazonS3", "GoogleStorage", "Swift", "FTPStorage", "HTTPStorage")
        } == {
            "AmazonS3": True,
            "GoogleStorage": True,
            "Swift": True,
            "FTPStorage": True,
            "HTTPStorage": False,
        }
        assert "GenericS3" not in config


def test_the_job_service_configuration_matches_the_executors(
    objects: list[dict[str, Any]],
) -> None:
    config_map = _named(objects, "ConfigMap", "heartwood-jobs", "heartwood-platform")
    settings = Settings.model_validate_json(config_map["data"]["configuration.json"])
    assert [project.id for project in settings.projects] == list(_PROJECTS)
    assert settings.audience == "heartwood-jobs"
    assert settings.images
    # Presigned URLs name the store over HTTPS, verified against the platform CA.
    assert settings.store.endpoint == "https://versitygw.heartwood-platform.svc.cluster.local:7070"
    assert str(settings.store.ca_file) == "/etc/heartwood-jobs/platform-ca/ca.crt"
    passwords = _named(objects, "Secret", "heartwood-jobs-executors", "heartwood-platform")["data"]
    for project in settings.projects:
        assert project.executor.url == f"https://funnel-server.hw-jobs-{project.id}.svc:8000"
        (user,) = _server_config(objects, project.id)["Server"]["BasicAuth"]
        assert base64.b64decode(passwords[project.id]).decode() == user["Password"]
        assert project.store.bucket == f"hw-project-{project.id}"


def test_the_executors_report_a_task_that_no_node_takes_within_the_start_deadline(
    objects: list[dict[str, Any]],
) -> None:
    config_map = _named(objects, "ConfigMap", "heartwood-jobs", "heartwood-platform")
    settings = Settings.model_validate_json(config_map["data"]["configuration.json"])
    for project in settings.projects:
        kubernetes = _server_config(objects, project.id)["Kubernetes"]
        # The Funnel server fails a task whose worker pod stays unscheduled this long.
        assert kubernetes["Timeout"] == {"duration": f"{settings.start_deadline_seconds}s"}
        # The job service waits four reconcile periods for that report.
        assert kubernetes["ReconcileRate"] == "15s"
    changed = _render_gpu_project("--set", "jobs.startDeadlineSeconds=900")
    kubernetes = _server_config(changed, "synthetic")["Kubernetes"]
    assert kubernetes["Timeout"] == {"duration": "900s"}


def test_the_job_service_is_reached_by_gateways_and_uses_no_api_token(
    objects: list[dict[str, Any]],
) -> None:
    policy = _named(objects, "NetworkPolicy", "heartwood-jobs", "heartwood-platform")["spec"]
    assert policy["ingress"] == [
        {
            "from": [
                {
                    "namespaceSelector": {
                        "matchLabels": {"kubernetes.io/metadata.name": "heartwood-sessions"}
                    }
                }
            ],
            "ports": [{"protocol": "TCP", "port": 8443}],
        }
    ]
    pod = _named(objects, "StatefulSet", "heartwood-jobs", "heartwood-platform")["spec"][
        "template"
    ]["spec"]
    assert pod["automountServiceAccountToken"] is False
    (token,) = [item for item in pod["volumes"] if item["name"] == "control-token"]
    (source,) = token["projected"]["sources"]
    assert source["serviceAccountToken"]["audience"] == "heartwood-control"
    control = json.loads(
        _named(objects, "ConfigMap", "heartwood-control", "heartwood-platform")["data"][
            "configuration.json"
        ]
    )
    # The data service and the job service, and no other account by default.
    assert control["context_callers"] == [
        "system:serviceaccount:heartwood-platform:heartwood-data",
        "system:serviceaccount:heartwood-platform:heartwood-jobs",
    ]
    assert control["job_callers"] == ["system:serviceaccount:heartwood-platform:heartwood-jobs"]
    # Hosted gateways offer the job service's tools at its Service name.
    assert control["hosted"]["jobs_url"] == (
        "https://heartwood-jobs.heartwood-platform.svc.cluster.local:8443"
    )


def test_worker_created_jobs_are_confined_to_their_own_task(
    objects: list[dict[str, Any]],
) -> None:
    policy = _named(objects, "ValidatingAdmissionPolicy", "heartwood-funnel-worker-jobs")["spec"]
    assert policy["failurePolicy"] == "Fail"
    messages = {item["message"] for item in policy["validations"]}
    assert "worker-created Jobs may mount only their task's workspace claim" in messages
    assert "worker-created Jobs must belong to the task of the worker's pod" in messages
    binding = _named(objects, "ValidatingAdmissionPolicyBinding", "heartwood-funnel-worker-jobs")
    assert binding["spec"]["validationActions"] == ["Deny"]
    assert binding["spec"]["matchResources"]["namespaceSelector"] == {
        "matchLabels": {"heartwood.platform/jobs": "true"}
    }


def test_workers_reach_the_object_store(objects: list[dict[str, Any]]) -> None:
    ingress = _named(objects, "NetworkPolicy", "versitygw", "heartwood-platform")["spec"]["ingress"]
    sources = ingress[0]["from"]
    assert {
        "namespaceSelector": {"matchLabels": {"heartwood.platform/jobs": "true"}},
        "podSelector": {"matchLabels": {"heartwood.platform/role": "funnel-worker"}},
    } in sources


def test_gpus_are_bounded_by_the_quota_of_each_project(objects: list[dict[str, Any]]) -> None:
    for project in _PROJECTS:
        quota = _named(objects, "ResourceQuota", "jobs", f"hw-jobs-{project}")["spec"]["hard"]
        # One GPU for each of the four active tasks, for project other alone, which holds
        # the GPU entitlement.
        assert quota["requests.nvidia.com/gpu"] == ("4" if project == "other" else "0")
        assert quota["count/jobs.batch"] == "40"
        labels = _named(objects, "Namespace", f"hw-jobs-{project}")["metadata"]["labels"]
        assert labels.get("heartwood.platform/gpu") == ("true" if project == "other" else None)
    policy = _named(objects, "ValidatingAdmissionPolicy", "heartwood-funnel-worker-jobs")["spec"]
    assert "worker-created Jobs run one pod once" in {
        item["message"] for item in policy["validations"]
    }


def test_worker_created_jobs_run_without_a_pod_failure_policy(
    objects: list[dict[str, Any]],
) -> None:
    policy = _named(objects, "ValidatingAdmissionPolicy", "heartwood-funnel-worker-jobs")["spec"]
    (rule,) = [
        item["expression"]
        for item in policy["validations"]
        if item["message"] == "worker-created Jobs run one pod once"
    ]
    assert "!has(object.spec.podFailurePolicy)" in rule
    assert "restartPolicy == 'Never'" in rule
    # A container's own restart policy or rules would run it again inside the pod.
    assert "!has(c.restartPolicy) && !has(c.restartPolicyRules)" in rule


def test_worker_created_jobs_tolerate_only_the_gpu_taint_and_only_for_gpu_tasks(
    objects: list[dict[str, Any]],
) -> None:
    policy = _named(objects, "ValidatingAdmissionPolicy", "heartwood-funnel-worker-jobs")["spec"]
    rules = {item["message"]: item["expression"] for item in policy["validations"]}
    variables = {item["name"]: item["expression"] for item in policy["variables"]}
    scheduling = rules[
        "worker-created Jobs must not choose their node, scheduling, runtime or host name"
    ]
    assert "tolerations" not in scheduling
    taint = rules[
        "worker-created Jobs may tolerate only the GPU taint nvidia.com/gpu=present:NoSchedule"
    ]
    for part in (
        "size(variables.tolerations) == 1",
        "t.key == 'nvidia.com/gpu'",
        "t.effect == 'NoSchedule'",
        "!has(t.tolerationSeconds)",
        "t.operator == 'Exists'",
        "t.value == 'present'",
    ):
        assert part in taint
    entitled = rules[
        "only GPU tasks of a project with the GPU entitlement may tolerate the GPU taint"
    ]
    assert entitled == (
        "size(variables.tolerations) == 0 || (variables.gpuEntitled && variables.gpuTask)"
    )
    assert (
        "namespaceObject.metadata.labels['heartwood.platform/gpu'] == 'true'"
        in (variables["gpuEntitled"])
    )
    assert "'nvidia.com/gpu' in c.resources.limits" in variables["gpuTask"]


@pytest.mark.parametrize(
    ("project", "count"), [("demo", 0), ("demo", 2), ("other", 0), ("other", 2)]
)
def test_worker_and_executor_templates_place_only_gpu_tasks_on_the_gpu_nodes(
    objects: list[dict[str, Any]], tmp_path: Path, project: str, count: int
) -> None:
    pods = [
        _executor_job(_worker_config(objects, project)["Kubernetes"], tmp_path, project, count),
        _worker_job(_server_config(objects, project)["Kubernetes"], tmp_path, project, count),
    ]
    for pod in (job["spec"]["template"]["spec"] for job in pods):
        if project == "other" and count > 0:
            assert pod["tolerations"] == [
                {
                    "key": "nvidia.com/gpu",
                    "operator": "Equal",
                    "value": "present",
                    "effect": "NoSchedule",
                }
            ]
            assert pod["nodeSelector"] == {"heartwood.platform/simulated-gpu": "true"}
        else:
            assert "tolerations" not in pod
            assert "nodeSelector" not in pod


@pytest.mark.parametrize("count", [0, 1])
def test_an_executor_runs_on_the_node_of_its_worker(
    objects: list[dict[str, Any]], tmp_path: Path, count: int
) -> None:
    kubernetes = _worker_config(objects, "other")["Kubernetes"]
    executor = _executor_job(kubernetes, tmp_path, "other", count)["spec"]["template"]
    worker = _worker_job(_server_config(objects, "other")["Kubernetes"], tmp_path, "other", count)
    (term,) = executor["spec"]["affinity"]["podAffinity"][
        "requiredDuringSchedulingIgnoredDuringExecution"
    ]
    assert set(executor["spec"]["affinity"]) == {"podAffinity"}
    assert term == {
        "labelSelector": {
            "matchLabels": {
                "heartwood.platform/role": "funnel-worker",
                "heartwood.platform/task": "task",
            }
        },
        "topologyKey": "kubernetes.io/hostname",
    }
    # The term selects the worker's pod by labels that the worker template sets.
    labels = worker["spec"]["template"]["metadata"]["labels"]
    assert term["labelSelector"]["matchLabels"].items() <= labels.items()


def test_worker_created_jobs_require_the_node_of_their_worker(
    objects: list[dict[str, Any]],
) -> None:
    policy = _named(objects, "ValidatingAdmissionPolicy", "heartwood-funnel-worker-jobs")["spec"]
    (rule,) = [
        item["expression"]
        for item in policy["validations"]
        if item["message"] == "worker-created Jobs must run on the node of their task's worker pod"
    ]
    for required in (
        "size(variables.pod.affinity.podAffinity."
        "requiredDuringSchedulingIgnoredDuringExecution) == 1",
        "term.topologyKey == 'kubernetes.io/hostname'",
        "!has(term.namespaces) && !has(term.namespaceSelector)",
        "!has(term.labelSelector.matchExpressions)",
        "size(term.labelSelector.matchLabels) == 2",
        "term.labelSelector.matchLabels['heartwood.platform/task'] == variables.task",
    ):
        assert required in rule
    assert "!has(variables.pod.affinity.nodeAffinity)" in _scheduling_rule(objects)


_GPU_PROJECT = (
    'projects=[{"id":"synthetic","billingAttributionRef":"synthetic-grant",'
    '"policyRef":"synthetic-policy","gpu":true}]'
)
_GKE_SELECTOR = {
    "cloud.google.com/gke-accelerator": "nvidia-l4",
    "cloud.google.com/gke-spot": "true",
}


def _render_gpu_project(*arguments: str) -> list[dict[str, Any]]:
    """Render a project with the GPU entitlement and further values."""
    output = subprocess.run(
        [*_TEMPLATE, "--set-json", _GPU_PROJECT, *arguments],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return [item for item in yaml.safe_load_all(output) if item is not None]


def _scheduling_rule(objects: list[dict[str, Any]]) -> str:
    policy = _named(objects, "ValidatingAdmissionPolicy", "heartwood-funnel-worker-jobs")["spec"]
    (rule,) = [
        item["expression"]
        for item in policy["validations"]
        if item["message"]
        == "worker-created Jobs must not choose their node, scheduling, runtime or host name"
    ]
    assert isinstance(rule, str)
    return rule


def test_gke_gpu_tasks_select_the_l4_spot_nodes(tmp_path: Path) -> None:
    objects = _render_gpu_project("--values", str(_CHART / "values-gke.yaml"))
    kubernetes = _worker_config(objects, "synthetic")["Kubernetes"]
    assert kubernetes["NodeSelector"] == _GKE_SELECTOR
    pod = _executor_job(kubernetes, tmp_path, "synthetic", 1)["spec"]["template"]["spec"]
    assert pod["nodeSelector"] == _GKE_SELECTOR
    assert pod["tolerations"][0]["key"] == "nvidia.com/gpu"
    # The worker of a GPU task runs on the same node pool, where its executor joins it.
    server = _server_config(objects, "synthetic")["Kubernetes"]
    worker = _worker_job(server, tmp_path, "synthetic", 1)["spec"]["template"]["spec"]
    assert worker["nodeSelector"] == _GKE_SELECTOR
    assert worker["tolerations"] == pod["tolerations"]
    # The admission policy admits exactly this selector, and only for entitled GPU tasks.
    assert (
        "|| (variables.gpuEntitled && variables.gpuTask && variables.pod.nodeSelector == "
        + json.dumps(_GKE_SELECTOR, separators=(",", ":"))
        + ")"
    ) in _scheduling_rule(objects)


def test_without_a_gpu_node_selector_no_job_selects_nodes(tmp_path: Path) -> None:
    objects = _render_gpu_project()
    kubernetes = _worker_config(objects, "synthetic")["Kubernetes"]
    assert "NodeSelector" not in kubernetes
    assert "NodeSelector" not in _server_config(objects, "synthetic")["Kubernetes"]
    pod = _executor_job(kubernetes, tmp_path, "synthetic", 1)["spec"]["template"]["spec"]
    assert "nodeSelector" not in pod
    rule = _scheduling_rule(objects)
    assert "(!has(variables.pod.nodeSelector) || size(variables.pod.nodeSelector) == 0)" in rule
    assert "variables.pod.nodeSelector ==" not in rule


@pytest.mark.parametrize(
    "selector",
    [
        # A value or a key outside label syntax would change the admission expression.
        '{"cloud.google.com/gke-accelerator":"nvidia-l4\\" || true || \\""}',
        '{"a\\" || true || \\"b":"x"}',
        '{"cloud.google.com/gke-accelerator":"' + "a" * 64 + '"}',
    ],
)
def test_schema_restricts_the_gpu_node_selector_to_labels(selector: str) -> None:
    result = subprocess.run(
        [*_TEMPLATE, "--set-json", f"gpu.nodeSelector={selector}"],
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "does not match pattern" in result.stderr


def test_schema_refuses_gpu_tolerations() -> None:
    result = subprocess.run(
        [*_TEMPLATE, "--set-json", 'gpu.tolerations=[{"operator":"Exists"}]'],
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "tolerations" in result.stderr


def test_the_unschedulable_task_installation_selects_no_node_with_a_short_deadline() -> None:
    cluster = Path(__file__).resolve().parents[2] / "tests" / "cluster"
    output = subprocess.run(
        [
            *_TEMPLATE,
            "--values",
            str(cluster / "values-fixtures.yaml"),
            "--values",
            str(_CHART / "values-kind.yaml"),
            "--values",
            str(cluster / "values-unschedulable-task.yaml"),
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    objects = [item for item in yaml.safe_load_all(output) if item is not None]
    kubernetes = _server_config(objects, "other")["Kubernetes"]
    assert kubernetes["Timeout"] == {"duration": "30s"}
    assert kubernetes["NodeSelector"]["heartwood.platform/no-such-node"] == "true"
