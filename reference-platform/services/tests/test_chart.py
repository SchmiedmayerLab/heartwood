# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Checks of the rendered chart. They need the helm and openssl commands."""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import re
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from fakes import SYNTHETIC_PRICES
from heartwood_platform.control.__main__ import Settings
from heartwood_platform.control.keycloak import project_scope_representation

_CHART = Path(__file__).resolve().parents[2] / "chart" / "heartwood-platform"
_THEME = _CHART / "files" / "keycloak-theme"
_DIGEST = re.compile(r"^[a-z0-9][a-z0-9._/:-]*@sha256:[0-9a-f]{64}$")
_TEMPLATE = ["helm", "template", "heartwood-platform", str(_CHART)]
_TEMPLATE += ["--namespace", "heartwood-platform"]
# The platform services image has no default.
_SERVICES = "images.platformServices=registry.example.test/services@sha256:" + "0" * 64
_GATEWAY = "images.openshellGateway=registry.example.test/gateway@sha256:" + "1" * 64
_HOSTED = "images.hostedGateway=registry.example.test/hosted-gateway@sha256:" + "4" * 64
_WORKER = "control.worker.image=registry.example.test/worker@sha256:" + "5" * 64
_LITELLM = "images.litellm=registry.example.test/litellm@sha256:" + "8" * 64
# The model route, which has no default either.
_MODELS = (
    'inference.models=[{"name":"synthetic-coder","maxInputTokens":32768,"maxOutputTokens":4096,'
    '"litellmParams":{"model":"openai/synthetic-coder","api_base":"https://models.example.test/v1"}}]'
)
# The worker's interpreter, which has no default either.
_BINARIES = (
    "control.modelRoute.binaries="
    '["/opt/heartwood/python/cpython-3.12.15-linux-x86_64-gnu/bin/python3.12"]'
)
# The Gateway and console values, which have no default, before any other values file.
_STAND_INS = ["--values", str(Path(__file__).parent / "fixtures" / "chart-stand-ins.yaml")]
_IMAGES = ["--set", _SERVICES, "--set", _GATEWAY, "--set", _HOSTED, "--set", _WORKER]
_IMAGES += ["--set", _LITELLM]
_RUNTIME = "images.modelRuntime=registry.example.test/runtime@sha256:" + "6" * 64
_FUNNEL = "images.funnel=registry.example.test/funnel@sha256:" + "7" * 64
_IMAGES += ["--set-json", _MODELS, "--set-json", _BINARIES, "--set", _RUNTIME, "--set", _FUNNEL]
# Without a cluster, Helm cannot read the API server addresses.
_API_SERVER = ["--set-json", 'sessions.apiServer=[{"cidr":"10.96.0.1/32","port":443}]']
_IMAGES += _API_SERVER + _STAND_INS
_BASE = [*_TEMPLATE, *_STAND_INS]
_TEMPLATE += _IMAGES
# The brute-force settings of a new realm, with Keycloak 26.8's field names.
_BRUTE_FORCE = {
    "bruteForceProtected": True,
    "permanentLockout": False,
    "maxTemporaryLockouts": 0,
    "bruteForceStrategy": "MULTIPLE",
    "failureFactor": 5,
    "waitIncrementSeconds": 60,
    "maxFailureWaitSeconds": 900,
    "maxDeltaTimeSeconds": 43200,
    "quickLoginCheckMilliSeconds": 1000,
    "minimumQuickLoginWaitSeconds": 60,
}
_FIXED_ROLES = {
    "heartwood-openshell-sandbox",
    "heartwood-openshell-peer",
    "heartwood-openshell-certgen",
    "heartwood-openshell-node-reader",
    "heartwood-session-gateway",
    "heartwood-session-control",
}


def _render(values: str) -> list[dict[str, Any]]:
    output = subprocess.run(
        [*_TEMPLATE, "--values", str(_CHART / values)],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return [item for item in yaml.safe_load_all(output) if item is not None]


@pytest.fixture(scope="module", params=["values-kind.yaml", "values-gke.yaml"])
def objects(request: pytest.FixtureRequest) -> list[dict[str, Any]]:
    return _render(request.param)


def _named(
    objects: list[dict[str, Any]], kind: str, name: str, namespace: str | None = None
) -> dict[str, Any]:
    (found,) = [
        item
        for item in objects
        if item["kind"] == kind
        and item["metadata"]["name"] == name
        and (namespace is None or item["metadata"].get("namespace") == namespace)
    ]
    return found


def _jobs_namespaces(objects: list[dict[str, Any]]) -> list[str]:
    return [
        item["metadata"]["name"]
        for item in objects
        if item["kind"] == "Namespace" and item["metadata"]["name"].startswith("hw-jobs-")
    ]


def _pod_specs(objects: list[dict[str, Any]]) -> Iterator[tuple[str, dict[str, Any]]]:
    for item in objects:
        if item["kind"] in {"Deployment", "StatefulSet", "Job"}:
            yield item["metadata"]["name"], item["spec"]["template"]["spec"]


@pytest.mark.parametrize("values", ["values-kind.yaml", "values-gke.yaml", None])
def test_the_chart_renders_no_hub_proxy_or_culler(values: str | None) -> None:
    extra = [] if values is None else ["--values", str(_CHART / values)]
    output = subprocess.run(
        [*_TEMPLATE, *extra],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    # Generated keys and certificates are random text, which may hold any word.
    text = re.sub(r"(?m)^(\s*[\w.-]+: )[A-Za-z0-9+/=]{16,}$", r"\1", output)
    text = re.sub(r"-----BEGIN [A-Z ]+-----[^-]*-----END [A-Z ]+-----", "", text).lower()
    for word in ("jupyterhub", "heartwood-hub", "proxy-public", "configurable-http-proxy", "cull"):
        assert word not in text, word
    names = [item["metadata"]["name"] for item in yaml.safe_load_all(output) if item is not None]
    assert [name for name in names if re.search(r"(^|-)(hub|proxy|culler)(-|$)", name)] == []


@pytest.mark.parametrize("values", ["values-kind.yaml", "values-gke.yaml"])
def test_chart_passes_lint(values: str) -> None:
    subprocess.run(
        ["helm", "lint", str(_CHART), "--strict", *_IMAGES, "--values", str(_CHART / values)],
        check=True,
        capture_output=True,
    )


def test_every_image_is_pinned_by_digest(objects: list[dict[str, Any]]) -> None:
    images = [
        container["image"]
        for _, spec in _pod_specs(objects)
        for container in spec["containers"] + spec.get("initContainers", [])
    ]
    assert images
    assert [image for image in images if not _DIGEST.fullmatch(image)] == []


def test_schema_rejects_an_image_without_a_digest() -> None:
    result = subprocess.run(
        [*_TEMPLATE, "--set", "images.keycloak=keycloak:26.8.2"],
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "/images/keycloak" in result.stderr


def test_pods_meet_the_restricted_pod_security_standard(objects: list[dict[str, Any]]) -> None:
    for name, spec in _pod_specs(objects):
        # The control and data services and the Funnel servers use their ServiceAccount
        # tokens.
        tokens = {"heartwood-control", "heartwood-data", "funnel-server"}
        assert spec["automountServiceAccountToken"] is (name in tokens), name
        assert spec["securityContext"]["runAsNonRoot"] is True, name
        assert spec["securityContext"]["seccompProfile"] == {"type": "RuntimeDefault"}, name
        for container in spec["containers"] + spec.get("initContainers", []):
            context = container["securityContext"]
            assert context["allowPrivilegeEscalation"] is False, name
            assert context["capabilities"] == {"drop": ["ALL"]}, name


def test_every_platform_namespace_denies_ingress_by_default(
    objects: list[dict[str, Any]],
) -> None:
    denied = {
        item["metadata"]["namespace"]
        for item in objects
        if item["kind"] == "NetworkPolicy"
        and item["spec"] == {"podSelector": {}, "policyTypes": ["Ingress"]}
    }
    assert denied == {"heartwood-platform", "heartwood-sessions"}


def test_fixed_cluster_roles_grant_no_role_management(objects: list[dict[str, Any]]) -> None:
    roles = [item for item in objects if item["kind"] in {"ClusterRole", "Role"}]
    assert {role["metadata"]["name"] for role in roles} == _FIXED_ROLES | {
        "heartwood-control",
        "heartwood-control-operator-records",
        "heartwood-data",
    } | ({"funnel-server", "funnel-worker"} if _jobs_namespaces(objects) else set())
    for role in roles:
        for rule in role["rules"]:
            assert "*" not in rule["verbs"] + rule["resources"] + rule["apiGroups"]
            assert "escalate" not in rule["verbs"]
            assert not {"roles", "clusterroles"} & set(rule["resources"]) or rule["verbs"] == [
                "bind"
            ]


def test_control_service_binds_only_the_fixed_cluster_roles(
    objects: list[dict[str, Any]],
) -> None:
    rules = _named(objects, "ClusterRole", "heartwood-control")["rules"]
    (bind,) = [rule for rule in rules if "bind" in rule["verbs"]]
    assert set(bind["resourceNames"]) == _FIXED_ROLES
    for rule in rules:
        if rule["resources"] == ["clusterrolebindings"]:
            assert rule["resourceNames"] == ["heartwood-openshell-node-reader"]
    binding = _named(objects, "ClusterRoleBinding", "heartwood-openshell-node-reader")
    assert "subjects" not in binding


def test_control_service_reads_the_update_hold_and_the_restore_record_only(
    objects: list[dict[str, Any]],
) -> None:
    role = _named(objects, "Role", "heartwood-control-operator-records")
    assert role["metadata"]["namespace"] == "heartwood-platform"
    assert role["rules"] == [
        {
            "apiGroups": [""],
            "resources": ["configmaps"],
            "resourceNames": ["heartwood-update-hold", "heartwood-restore"],
            "verbs": ["get"],
        }
    ]
    binding = _named(objects, "RoleBinding", "heartwood-control-operator-records")
    assert binding["roleRef"]["name"] == "heartwood-control-operator-records"
    assert binding["subjects"] == [
        {"kind": "ServiceAccount", "name": "heartwood-control", "namespace": "heartwood-platform"}
    ]
    # No other rule of the service names ConfigMaps.
    for kind, name in (("ClusterRole", "heartwood-control"), ("Role", "heartwood-control")):
        for rule in _named(objects, kind, name)["rules"]:
            assert "configmaps" not in rule["resources"]


def test_openshell_sandbox_role_creates_and_reads_config_maps_only(
    objects: list[dict[str, Any]],
) -> None:
    rules = _named(objects, "ClusterRole", "heartwood-openshell-sandbox")["rules"]
    (rule,) = [rule for rule in rules if "configmaps" in rule["resources"]]
    assert rule == {"apiGroups": [""], "resources": ["configmaps"], "verbs": ["get", "create"]}


def test_session_gateway_role_grants_what_the_worker_adapter_uses(
    objects: list[dict[str, Any]],
) -> None:
    # The adapter reads objects one request at a time and deletes without waiting, so it
    # never watches.
    rules = _named(objects, "ClusterRole", "heartwood-session-gateway")["rules"]
    assert rules == [
        {
            "apiGroups": [""],
            "resources": ["pods", "persistentvolumeclaims"],
            "verbs": ["create", "delete", "get", "list"],
        },
        {"apiGroups": [""], "resources": ["pods/exec"], "verbs": ["create"]},
        {
            "apiGroups": ["networking.k8s.io"],
            "resources": ["networkpolicies"],
            "verbs": ["get", "list"],
        },
        {"apiGroups": ["agents.x-k8s.io"], "resources": ["sandboxes"], "verbs": ["get", "list"]},
        {"apiGroups": [""], "resources": ["namespaces"], "verbs": ["get"]},
    ]


def test_control_service_reads_the_platform_ca_certificate(objects: list[dict[str, Any]]) -> None:
    configuration = json.loads(
        _named(objects, "ConfigMap", "heartwood-control")["data"]["configuration.json"]
    )
    path = Path(configuration["sessions"]["platform_ca_file"])
    spec = _named(objects, "StatefulSet", "heartwood-control")["spec"]["template"]["spec"]
    (volume,) = [
        item for item in spec["volumes"] if item.get("configMap", {}).get("name") == "platform-ca"
    ]
    (mount,) = [
        item for item in spec["containers"][0]["volumeMounts"] if item["name"] == volume["name"]
    ]

    assert volume["configMap"]["items"] == [{"key": "ca.crt", "path": path.name}]
    assert Path(mount["mountPath"]) == path.parent
    assert mount["readOnly"] is True
    assert "ca.crt" in _named(objects, "ConfigMap", "platform-ca", "heartwood-platform")["data"]


def test_control_service_reads_the_generated_actor_key(objects: list[dict[str, Any]]) -> None:
    configuration = json.loads(
        _named(objects, "ConfigMap", "heartwood-control")["data"]["configuration.json"]
    )
    path = Path(configuration["sessions"]["actor_key_file"])
    secret = _named(objects, "Secret", "heartwood-actor-key")
    spec = _named(objects, "StatefulSet", "heartwood-control")["spec"]["template"]["spec"]
    (volume,) = [
        item
        for item in spec["volumes"]
        if item.get("secret", {}).get("secretName") == "heartwood-actor-key"
    ]
    (mount,) = [
        item for item in spec["containers"][0]["volumeMounts"] if item["name"] == volume["name"]
    ]

    assert len(base64.b64decode(secret["data"][path.name])) >= 32
    assert Path(mount["mountPath"]) == path.parent
    assert mount["readOnly"] is True
    # Only the control service mounts the key; gateways receive it in their own Secret.
    assert [
        document["metadata"]["name"]
        for document in objects
        if "heartwood-actor-key" in json.dumps(document.get("spec", {}))
    ] == ["heartwood-control"]


def test_researchers_are_named_by_identifier_under_a_kept_key(
    objects: list[dict[str, Any]],
) -> None:
    configuration = json.loads(
        _named(objects, "ConfigMap", "heartwood-control")["data"]["configuration.json"]
    )
    secret = _named(objects, "Secret", "heartwood-researcher-ids")

    assert len(base64.b64decode(secret["data"]["key"])) >= 32
    assert secret["metadata"]["annotations"]["helm.sh/resource-policy"] == "keep"
    for document in ("heartwood-actor-key", "heartwood-researcher-ids"):
        annotations = _named(objects, "Secret", document)["metadata"]["annotations"]
        assert annotations["helm.sh/resource-policy"] == "keep"
    # Only the control service mounts the key; the gateways never receive it.
    assert [
        document["metadata"]["name"]
        for document in objects
        if "heartwood-researcher-ids" in json.dumps(document.get("spec", {}))
    ] == ["heartwood-control"]
    spec = _named(objects, "StatefulSet", "heartwood-control")["spec"]["template"]["spec"]
    (volume,) = [
        item
        for item in spec["volumes"]
        if item.get("secret", {}).get("secretName") == "heartwood-researcher-ids"
    ]
    (mount,) = [
        item for item in spec["containers"][0]["volumeMounts"] if item["name"] == volume["name"]
    ]
    assert Path(configuration["researcher_id_key_file"]).parent == Path(mount["mountPath"])


@pytest.mark.parametrize(
    "name",
    [
        "heartwood-control-scope",
        "heartwood-staging-shape",
        "heartwood-staging-names",
        "heartwood-session-services",
    ],
)
def test_admission_policies_fail_closed_and_deny(objects: list[dict[str, Any]], name: str) -> None:
    assert _named(objects, "ValidatingAdmissionPolicy", name)["spec"]["failurePolicy"] == "Fail"
    binding = _named(objects, "ValidatingAdmissionPolicyBinding", name)
    assert binding["spec"] == {"policyName": name, "validationActions": ["Deny"]}


@pytest.mark.parametrize(
    ("images", "listed"),
    [
        ([], "[]"),
        (
            ["registry.example.test/worker@sha256:" + "3" * 64],
            '["registry.example.test/worker@sha256:' + "3" * 64 + '"]',
        ),
        (
            [
                "registry.example.test/worker@sha256:" + "3" * 64,
                "registry.example.test/worker@sha256:" + "4" * 64,
            ],
            '["registry.example.test/worker@sha256:'
            + "3" * 64
            + '","registry.example.test/worker@sha256:'
            + "4" * 64
            + '"]',
        ),
    ],
)
def test_staging_pods_run_only_the_listed_images(images: list[str], listed: str) -> None:
    result = subprocess.run(
        [*_TEMPLATE, "--set-json", f"sessions.stagingImages={json.dumps(images)}"],
        capture_output=True,
        text=True,
        check=True,
    )
    objects = [item for item in yaml.safe_load_all(result.stdout) if item is not None]
    policy = _named(objects, "ValidatingAdmissionPolicy", "heartwood-staging-shape")
    (rule,) = [
        item["expression"]
        for item in policy["spec"]["validations"]
        if item["message"] == "a staging pod runs only a staging image"
    ]
    assert rule == f"!variables.pod || variables.containers.all(c, c.image in {listed})"


@pytest.mark.parametrize("image", ["registry.example.test/worker:latest", ""])
def test_staging_images_are_pinned_by_digest(image: str) -> None:
    result = subprocess.run(
        [*_TEMPLATE, "--set-json", f"sessions.stagingImages={json.dumps([image])}"],
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "/sessions/stagingImages/0" in result.stderr


def test_credentials_are_generated_for_each_installation() -> None:
    def secrets(objects: list[dict[str, Any]]) -> dict[str, str]:
        return {
            f"{item['metadata']['name']}/{key}": value
            for item in objects
            if item["kind"] == "Secret"
            for key, value in item["data"].items()
            if key not in {"username", "access-key"} and not key.endswith("-access-key")
        }

    first, second = secrets(_render("values-kind.yaml")), secrets(_render("values-kind.yaml"))
    assert len(first) >= 6
    configuration = _named(_render("values-kind.yaml"), "ConfigMap", "heartwood-control")
    assert not set(first.values()) & set(configuration["data"]["configuration.json"].split('"'))
    assert [key for key in first if first[key] == second[key]] == []


def test_realm_import_holds_scopes_and_no_credential(objects: list[dict[str, Any]]) -> None:
    config = _named(objects, "ConfigMap", "keycloak-realm")
    realm = json.loads(config["data"]["heartwood-realm.json"])
    scopes = {scope["name"] for scope in realm["clientScopes"]}
    assert {"basic", "kc-admin-api", "svc-control", "svc-data", "svc-jobs"} <= scopes
    clients = {client["clientId"]: client for client in realm["clients"]}
    assert clients["heartwood-control"]["secret"] == "${HEARTWOOD_CONTROL_CLIENT_SECRET}"
    assert clients["heartwood-control"]["optionalClientScopes"] == ["kc-admin-api"]
    # The control service creates the scope of a project added later in the same form.
    project_scopes = [
        scope for scope in realm["clientScopes"] if scope["name"].startswith("project-")
    ]
    for scope in project_scopes:
        assert scope == project_scope_representation(scope["name"].removeprefix("project-"))
        assert scope["name"] in clients["heartwood-cli"]["optionalClientScopes"]
    # Keycloak lets the control service, which lacks manage-realm, write only the
    # protocol mapper types that the realm allows client administrators.
    allowed = realm["attributes"]["allowedProtocolMapperTypesForClientAdministrators"]
    assert set(allowed.split(",")) == {
        mapper["protocolMapper"]
        for mapper in project_scope_representation("added")["protocolMappers"]
    }
    account, *researchers = realm["users"]
    assert account["clientRoles"] == {"realm-management": ["manage-clients"]}
    # Each password is a reference to the environment of Keycloak, never a value.
    assert [user["credentials"] for user in researchers] == [
        [
            {
                "type": "password",
                "temporary": False,
                "value": f"${{HEARTWOOD_RESEARCHER_PASSWORD_{index}}}",
            }
        ]
        for index in range(len(researchers))
    ]
    assert all("clientRoles" not in user and "realmRoles" not in user for user in researchers)
    passwords = _named(objects, "Secret", "keycloak-researchers")["data"] or {}
    assert set(passwords) == {user["username"] for user in researchers}
    environment = {
        variable["name"]: variable["valueFrom"]["secretKeyRef"]
        for variable in _named(objects, "Deployment", "keycloak")["spec"]["template"]["spec"][
            "containers"
        ][0]["env"]
        if variable["name"].startswith("HEARTWOOD_RESEARCHER_PASSWORD_")
    }
    assert environment == {
        f"HEARTWOOD_RESEARCHER_PASSWORD_{index}": {
            "name": "keycloak-researchers",
            "key": user["username"],
        }
        for index, user in enumerate(researchers)
    }
    projects = {scope for scope in scopes if scope.startswith("project-")}
    assert set(clients["heartwood-cli"]["optionalClientScopes"]) == projects | {"svc-console"}
    # The consent page shows the console scope with its text.
    (console_scope,) = [scope for scope in realm["clientScopes"] if scope["name"] == "svc-console"]
    assert console_scope["attributes"] == {
        "include.in.token.scope": "true",
        "display.on.consent.screen": "true",
        "consent.screen.text": "Act as you in the Heartwood console",
    }
    assert [
        mapper["config"]["included.client.audience"] for mapper in console_scope["protocolMappers"]
    ] == ["heartwood-console"]
    # A command line token names only the audiences of its scopes, such as one project's
    # client, and no client of the default roles, which every gateway would refuse.
    assert clients["heartwood-cli"]["fullScopeAllowed"] is False


def _theme_files(directory: Path) -> dict[str, str]:
    return {
        path.relative_to(directory).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(directory.rglob("*"))
        if path.is_file()
    }


def test_keycloak_shows_the_heartwood_themes_of_the_chart(objects: list[dict[str, Any]]) -> None:
    realm = json.loads(
        _named(objects, "ConfigMap", "keycloak-realm")["data"]["heartwood-realm.json"]
    )
    assert realm["loginTheme"] == "heartwood"
    assert realm["emailTheme"] == "heartwood"
    # Every file of the themes reaches Keycloak at its path in the theme directory.
    data = _named(objects, "ConfigMap", "keycloak-theme")["data"]
    pod = _named(objects, "Deployment", "keycloak")["spec"]["template"]["spec"]
    (volume,) = [volume for volume in pod["volumes"] if volume["name"] == "theme"]
    mounted = {item["path"]: data[item["key"]] for item in volume["configMap"]["items"]}
    files = _theme_files(_THEME)
    assert {"login/theme.properties", "email/theme.properties"} <= set(files)
    assert mounted == {path: content.rstrip("\n") for path, content in files.items()}
    # A ConfigMap holds at most 1 MiB.
    assert sum(len(content.encode()) for content in data.values()) < 1024 * 1024
    (container,) = pod["containers"]
    (mount,) = [mount for mount in container["volumeMounts"] if mount["name"] == "theme"]
    assert mount == {
        "name": "theme",
        "mountPath": "/opt/keycloak/themes/heartwood",
        "readOnly": True,
    }
    # Keycloak runs in production mode, which caches themes and templates; no setting
    # turns that off.
    assert container["args"][0] == "start"
    assert not [
        variable for variable in container["env"] if variable["name"].startswith("KC_SPI_THEME")
    ]


def test_the_login_theme_names_its_files_by_their_content() -> None:
    # Keycloak lets browsers keep a theme file for 30 days under a path that changes only
    # with its version, so a changed stylesheet or script needs a new file name.
    login = _THEME / "login"
    lines = (login / "theme.properties").read_text().splitlines()
    pairs = [line.partition("=") for line in lines if line and not line.startswith("#")]
    properties = {key.strip(): value.strip() for key, _, value in pairs}
    for key, directory in (("styles", "css"), ("scripts", "js")):
        (name,) = properties[key].split()
        content = (login / "resources" / name).read_bytes()
        stem = name.removeprefix(f"{directory}/").rsplit(".", 1)[0]
        assert stem == f"theme-{hashlib.sha256(content).hexdigest()[:12]}"
        assert sorted(path.name for path in (login / "resources" / directory).iterdir()) == [
            name.removeprefix(f"{directory}/")
        ]


def test_a_changed_theme_restarts_keycloak(tmp_path: Path) -> None:
    # Keycloak caches the theme's templates until it restarts.
    chart = tmp_path / "heartwood-platform"
    shutil.copytree(_CHART, chart)
    # The email theme has a file of the same name, which must not hide the change.
    template = chart / "files" / "keycloak-theme" / "login" / "template.ftl"
    template.write_text(template.read_text() + "<#-- changed -->\n")

    def checksum(path: Path) -> str:
        command = [path.as_posix() if part == str(_CHART) else part for part in _TEMPLATE]
        output = subprocess.run(
            [*command, "--values", str(path / "values-kind.yaml")],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        objects = [item for item in yaml.safe_load_all(output) if item is not None]
        workload = _named(objects, "Deployment", "keycloak")["spec"]["template"]
        annotation: str = workload["metadata"]["annotations"]["checksum/theme"]
        return annotation

    unchanged = checksum(_CHART)
    # An upgrade without a change of the theme leaves Keycloak running.
    assert checksum(_CHART) == unchanged
    assert checksum(chart) != unchanged


def test_the_realm_locks_out_guessing_and_grants_no_password_tokens(
    objects: list[dict[str, Any]],
) -> None:
    config = _named(objects, "ConfigMap", "keycloak-realm")
    realm = json.loads(config["data"]["heartwood-realm.json"])
    # A temporary lockout after five failures, growing to at most fifteen minutes.
    assert {key: realm[key] for key in _BRUTE_FORCE} == _BRUTE_FORCE
    # No client of the realm accepts the password grant; admin-cli is listed so that
    # Keycloak does not create it with the grant.
    clients = {client["clientId"]: client for client in realm["clients"]}
    assert all(client.get("directAccessGrantsEnabled") is not True for client in clients.values())
    admin_cli = clients["admin-cli"]
    assert admin_cli["directAccessGrantsEnabled"] is False
    assert (admin_cli["publicClient"], admin_cli["standardFlowEnabled"]) == (True, False)
    # The other built-in clients are left to Keycloak, which creates them without the grant.
    assert not {
        "account",
        "account-console",
        "broker",
        "realm-management",
        "security-admin-console",
    } & set(clients)


def test_synthetic_researchers_keep_the_subjects_of_the_registry() -> None:
    objects = _render("values-kind.yaml")
    realm = json.loads(
        _named(objects, "ConfigMap", "keycloak-realm")["data"]["heartwood-realm.json"]
    )
    subjects = {user["id"] for user in realm["users"] if "id" in user}
    configuration = json.loads(
        _named(objects, "ConfigMap", "heartwood-control")["data"]["configuration.json"]
    )
    members = {member for project in configuration["projects"] for member in project["members"]}
    # The fourth researcher is a member of no project.
    assert subjects - members == {"6d1f7c0a-51a4-4d0b-9c1e-0c5a6e2f0004"}
    assert members < subjects
    assert configuration["registry_mode"] == "managed"
    assert configuration["administrators"] == ["6d1f7c0a-51a4-4d0b-9c1e-0c5a6e2f0001"]
    assert configuration["console"]["client_id"] == "heartwood-console"


@pytest.mark.parametrize(
    ("values", "host"),
    [
        ("values-kind.yaml", "console.sessions.heartwood.test"),
        ("values-gke.yaml", "console.sessions.example.test"),
    ],
)
def test_the_console_client_is_confidential_and_exchanges_for_the_control_service(
    values: str, host: str
) -> None:
    objects = _render(values)
    realm = json.loads(
        _named(objects, "ConfigMap", "keycloak-realm")["data"]["heartwood-realm.json"]
    )
    (console,) = [
        client for client in realm["clients"] if client["clientId"] == "heartwood-console"
    ]
    assert console["publicClient"] is False
    assert console["secret"] == "${HEARTWOOD_CONSOLE_CLIENT_SECRET}"
    assert console["directAccessGrantsEnabled"] is False
    assert console["serviceAccountsEnabled"] is False
    assert console["attributes"] == {
        "standard.token.exchange.enabled": "true",
        "post.logout.redirect.uris": f"https://{host}/",
        "pkce.code.challenge.method": "S256",
    }
    assert console["optionalClientScopes"] == ["svc-control"]
    assert console["redirectUris"] == [f"https://{host}/oauth/callback"]
    # The control service writes the same addresses into an existing client at each start.
    configuration = json.loads(
        _named(objects, "ConfigMap", "heartwood-control")["data"]["configuration.json"]
    )
    assert configuration["console"] == {
        "client_id": "heartwood-console",
        "redirect_uri": f"https://{host}/oauth/callback",
        "post_logout_redirect_uri": f"https://{host}/",
    }
    environment = {
        variable["name"]: variable.get("valueFrom", {}).get("secretKeyRef")
        for variable in _named(objects, "Deployment", "keycloak")["spec"]["template"]["spec"][
            "containers"
        ][0]["env"]
    }
    assert environment["HEARTWOOD_CONSOLE_CLIENT_SECRET"] == {
        "name": "heartwood-console-keycloak",
        "key": "client-secret",
    }


def test_the_values_mode_and_project_owners_reach_the_control_service() -> None:
    output = subprocess.run(
        [
            *_TEMPLATE,
            "--values",
            str(_CHART / "values-kind.yaml"),
            "--set",
            "control.registryMode=values",
            "--set-json",
            'projects=[{"id":"demo","billingAttributionRef":"grant","policyRef":"policy",'
            '"members":["alice"],"owners":["bob"]}]',
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    objects = [item for item in yaml.safe_load_all(output) if item is not None]
    configuration = json.loads(
        _named(objects, "ConfigMap", "heartwood-control")["data"]["configuration.json"]
    )
    assert configuration["registry_mode"] == "values"
    (project,) = configuration["projects"]
    assert (project["members"], project["owners"]) == (["alice"], ["bob"])


def test_platform_ca_certificate_is_a_certificate_authority(
    objects: list[dict[str, Any]],
) -> None:
    secret = _named(objects, "Secret", "platform-ca")
    certificate = base64.b64decode(secret["data"]["tls.crt"])
    text = subprocess.run(
        ["openssl", "x509", "-noout", "-text"], input=certificate, check=True, capture_output=True
    ).stdout.decode()
    assert "CA:TRUE" in text
    assert "Certificate Sign" in text
    assert "X509v3 Subject Key Identifier" in text
    published = [
        item["data"]["ca.crt"]
        for item in objects
        if item["kind"] == "ConfigMap" and item["metadata"]["name"] == "platform-ca"
    ]
    # The release namespace, the sessions namespace and each project's jobs namespace hold
    # the certificate.
    assert len(published) == 2 + len(_jobs_namespaces(objects))
    for text in published:
        assert text.strip() == certificate.decode().strip()
        assert "PRIVATE KEY" not in text


def test_keycloak_serves_only_https_with_a_certificate_of_the_platform_ca(
    objects: list[dict[str, Any]], tmp_path: Path
) -> None:
    authority = tmp_path / "ca.crt"
    authority.write_bytes(
        base64.b64decode(_named(objects, "Secret", "platform-ca")["data"]["tls.crt"])
    )
    serving = tmp_path / "keycloak.crt"
    serving.write_bytes(
        base64.b64decode(_named(objects, "Secret", "keycloak-tls")["data"]["tls.crt"])
    )
    subprocess.run(
        ["openssl", "verify", "-CAfile", str(authority), str(serving)],
        check=True,
        capture_output=True,
    )
    text = subprocess.run(
        ["openssl", "x509", "-noout", "-ext", "subjectAltName", "-in", str(serving)],
        check=True,
        capture_output=True,
    ).stdout.decode()
    for name in ("keycloak", "keycloak.heartwood-platform.svc.cluster.local"):
        assert f"DNS:{name}," in f"{text.strip()},"
    container = _named(objects, "Deployment", "keycloak")["spec"]["template"]["spec"]["containers"][
        0
    ]
    variables = {variable["name"]: variable.get("value") for variable in container["env"]}
    assert variables["KC_HTTP_ENABLED"] == "false"
    assert variables["KC_HTTPS_CERTIFICATES_RELOAD_PERIOD"] == "1m"
    assert variables["KC_HTTPS_CERTIFICATE_FILE"] == "/opt/keycloak/conf/tls/tls.crt"
    assert variables["KC_HOSTNAME"].startswith("https://")
    assert [port["containerPort"] for port in container["ports"]] == [8443, 9000]
    for probe in ("startupProbe", "readinessProbe"):
        assert container[probe]["httpGet"]["scheme"] == "HTTPS"
    configuration = json.loads(
        _named(objects, "ConfigMap", "heartwood-control")["data"]["configuration.json"]
    )
    assert configuration["keycloak"]["url"] == "https://keycloak:8443"
    assert configuration["keycloak"]["issuer"].startswith("https://")


def test_control_service_serves_only_https_with_a_certificate_of_the_platform_ca(
    objects: list[dict[str, Any]], tmp_path: Path
) -> None:
    authority = tmp_path / "ca.crt"
    authority.write_bytes(
        base64.b64decode(_named(objects, "Secret", "platform-ca")["data"]["tls.crt"])
    )
    secret = _named(objects, "Secret", "heartwood-control-tls")
    assert secret["type"] == "kubernetes.io/tls"
    serving = tmp_path / "control.crt"
    serving.write_bytes(base64.b64decode(secret["data"]["tls.crt"]))
    subprocess.run(
        ["openssl", "verify", "-CAfile", str(authority), str(serving)],
        check=True,
        capture_output=True,
    )
    text = subprocess.run(
        ["openssl", "x509", "-noout", "-ext", "subjectAltName", "-in", str(serving)],
        check=True,
        capture_output=True,
    ).stdout.decode()
    for name in (
        "heartwood-control",
        "heartwood-control.heartwood-platform",
        "heartwood-control.heartwood-platform.svc",
        "heartwood-control.heartwood-platform.svc.cluster.local",
    ):
        assert f"DNS:{name}," in f"{text.strip()},"

    configuration = json.loads(
        _named(objects, "ConfigMap", "heartwood-control")["data"]["configuration.json"]
    )
    # One mounted CA file serves the trust in Keycloak and the copies for sessions.
    assert configuration["keycloak"]["ca_file"] == configuration["sessions"]["platform_ca_file"]
    spec = _named(objects, "StatefulSet", "heartwood-control")["spec"]["template"]["spec"]
    (volume,) = [item for item in spec["volumes"] if "secret" in item and item["name"] == "tls"]
    assert volume["secret"]["secretName"] == "heartwood-control-tls"
    (container,) = spec["containers"]
    (mount,) = [item for item in container["volumeMounts"] if item["name"] == "tls"]
    tls = configuration["tls"]
    assert {Path(tls["certificate_file"]).parent, Path(tls["key_file"]).parent} == {
        Path(mount["mountPath"])
    }
    assert [port["containerPort"] for port in container["ports"]] == [8443]
    assert container["readinessProbe"]["httpGet"]["scheme"] == "HTTPS"
    # A reload copies the key into the temporary directory, which stays in memory.
    (temporary,) = [item for item in spec["volumes"] if item["name"] == "tmp"]
    assert temporary["emptyDir"]["medium"] == "Memory"
    service = _named(objects, "Service", "heartwood-control")
    assert [port["port"] for port in service["spec"]["ports"]] == [8443]


def test_gke_values_set_only_cluster_specific_keys() -> None:
    values = yaml.safe_load((_CHART / "values-gke.yaml").read_text(encoding="utf-8"))
    assert set(values) <= {"storageClassName", "gpu", "sessions", "control"}
    assert set(values.get("sessions", {})) <= {"attemptStorageClass"}
    assert set(values.get("control", {})) <= {"gateways"}
    assert set(values.get("control", {}).get("gateways", {})) <= {"clusterServiceAnnotations"}


def test_release_must_use_the_platform_namespace() -> None:
    result = subprocess.run(
        ["helm", "template", "heartwood-platform", str(_CHART), "--namespace", "default"],
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "heartwood-platform" in result.stderr


@pytest.mark.parametrize("namespace", ["heartwood-platform", "hw-s-demo"])
def test_sessions_namespace_is_neither_the_platform_nor_a_session_namespace(namespace: str) -> None:
    result = subprocess.run(
        [*_TEMPLATE, "--set", f"sessions.namespace={namespace}"], capture_output=True, text=True
    )
    assert result.returncode != 0
    assert "/sessions/namespace" in result.stderr


@pytest.mark.parametrize(
    ("given", "missing"),
    [(_GATEWAY, "/images/platformServices"), (_SERVICES, "/images/openshellGateway")],
)
def test_installation_needs_the_images_without_a_default(given: str, missing: str) -> None:
    result = subprocess.run([*_BASE, *_API_SERVER, "--set", given], capture_output=True, text=True)
    assert result.returncode != 0
    assert missing in result.stderr


@pytest.mark.parametrize(
    ("repository", "accepted"),
    [
        ("", True),
        ("kind-registry:5000/openshell", True),
        ("registry.example.test/mirror/openshell", True),
        ("registry.example.test/openshell/", False),
        ("registry.example.test/openshell:0.1.9", False),
        ("registry.example.test/openshell@sha256:" + "2" * 64, False),
    ],
)
def test_sandbox_image_repository_is_passed_to_the_control_service(
    repository: str, accepted: bool
) -> None:
    result = subprocess.run(
        [*_TEMPLATE, "--set", f"images.openshellRepository={repository}"],
        capture_output=True,
        text=True,
    )
    if not accepted:
        assert result.returncode != 0
        assert "/images/openshellRepository" in result.stderr
        return
    assert result.returncode == 0, result.stderr
    objects = [item for item in yaml.safe_load_all(result.stdout) if item is not None]
    config = _named(objects, "ConfigMap", "heartwood-control")
    sessions = json.loads(config["data"]["configuration.json"])["sessions"]
    assert sessions["openshell_repository"] == repository


@pytest.mark.parametrize(
    ("values", "seconds", "recent"), [("values-gke.yaml", 30, 900), ("values-kind.yaml", 5, 60)]
)
def test_hosted_gateways_check_sign_ins_at_the_chart_interval(
    values: str, seconds: int, recent: int
) -> None:
    config = _named(_render(values), "ConfigMap", "heartwood-control")
    configuration = json.loads(config["data"]["configuration.json"])
    assert configuration["hosted"]["session_check_seconds"] == seconds
    assert configuration["recent_sign_in_seconds"] == recent


def test_control_service_configuration_holds_the_registry(objects: list[dict[str, Any]]) -> None:
    config = _named(objects, "ConfigMap", "heartwood-control")
    configuration = json.loads(config["data"]["configuration.json"])
    assert configuration["audience"] == "heartwood-control"
    assert configuration["keycloak"]["issuer"].endswith("/realms/heartwood")
    assert "service_callers" not in configuration
    assert "redirect_uri_template" not in configuration
    sessions = configuration["sessions"]
    assert sessions["openshell_gateway_image"].startswith("registry.example.test/gateway@sha256:")
    assert sessions["control_namespace"] == "heartwood-platform"
    assert sessions["gateway_namespace"] == "heartwood-sessions"
    assert sessions["quota"]["pods"] == "20"
    rendered = _named(objects, "ConfigMap", "heartwood-control-openshell")
    committed = (_CHART / "files" / "openshell-session.json").read_text(encoding="utf-8")
    assert json.loads(rendered["data"]["openshell-session.json"]) == json.loads(committed)
    ingress = _named(objects, "NetworkPolicy", "heartwood-control")["spec"]["ingress"]
    assert ingress == [
        {
            "from": [
                {
                    "namespaceSelector": {
                        "matchLabels": {"kubernetes.io/metadata.name": "heartwood-sessions"}
                    }
                },
                *(
                    {
                        "podSelector": {
                            "matchLabels": {
                                "app.kubernetes.io/name": "heartwood-platform",
                                "app.kubernetes.io/instance": "heartwood-platform",
                                "app.kubernetes.io/component": component,
                            }
                        }
                    }
                    for component in ("jobs", "console")
                ),
            ],
            "ports": [{"protocol": "TCP", "port": 8443}],
        }
    ]


def test_installation_needs_the_api_server_addresses() -> None:
    command = [*_BASE, "--set", _SERVICES, "--set", _GATEWAY, "--set", _HOSTED, "--set", _WORKER]
    command += ["--set-json", _MODELS, "--set-json", _BINARIES, "--set", _FUNNEL, "--set", _LITELLM]
    result = subprocess.run(command, capture_output=True, text=True)
    assert result.returncode != 0
    assert "sessions.apiServer is empty" in result.stderr


def test_the_model_route_needs_the_programs_of_the_worker_image() -> None:
    command = [*_BASE, "--set", _SERVICES, "--set", _GATEWAY, "--set", _HOSTED, "--set", _WORKER]
    command += ["--set-json", _MODELS, "--set", _RUNTIME, "--set", _FUNNEL, "--set", _LITELLM]
    command += _API_SERVER
    result = subprocess.run(command, capture_output=True, text=True)
    assert result.returncode != 0
    assert "control.modelRoute.binaries must name the programs of control.worker.image" in (
        result.stderr
    )
    # The kind values name the program of their stand-in worker image, which is refused
    # with any other worker image.
    command += ["--values", str(_CHART / "values-kind.yaml")]
    result = subprocess.run(command, capture_output=True, text=True)
    assert result.returncode != 0
    assert "names /agnhost, the program of the stand-in worker image" in result.stderr
    stand_in = [*_BASE, "--set", _SERVICES, "--set", _GATEWAY, "--set", _HOSTED]
    stand_in += ["--set-json", _MODELS, "--set", _RUNTIME, "--set", _FUNNEL, "--set", _LITELLM]
    stand_in += _API_SERVER
    stand_in += ["--values", str(_CHART / "values-kind.yaml")]
    assert subprocess.run(stand_in, capture_output=True, text=True).returncode == 0


def test_control_service_configuration_holds_the_synthetic_prices(
    objects: list[dict[str, Any]],
) -> None:
    config = _named(objects, "ConfigMap", "heartwood-control")
    configuration = json.loads(config["data"]["configuration.json"])

    settings = Settings.model_validate_json(config["data"]["configuration.json"])
    # The tests price with the chart's synthetic prices.
    assert configuration["synthetic_prices"] == SYNTHETIC_PRICES
    assert settings.synthetic_prices.denomination.unit == "USD"


@pytest.mark.parametrize(
    ("value", "path"),
    [
        ("syntheticPrices.skuPrices[0].UnitPrice=0.5", "/syntheticPrices/skuPrices/0/UnitPrice"),
        ('syntheticPrices.skuPrices[0].UnitPrice="-1"', "/syntheticPrices/skuPrices/0/UnitPrice"),
        ('syntheticPrices.skuPrices[0].PricingQuantity="1"', "'PricingQuantity' not allowed"),
        (
            'syntheticPrices.skuPrices[0].SkuPriceEffectiveStart="2026-13-45T00:00:00Z"',
            "/syntheticPrices/skuPrices/0/SkuPriceEffectiveStart",
        ),
        (
            'syntheticPrices.runtimeProfiles[0].kind="job"',
            "/syntheticPrices/runtimeProfiles/0/kind",
        ),
    ],
)
def test_schema_rejects_inconsistent_synthetic_prices(value: str, path: str) -> None:
    result = subprocess.run([*_TEMPLATE, "--set-json", value], capture_output=True, text=True)
    assert result.returncode != 0
    assert path in result.stderr


def test_the_operator_account_may_only_rotate_client_secrets(
    objects: list[dict[str, Any]],
) -> None:
    account = _named(objects, "ServiceAccount", "heartwood-operator")
    assert account["automountServiceAccountToken"] is False
    bound = [
        subject
        for item in objects
        if item["kind"] in {"RoleBinding", "ClusterRoleBinding"}
        for subject in item.get("subjects", [])
    ]
    assert not [subject for subject in bound if subject["name"] == "heartwood-operator"]
    configuration = json.loads(
        _named(objects, "ConfigMap", "heartwood-control")["data"]["configuration.json"]
    )
    operator = "system:serviceaccount:heartwood-platform:heartwood-operator"
    assert configuration["operator_callers"] == [operator]


def test_staging_names_are_left_to_the_gateway_accounts_of_the_sessions_namespace(
    objects: list[dict[str, Any]],
) -> None:
    policy = _named(objects, "ValidatingAdmissionPolicy", "heartwood-staging-names")["spec"]
    selector = policy["matchConstraints"]["namespaceSelector"]
    assert selector == {
        "matchExpressions": [{"key": "heartwood.platform/session", "operator": "Exists"}]
    }
    assert policy["matchConstraints"]["resourceRules"] == [
        {"apiGroups": [""], "apiVersions": ["*"], "operations": ["CREATE"], "resources": ["pods"]},
        {
            "apiGroups": ["agents.x-k8s.io"],
            "apiVersions": ["*"],
            "operations": ["CREATE"],
            "resources": ["sandboxes"],
        },
    ]
    assert [condition["name"] for condition in policy["matchConditions"]] == [
        "service-account",
        "staging-name",
    ]
    (rule,) = policy["validations"]
    assert rule["expression"] == (
        "request.userInfo.username.startsWith('system:serviceaccount:heartwood-sessions:hw-gw-')"
    )


@pytest.mark.parametrize(
    ("member", "accepted"),
    [
        ("auth0|64ab12cd34ef56ab78cd90ef", True),
        ("synthetic@example.test", True),
        ("109876543210987654321", True),
        (" padded", False),
        ("padded\u3000", False),
        ("zero\u200bwidth", False),
        ("a\tb", False),
        ("line\nbreak", False),
        ("s" * 256, False),
    ],
)
def test_project_members_are_subjects_in_any_provider_form(member: str, accepted: bool) -> None:
    project = {"id": "demo", "billingAttributionRef": "g", "policyRef": "p", "members": [member]}
    result = subprocess.run(
        [*_TEMPLATE, "--set-json", f"projects={json.dumps([project])}"],
        capture_output=True,
        text=True,
    )

    assert (result.returncode == 0) is accepted, result.stderr


def test_control_service_configuration_holds_the_budgets() -> None:
    config = _named(_render("values-kind.yaml"), "ConfigMap", "heartwood-control")

    settings = Settings.model_validate_json(config["data"]["configuration.json"])

    budgets = {project.id: project.budgets for project in settings.projects}
    assert budgets == {
        "demo": {"inference": "5", "compute": "50"},
        "other": {"inference": "1.5", "compute": "20"},
        "small": {"inference": "0.020192"},
        "idle": {"inference": "5"},
        "brief": {"inference": "5"},
    }
    assert settings.inference.session_reservation == "1"


@pytest.mark.parametrize(
    ("value", "path"),
    [
        ('projects[0].budgets.inference="-1"', "/projects/0/budgets/inference"),
        ('projects[0].budgets.storage="1"', "'storage' not allowed"),
        ("control.inference.sessionReservation=1", "/control/inference/sessionReservation"),
    ],
)
def test_schema_rejects_invalid_budgets(value: str, path: str) -> None:
    result = subprocess.run([*_TEMPLATE, "--set-json", value], capture_output=True, text=True)
    assert result.returncode != 0
    assert path in result.stderr


def _litellm(objects: list[dict[str, Any]]) -> dict[str, Any]:
    config = yaml.safe_load(_named(objects, "ConfigMap", "litellm")["data"]["config.yaml"])
    assert isinstance(config, dict)
    return config


def test_litellm_records_costs_from_the_price_sheet_and_trusts_the_platform_ca() -> None:
    objects = _render("values-kind.yaml")
    config = _litellm(objects)

    (model,) = config["model_list"]
    assert model["model_name"] == "synthetic-coder"
    assert model["model_info"]["input_cost_per_token"] == pytest.approx(0.5 / 1_000_000)
    assert model["model_info"]["output_cost_per_token"] == pytest.approx(1.5 / 1_000_000)
    # A model without apiKeySecret gets no API key.
    assert "api_key" not in model["litellm_params"]
    assert config["litellm_settings"]["ssl_verify"] == "/etc/litellm/trust/ca.crt"
    assert config["general_settings"]["master_key"] == "os.environ/LITELLM_MASTER_KEY"
    assert config["general_settings"]["use_spend_logs_ledger"] is True
    deployment = _named(objects, "Deployment", "litellm")["spec"]["template"]["spec"]
    (trust,) = deployment["initContainers"]
    assert trust["command"][-1] == "cat /etc/litellm/platform-ca/ca.crt > /etc/litellm/trust/ca.crt"
    (container,) = deployment["containers"]
    assert "--ssl_certfile_path" in container["args"]
    assert container["image"] == _LITELLM.split("=", 1)[1]
    assert trust["image"] == container["image"]
    assert deployment["securityContext"]["runAsUser"] == 65534
    # The control service holds the master key; LiteLLM's pod mounts no service token.
    assert deployment["automountServiceAccountToken"] is False
    control = _named(objects, "StatefulSet", "heartwood-control")["spec"]["template"]["spec"]
    assert {
        "name": "litellm",
        "secret": {"secretName": "litellm", "items": [{"key": "master-key", "path": "master-key"}]},
    } in control["volumes"]


def test_one_value_bounds_worker_requests_and_litellm_model_calls() -> None:
    def bounds(values: str) -> tuple[object, object]:
        objects = _render(values)
        deployment = _named(objects, "Deployment", "litellm")["spec"]["template"]["spec"]
        (container,) = deployment["containers"]
        environment = {item["name"]: item.get("value") for item in container["env"]}
        return (
            environment["HEARTWOOD_WORKER_REQUEST_TIMEOUT_SECONDS"],
            _litellm(objects)["litellm_settings"]["request_timeout"],
        )

    assert bounds("values-gke.yaml") == ("600", 600)
    assert bounds("values-kind.yaml") == ("45", 45)
    refused = subprocess.run(
        [*_TEMPLATE, "--set", "inference.requestTimeoutSeconds=0"],
        capture_output=True,
        text=True,
    )
    assert refused.returncode != 0


def test_a_separate_value_bounds_connections_to_model_backends() -> None:
    def bound(*arguments: str) -> object:
        output = subprocess.run(
            [*_TEMPLATE, "--values", str(_CHART / "values-gke.yaml"), *arguments],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        objects = [item for item in yaml.safe_load_all(output) if item is not None]
        deployment = _named(objects, "Deployment", "litellm")["spec"]["template"]["spec"]
        (container,) = deployment["containers"]
        environment = {item["name"]: item.get("value") for item in container["env"]}
        # LiteLLM's own settings keep the request timeout for its model calls.
        assert _litellm(objects)["litellm_settings"]["request_timeout"] == 600
        return environment["HEARTWOOD_MODEL_CONNECT_TIMEOUT_SECONDS"]

    assert bound() == "10"
    assert bound("--set", "inference.connectTimeoutSeconds=12") == "12"
    assert bound("--set", "inference.connectTimeoutSeconds=599") == "599"
    refused = subprocess.run(
        [*_TEMPLATE, "--set", "inference.connectTimeoutSeconds=0"],
        capture_output=True,
        text=True,
    )
    assert refused.returncode != 0
    # The connect bound must be below the request timeout, which bounds the whole call.
    for connect, request in ((45, 45), (60, 45)):
        refused = subprocess.run(
            [
                *_TEMPLATE,
                "--values",
                str(_CHART / "values-kind.yaml"),
                "--set",
                f"inference.connectTimeoutSeconds={connect}",
                "--set",
                f"inference.requestTimeoutSeconds={request}",
            ],
            capture_output=True,
            text=True,
        )
        assert refused.returncode != 0
        assert "connectTimeoutSeconds must be below" in refused.stderr


def test_litellm_forwards_no_client_headers_to_models() -> None:
    # The proxy passes a caller's headers, such as anthropic-beta, to a model only when
    # forwarding is enabled for all models or for a model group.
    for values in ("values-gke.yaml", "values-kind.yaml"):
        config = _litellm(_render(values))
        general = config["general_settings"]
        assert general.get("forward_client_headers_to_llm_api", False) is False
        assert general.get("forward_llm_provider_auth_headers", False) is False
        settings = config["litellm_settings"]
        assert "model_group_settings" not in settings
        assert settings.get("forward_llm_provider_auth_headers", False) is False


def test_the_platform_requires_a_litellm_image() -> None:
    result = subprocess.run(
        [*_TEMPLATE, "--set", "images.litellm="],
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "images.litellm must name the platform LiteLLM image by digest" in result.stderr


def test_the_settlement_deadline_and_spend_write_interval_are_independent() -> None:
    def waits(values: str) -> tuple[int, float]:
        objects = _render(values)
        config = _named(objects, "ConfigMap", "heartwood-control")
        settings = Settings.model_validate_json(config["data"]["configuration.json"])
        written = _litellm(objects)["general_settings"]["proxy_batch_write_at"]
        # LiteLLM schedules its writes with an integer interval.
        assert isinstance(written, int), written
        return written, settings.inference.settle_wait_seconds

    assert waits("values-gke.yaml") == (10, 25)
    assert waits("values-kind.yaml") == (1, 8)
    accepted = subprocess.run(
        [
            *_TEMPLATE,
            "--values",
            str(_CHART / "values-kind.yaml"),
            "--set-json",
            "inference.settleWaitSeconds=0.5",
        ],
        capture_output=True,
        text=True,
    )
    assert accepted.returncode == 0, accepted.stderr


def test_litellm_accepts_only_the_control_service_supervisors_and_gateways() -> None:
    objects = _render("values-kind.yaml")
    (rule,) = _named(objects, "NetworkPolicy", "litellm")["spec"]["ingress"]
    assert rule["ports"] == [{"protocol": "TCP", "port": 4000}]
    sources = rule["from"]
    assert sources[0]["podSelector"]["matchLabels"]["app.kubernetes.io/component"] == "control"
    assert sources[1] == {
        "namespaceSelector": {
            "matchExpressions": [{"key": "heartwood.platform/session", "operator": "Exists"}]
        },
        "podSelector": {"matchLabels": {"openshell.ai/boundary-role": "supervisor"}},
    }
    assert sources[2]["podSelector"] == {
        "matchLabels": {"heartwood.platform/role": "hosted-gateway"}
    }
    (synthetic,) = _named(objects, "NetworkPolicy", "synthetic-model")["spec"]["ingress"]
    assert synthetic["from"] == [
        {
            "podSelector": {
                "matchLabels": {
                    "app.kubernetes.io/name": "heartwood-platform",
                    "app.kubernetes.io/instance": "heartwood-platform",
                    "app.kubernetes.io/component": "litellm",
                }
            }
        }
    ]


def test_the_hosted_model_example_renders_a_route_to_hosted_models() -> None:
    readme = (_CHART.parents[1] / "README.md").read_text(encoding="utf-8")
    section = readme.split("### Model Route", 1)[1]
    example = yaml.safe_load(section.split("```yaml\n", 1)[1].split("```", 1)[0])
    names = [model["name"] for model in example["inference"]["models"]]
    rates = [
        ("input_tokens", "synthetic-coder-input-list"),
        ("output_tokens", "synthetic-coder-output-list"),
    ]
    profiles = [
        {
            "runtimeProfileRef": name,
            "kind": "inference",
            "rates": [
                {"measure": measure, "skuPriceId": price, "quantityPerPricingUnit": "1000000"}
                for measure, price in rates
            ],
        }
        for name in names
    ]
    values = {**example, "syntheticPrices": {"runtimeProfiles": profiles}}
    output = subprocess.run(
        [
            *_TEMPLATE,
            "--set-json",
            f"inference={json.dumps(example['inference'])}",
            "--set-json",
            f"syntheticPrices.runtimeProfiles={json.dumps(profiles)}",
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    del values
    objects = [item for item in yaml.safe_load_all(output) if item is not None]

    config = _litellm(objects)
    models = {model["model_name"]: model for model in config["model_list"]}
    assert models["hosted-gemini"]["litellm_params"]["model"] == "vertex_ai/gemini-2.5-pro"
    assert models["hosted-gemini"]["litellm_params"]["vertex_credentials"] == (
        "os.environ/VERTEX_CREDENTIALS"
    )
    assert models["hosted-claude"]["litellm_params"]["aws_region_name"] == "us-east-1"
    container = _named(objects, "Deployment", "litellm")["spec"]["template"]["spec"]
    environment = {item["name"]: item for item in container["containers"][0]["env"]}
    assert environment["VERTEX_CREDENTIALS"]["valueFrom"]["secretKeyRef"] == {
        "name": "vertex-credentials",
        "key": "credentials.json",
    }
    (trust,) = container["initContainers"]
    assert "/etc/ssl/certs/ca-certificates.crt" in trust["command"][-1]
    # The control service offers the hosted models to the sessions' keys.
    configuration = json.loads(
        _named(objects, "ConfigMap", "heartwood-control")["data"]["configuration.json"]
    )
    assert [model["name"] for model in configuration["inference"]["models"]] == names
    assert configuration["hosted"]["model_route"]["model"] == "hosted-gemini"


@pytest.mark.parametrize(
    ("value", "path"),
    [
        (
            'inference.models=[{"name":"unpriced","maxInputTokens":1,"maxOutputTokens":1,'
            '"litellmParams":{"model":"openai/x"}}]',
            "syntheticPrices has no inference runtime profile unpriced",
        ),
        (
            'inference.models=[{"name":"synthetic-coder","maxInputTokens":1,"maxOutputTokens":1,'
            '"litellmParams":{"model":"openai/x","api_key":"sk-in-values"}}]',
            "/inference/models/0/litellmParams",
        ),
        (
            'inference.environment=[{"name":"LITELLM_MASTER_KEY",'
            '"secretKeyRef":{"name":"a","key":"b"}}]',
            "/inference/environment/0/name",
        ),
        ("inference.models=[]", "inference.models must name at least one model"),
    ],
)
def test_the_model_route_refuses_unpriced_models_and_credentials_in_values(
    value: str, path: str
) -> None:
    result = subprocess.run([*_TEMPLATE, "--set-json", value], capture_output=True, text=True)
    assert result.returncode != 0
    assert path in result.stderr


def _render_kind_route() -> list[dict[str, Any]]:
    """Render the kind values with their own models of the route."""
    images = [*_IMAGES[: _IMAGES.index("--set-json")], "--set-json", _BINARIES]
    images += ["--set", _RUNTIME, "--set", _FUNNEL, *_API_SERVER]
    output = subprocess.run(
        [*_BASE, *images, "--values", str(_CHART / "values-kind.yaml")],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return [item for item in yaml.safe_load_all(output) if item is not None]


def test_the_local_model_serves_tls_with_a_key_file_and_no_web_interface() -> None:
    objects = _render_kind_route()
    spec = _named(objects, "Deployment", "llama-server")["spec"]["template"]["spec"]
    (model,) = spec["initContainers"]
    (server,) = spec["containers"]
    arguments = server["args"]

    assert server["image"] == _RUNTIME.partition("=")[2]
    assert server["command"] == ["/opt/llama.cpp/llama-server"]
    for flag, value in (
        ("--ssl-key-file", "/etc/llama-server/tls/tls.key"),
        ("--ssl-cert-file", "/etc/llama-server/tls/tls.crt"),
        ("--api-key-file", "/etc/llama-server/key/api-key"),
        ("--alias", "local-model"),
        ("--ctx-size", "32768"),
    ):
        assert arguments[arguments.index(flag) + 1] == value
    assert "--no-webui" in arguments
    assert "--api-key" not in arguments
    assert not any(item.get("valueFrom") for item in server.get("env", []))
    assert {"name": "tls", "secret": {"secretName": "llama-server-tls"}} in spec["volumes"]
    # The weights are downloaded over HTTPS and checked against their digest.
    environment = {item["name"]: item["value"] for item in model["env"]}
    assert environment["MODEL_URL"].startswith("https://huggingface.co/ggml-org/")
    assert environment["MODEL_SHA256"] == (
        "7566ae7219c93ea2ecc692a931ee122d30c55261d0e2c3347acb8b939d2e9abd"
    )
    assert "sha256sum --check" in model["command"][-1]
    (rule,) = _named(objects, "NetworkPolicy", "llama-server")["spec"]["ingress"]
    assert [
        source["podSelector"]["matchLabels"]["app.kubernetes.io/component"]
        for source in rule["from"]
    ] == ["litellm"]
    assert "llama-server-tls" in {
        item["metadata"]["name"] for item in objects if item["kind"] == "Secret"
    }
    config = _litellm(objects)
    models = {item["model_name"]: item for item in config["model_list"]}
    assert models["local-model"]["litellm_params"] == {
        "model": "openai/local-model",
        "api_base": "https://llama-server.heartwood-platform.svc.cluster.local:8443/v1",
        "api_key": "os.environ/HW_MODEL_KEY_1",
    }
    local_info = models["local-model"]["model_info"]
    assert local_info["max_input_tokens"] == 28_672
    assert local_info["max_output_tokens"] == 64
    assert local_info["input_cost_per_token"] == pytest.approx(1e-7)
    litellm = _named(objects, "Deployment", "litellm")["spec"]["template"]["spec"]
    environment_names = {item["name"]: item for item in litellm["containers"][0]["env"]}
    assert environment_names["HW_MODEL_KEY_1"]["valueFrom"]["secretKeyRef"] == {
        "name": "llama-server",
        "key": "api-key",
    }


def test_the_local_model_needs_the_runtime_image_and_its_weights() -> None:
    images = [*_IMAGES[: _IMAGES.index("--set-json")], "--set", _FUNNEL, *_API_SERVER]
    kind = ["--values", str(_CHART / "values-kind.yaml")]
    result = subprocess.run([*_BASE, *images, *kind], capture_output=True, text=True)
    assert result.returncode != 0
    assert "images.modelRuntime must name the runtime image by digest" in result.stderr
    result = subprocess.run(
        [*_BASE, *images, *kind, "--set", _RUNTIME, "--set", "inference.localModel.model.url="],
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "inference.localModel.model.url is required" in result.stderr


def test_chart_passes_worker_runtime_inventory_to_control(tmp_path: Path) -> None:
    inventory = {"node-1": {"platform": "linux/amd64", "images": {}}}
    values = tmp_path / "inventory.json"
    values.write_text(json.dumps({"control": {"worker": {"runtimeImages": inventory}}}))
    rendered = subprocess.check_output(
        [*_TEMPLATE, "--values", str(_CHART / "values-kind.yaml"), "--values", str(values)]
    )
    config = _named(
        [doc for doc in yaml.safe_load_all(rendered) if doc], "ConfigMap", "heartwood-control"
    )
    assert (
        json.loads(config["data"]["configuration.json"])["hosted"]["worker"]["runtime_images"]
        == inventory
    )


def test_the_managed_mode_is_the_default() -> None:
    output = subprocess.run(_TEMPLATE, check=True, capture_output=True, text=True).stdout
    objects = [item for item in yaml.safe_load_all(output) if item is not None]
    configuration = json.loads(
        _named(objects, "ConfigMap", "heartwood-control")["data"]["configuration.json"]
    )
    assert configuration["registry_mode"] == "managed"
    assert configuration["administrators"] == []
    assert configuration["invitations"] == {"lifetime_hours": 72}
    # Requests wait in bounded numbers, for a week at most.
    assert configuration["requests"] == {
        "waiting_per_session": 5,
        "waiting_per_requester": 10,
        "lifetime_hours": 168,
    }


@pytest.mark.parametrize("verify", [True, False])
def test_realm_email_verification_is_independent_of_invitation_settings(verify: bool) -> None:
    output = subprocess.run(
        [
            *_TEMPLATE,
            "--values",
            str(_CHART / "values-kind.yaml"),
            "--set",
            f"keycloak.verifyEmail={str(verify).lower()}",
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    objects = [item for item in yaml.safe_load_all(output) if item is not None]
    realm = json.loads(
        _named(objects, "ConfigMap", "keycloak-realm")["data"]["heartwood-realm.json"]
    )
    configuration = json.loads(
        _named(objects, "ConfigMap", "heartwood-control")["data"]["configuration.json"]
    )
    assert realm["verifyEmail"] is verify
    assert configuration["invitations"] == {"lifetime_hours": 72}


def test_litellm_models_use_only_providers_that_the_connect_bound_covers() -> None:
    def render(*arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [*_TEMPLATE, "--values", str(_CHART / "values-kind.yaml"), *arguments],
            capture_output=True,
            text=True,
        )

    spec = importlib.util.spec_from_file_location(
        "model_connections", _CHART.parents[1] / "images" / "litellm" / "model_connections.py"
    )
    assert spec is not None
    assert spec.loader is not None
    connections = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(connections)
    model = "inference.models[0].litellmParams.model"
    for provider in connections.COVERED_PROVIDERS:
        assert render("--set", f"{model}={provider}/synthetic-coder").returncode == 0, provider
    for refused in (
        ("--set", f"{model}=aiohttp_openai/synthetic-coder"),
        ("--set", f"{model}=synthetic-coder"),
        ("--set", "inference.models[0].litellmParams.custom_llm_provider=aiohttp_openai"),
    ):
        result = render(*refused)
        assert result.returncode != 0
        # The chart names exactly the providers that the proxy checks at its start.
        covered = ", ".join(sorted(connections.COVERED_PROVIDERS))
        assert f"one of {covered}, whose calls the connect bound covers" in result.stderr
