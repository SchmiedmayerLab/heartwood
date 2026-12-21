# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Local checks of the cluster profile helpers of the cluster tests."""

from __future__ import annotations

import base64
import json
import time
from subprocess import CompletedProcess
from unittest.mock import Mock

import pytest
import test_job_service
from kube import Cluster, require_refusal, without_node_topology
from test_hosted_gateways import changed_annotation_values
from test_hosted_worker import synthetic_models
from test_job_service import GpuNodes, Researcher, other_selector
from test_local_model import _stopped_runtime_seconds, unreachable_runtime_seconds

_KIND = Cluster("kind-heartwood")
_GKE = Cluster("gke_project_zone_cluster", "gke")


def test_a_cluster_has_a_known_profile() -> None:
    assert _KIND.on_kind
    assert not _GKE.on_kind
    with pytest.raises(ValueError, match="unknown cluster profile"):
        Cluster("context", "aks")


def test_only_the_labels_of_a_binding_are_removed() -> None:
    labels = {
        "heartwood.platform/session": "s",
        "topology.kubernetes.io/region": "us-central1",
        "topology.kubernetes.io/zone": "us-central1-a",
    }
    assert without_node_topology(labels) == {"heartwood.platform/session": "s"}


_PLATFORM = "ValidatingAdmissionPolicy 'heartwood-session-services' denied request: no"
_EARLIER = "Use of external IPs is denied by admission control"


def test_the_platform_refusal_counts_on_every_cluster() -> None:
    for cluster in (_KIND, _GKE):
        require_refusal(cluster, _PLATFORM, "heartwood-session-services", cluster_refusal=_EARLIER)


def test_an_earlier_refusal_counts_only_on_clusters_other_than_kind() -> None:
    error = f'services "case" is forbidden: {_EARLIER}'
    require_refusal(_GKE, error, "heartwood-session-services", cluster_refusal=_EARLIER)
    with pytest.raises(AssertionError):
        require_refusal(_KIND, error, "heartwood-session-services", cluster_refusal=_EARLIER)
    # Without a named earlier layer, only the platform's refusal counts.
    with pytest.raises(AssertionError):
        require_refusal(_GKE, error, "heartwood-session-services")
    # Every part of the platform's message is required.
    with pytest.raises(AssertionError):
        require_refusal(_GKE, _PLATFORM, "heartwood-session-services", "another rule")


def test_a_configured_annotation_of_flags_gets_a_well_formed_other_value() -> None:
    assert changed_annotation_values('{"ingress":true}') == ["changed", '{"ingress": false}']
    assert changed_annotation_values("plain") == ["changed"]
    assert changed_annotation_values('{"exposed_ports":{"80":{}}}') == ["changed"]
    assert changed_annotation_values("{}") == ["changed"]


def test_a_stopped_runtime_takes_at_most_the_connect_bound_of_each_attempt() -> None:
    environment = {"HEARTWOOD_MODEL_CONNECT_TIMEOUT_SECONDS": "5"}
    settings = {"litellm_settings": {"request_timeout": 45}}
    assert unreachable_runtime_seconds(settings, environment) == 35
    configured = {"litellm_settings": {"request_timeout": 45, "num_retries": 0}}
    assert unreachable_runtime_seconds(configured, environment) == 25
    # A connect bound that does not end an attempt before the request timeout bounds nothing.
    with pytest.raises(AssertionError):
        unreachable_runtime_seconds(settings, {"HEARTWOOD_MODEL_CONNECT_TIMEOUT_SECONDS": "45"})


def test_a_stopped_runtime_has_the_same_limit_on_every_cluster() -> None:
    configuration = {"data": {"config.yaml": "litellm_settings:\n  request_timeout: 45\n"}}
    deployment = {
        "spec": {
            "template": {
                "spec": {
                    "containers": [
                        {
                            "name": "litellm",
                            "env": [
                                {"name": "HEARTWOOD_MODEL_CONNECT_TIMEOUT_SECONDS", "value": "5"},
                                {"name": "LITELLM_MASTER_KEY", "valueFrom": {}},
                            ],
                        }
                    ]
                }
            }
        }
    }
    for profile in ("kind", "gke"):
        cluster = Mock(spec=Cluster)
        cluster.on_kind = profile == "kind"
        cluster.kubectl.side_effect = [
            CompletedProcess([], 0, json.dumps(item), "") for item in (configuration, deployment)
        ]
        assert _stopped_runtime_seconds(cluster) == 35


def test_failure_cases_need_exactly_the_fixture_models() -> None:
    def configuration(*names: str) -> dict[str, object]:
        return {"inference": {"models": [{"name": name} for name in names]}}

    assert synthetic_models(configuration("synthetic-coder", "local-model"))
    assert not synthetic_models(configuration("synthetic-coder"))
    assert not synthetic_models(configuration("synthetic-coder", "local-model", "hosted"))


def test_other_selectors_differ_from_the_gpu_selector() -> None:
    kind = {"heartwood.platform/simulated-gpu": "true"}
    assert other_selector("gpu", kind) == kind
    assert other_selector("gpu-false", kind) == {"heartwood.platform/simulated-gpu": "false"}
    gke = {"cloud.google.com/gke-accelerator": "nvidia-l4", "cloud.google.com/gke-spot": "true"}
    for variant in ("gpu-and-host", "gpu-false", "host"):
        assert other_selector(variant, gke) != gke


def _node(labels: dict[str, str], gpus: str, taints: list[dict[str, str]]) -> str:
    return json.dumps(
        {
            "metadata": {"labels": labels},
            "status": {"allocatable": {"nvidia.com/gpu": gpus} if gpus else {}},
            "spec": {"taints": taints},
        }
    )


@pytest.mark.parametrize(
    ("labels", "gpus", "taints", "selected"),
    [
        ({"accelerator": "nvidia-l4", "zone": "a"}, "1", ["present"], True),
        ({"accelerator": "nvidia-l4"}, "", ["present"], False),
        ({"accelerator": "other"}, "1", ["present"], False),
        ({"accelerator": "nvidia-l4"}, "1", [], False),
        ({"accelerator": "nvidia-l4"}, "1", ["absent"], False),
    ],
)
def test_a_gpu_node_matches_the_selector_has_a_gpu_and_the_taint(
    labels: dict[str, str], gpus: str, taints: list[str], selected: bool
) -> None:
    cluster = Mock(spec=Cluster)
    node = _node(
        labels,
        gpus,
        [{"key": "nvidia.com/gpu", "value": value, "effect": "NoSchedule"} for value in taints],
    )
    cluster.kubectl.return_value = CompletedProcess([], 0, stdout=node, stderr="")
    nodes = GpuNodes(cluster, {"accelerator": "nvidia-l4"}, None, 900)
    assert nodes.selects("gpu-1") is selected
    assert cluster.kubectl.call_args.args == ("get", "node", "gpu-1", "--output=json")


def test_on_kind_only_the_simulated_node_is_a_gpu_node() -> None:
    nodes = GpuNodes(_KIND, {"heartwood.platform/simulated-gpu": "true"}, "heartwood-worker2", 300)
    assert nodes.selects("heartwood-worker2")
    assert not nodes.selects("heartwood-worker")


def _token(expiry: float, number: int = 0) -> str:
    claims = {"exp": expiry, "jti": number}
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode()
    return f"header.{payload.rstrip('=')}.signature"


def test_a_researcher_takes_a_new_token_before_the_current_one_expires(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    issued: list[str] = []

    def exchange(*_: object, **__: object) -> tuple[int, dict[str, str]]:
        issued.append(_token(time.time() + 300, len(issued)))
        return 200, {"access_token": issued[-1]}

    monkeypatch.setattr(test_job_service, "sign_in", lambda *_, **__: {"access_token": "a"})
    monkeypatch.setattr(test_job_service, "exchange", exchange)
    researcher = Researcher.__new__(Researcher)
    researcher.cluster, researcher.pod = _KIND, "probe"
    researcher._clients = {
        "other": {"client_id": "c", "client_secret": "s", "redirect_uri": "https://r"}
    }
    researcher._tokens = {}
    first = researcher.token("other")
    assert researcher.token("other") == first
    # A token within a minute of its expiry is replaced.
    researcher._tokens["other"] = _token(time.time() + 30)
    assert researcher.token("other") == issued[-1] != first
    assert len(issued) == 2
