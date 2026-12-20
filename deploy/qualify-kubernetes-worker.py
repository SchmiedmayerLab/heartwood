# This source file is part of the Heartwood open-source project
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
# SPDX-License-Identifier: MIT

"""Run the native-worker cases on the Kubernetes driver of a cluster.

`images` verifies the gateway artifacts, builds the gateway and controller images and the
two derived worker images of the Docker qualification (a symbolic link workspace image and
a replacement worker image) for Linux amd64, and checks that the symbolic link image's
working directory is a link to `/workspace`. With --cluster it pushes these images and the
worker image to the registry of that kind cluster, the replacement worker image into the
worker's repository, and copies the supervisor and sandbox runtime images of the OpenShell
release there under their digests. With --registry it pushes them below that registry and
keeps the chart's pinned upstream supervisor and sandbox references.
The platform chart is then installed with the references and the repository that `images`
wrote to `images.json`.
`run` launches one session through the platform's control service as its researcher on the
cluster of --context, runs the cases in a pod that holds that session's gateway credentials
beside the session's gateway pod, retains the evidence, and removes the session, the pods
and the objects around them.
With --attended, as a GKE cluster requires, it prints the session and controller identity
that the GKE workflow's collector reads, runs the cases in the run directory that the
collector announces, and removes only the session; `teardown` removes the controller after
the collection, and the session too when the run was stopped before it removed it.
"""

from __future__ import annotations

import argparse
import base64
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import time
import tomllib
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "reference-platform/tools"))

from oci_identity import registry_identity  # noqa: E402
from qualification_evidence import (  # noqa: E402
    DRILLS,
    KUBERNETES_CASES_NOT_RUN,
    KUBERNETES_PLATFORM_REQUIREMENTS,
    KUBERNETES_RETAINED,
    MANIFEST,
    cases,
    drill_results,
    failures,
    image_source,
    write_checksums,
)

_SESSIONS = "heartwood-sessions"
_PLATFORM = "heartwood-platform"
_CONTROL = "https://heartwood-control.heartwood-platform.svc.cluster.local:8443"
_REALM = (
    "https://keycloak.heartwood-platform.svc.cluster.local:8443"
    "/realms/heartwood/protocol/openid-connect"
)
# A synthetic researcher and project of the chart's kind values.
_USERNAME = "researcher-one"
_PROJECT = "demo"
_FIXTURE = "hw-qualification-fixture"
_PROVIDER = "hw-qualification-provider"
_CONTROLLER = "hw-qualification-controller"
_CONTAINER = "controller"
_LAUNCHER = "hw-qualification-launcher"
# The conflict case labels the Sandbox resource whose deletions this webhook admits; the
# label and port are _DELETE_CONFLICT_LABEL and _DELETE_CONFLICT_PORT of its case file.
_CONFLICT_WEBHOOK = "hw-qualification-delete-conflict"
_CONFLICT_LABEL = "qualification.heartwood/delete-conflict"
_CONFLICT_PORT = 19674
_PYTHON = "/opt/heartwood/.venv/bin/python"
_OUTPUT = "/qualification/output"
# Creates an attended run's directory, which must not exist yet, for the controller only.
_MAKE_DIRECTORY = "import os,sys;os.mkdir(sys.argv[1],0o700)"
# The run directory that the GKE collector announces for the first attempt of its run.
_ANNOUNCED = re.compile(rf"{_OUTPUT}/([1-9][0-9]{{0,18}})\.1")
# How long the launcher and controller pods and the fixture's token last. An attended run
# waits for the collector between the start of the pods and the cases, and refuses to start
# the cases when less than _SUITE_SECONDS of that lifetime remains: the collector's 90
# minutes for the suite, and the collection and the session's deletion after it.
_LIFETIME_SECONDS = 12 * 3600
_SUITE_SECONDS = 2 * 3600
# Every image runs on Linux amd64 nodes, whatever the platform of the building host.
_PLATFORM_FLAG = ("--platform", "linux/amd64")
# The DaemonSets in kube-system of the network plugins that enforce NetworkPolicy: Calico
# on kind, and Dataplane V2 or Cilium on GKE.
_NETWORK_PLUGINS = ("calico-node", "anetd", "cilium")
# GKE's control plane reaches pods through the konnectivity-agent pods in kube-system,
# which carry this label.
_CONTROL_PLANE_PROXY = {"k8s-app": "konnectivity-agent"}
_SOURCES = (
    "deploy/qualify-kubernetes-worker.py",
    "deploy/qualify-native-worker.py",
    "deploy/qualification_evidence.py",
    "deploy/worker_model_profile.py",
    "deploy/tests/test_worker_kubernetes_integration.py",
    "deploy/tests/worker_kubernetes_fixture.py",
    "deploy/tests/gke_session_receipt.py",
    "deploy/tests/test_worker_native_integration.py",
    "deploy/tests/test_worker_lifecycle_integration.py",
    "deploy/tests/worker_native_fixture.py",
    "deploy/tests/worker_telemetry.py",
    "deploy/tests/worker_hostile_probe.py",
    "deploy/tests/worker_network_probe.py",
    "deploy/tests/worker_network_qualification.py",
    "deploy/tests/checkpoint_records_integration.py",
    "deploy/tests/checkpoint_transport_integration.py",
    "packages/audit/tests/tls_fixture.py",
    "images/worker/candidate/kubernetes-controller.Dockerfile",
    "images/worker/candidate/symlink-workspace.Dockerfile",
    "images/worker/candidate/replacement-worker.Dockerfile",
    "reference-platform/cluster/push-image.sh",
    "reference-platform/tools/oci_identity.py",
    "packages/gateway/src/heartwood/gateway/worker_image_identity.py",
)
# The exit status of the launch script when its input reached it incomplete.
_INCOMPLETE = 75
# The researcher's password, the console client's secret and the platform CA certificate
# arrive on standard input, which can arrive incomplete, so the script refuses input of
# another length; every request trusts that CA alone. The script signs the researcher in
# at the console client with PKCE, as the console does, exchanges the token for the
# control service and sends one session operation. Keycloak's answer to the sign-in form
# is not followed, since the redirect URI names the console's public host.
_LAUNCH = """import base64,hashlib,html,http.cookiejar,json,re,secrets,ssl,sys
import urllib.error,urllib.parse,urllib.request
raw=sys.stdin.read()
if len(raw.encode())!=int(sys.argv[1]): sys.exit(75)
given=json.loads(raw)
kind,project,username,redirect,realm,control=sys.argv[2:8]
class Stop(urllib.request.HTTPRedirectHandler):
 def redirect_request(self,*arguments,**options): return None
opener=urllib.request.build_opener(
 urllib.request.HTTPSHandler(context=ssl.create_default_context(cadata=given['ca'])),
 urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),Stop())
def post(url,form):
 data=urllib.parse.urlencode(form).encode()
 with opener.open(urllib.request.Request(url,data=data),timeout=60) as response:
  return json.load(response)
verifier=secrets.token_urlsafe(48)
challenge=base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=')
state=secrets.token_urlsafe(16)
query=urllib.parse.urlencode({'response_type':'code','client_id':'heartwood-console',
 'redirect_uri':redirect,'scope':'openid','state':state,
 'code_challenge':challenge.decode(),'code_challenge_method':'S256'})
with opener.open(realm+'/auth?'+query,timeout=60) as response: page=response.read().decode()
form=re.search(r'<form[^>]*id="kc-form-login"[^>]*action="([^"]+)"',page)
if form is None: sys.exit('Keycloak answered without its sign-in form')
location=''
try:
 opener.open(urllib.request.Request(html.unescape(form.group(1)),data=urllib.parse.urlencode(
  {'username':username,'password':given['password']}).encode()),timeout=60).close()
except urllib.error.HTTPError as error:
 location=error.headers.get('Location') or ''
returned=urllib.parse.parse_qs(urllib.parse.urlsplit(location).query)
if not location.startswith(redirect) or returned.get('state')!=[state]:
 sys.exit('Keycloak issued no authorization code')
client={'client_id':'heartwood-console','client_secret':given['client_secret']}
signed_in=post(realm+'/token',{'grant_type':'authorization_code','code':returned['code'][0],
 'redirect_uri':redirect,'code_verifier':verifier,**client})
access='urn:ietf:params:oauth:token-type:access_token'
exchanged=post(realm+'/token',{'grant_type':'urn:ietf:params:oauth:grant-type:token-exchange',
 **client,'subject_token':signed_in['access_token'],'subject_token_type':access,
 'requested_token_type':access,'scope':'svc-control','audience':'heartwood-control'})
operation={'kind':kind,'project':project}
def send(path, body):
 request=urllib.request.Request(control+path,data=json.dumps(body).encode(),
  headers={'Authorization':'Bearer '+exchanged['access_token'],'Content-Type':'application/json'})
 return opener.open(request,timeout=300)
try:
 with send('/v1/operations/proposals',operation) as response:
  review=json.load(response)
 quote=review.get('proposal_sha256','')
 if review.get('operation')!=operation or not re.fullmatch('[0-9a-f]{64}',quote):
  sys.exit('control returned no review of the operation')
 with send('/v1/operations',{'operation':operation,'proposal_sha256':quote}) as response:
  receipt=json.load(response)
  sequence=receipt.get('sequence')
  if (receipt.get('proposal_sha256')!=quote or receipt.get('outcome')!='applied'
      or type(sequence) is not int or sequence<0):
   sys.exit('control returned no receipt for the confirmed operation')
  print(json.dumps({'status':response.status,'body':json.dumps(receipt)}))
except urllib.error.HTTPError as error:
 print(json.dumps({'status':error.code,'body':error.read().decode()}))
"""


def _native() -> Any:  # noqa: ANN401
    """Load the Docker qualification's runner, which owns the shared build steps."""
    spec = importlib.util.spec_from_file_location(
        "native_qualification", ROOT / "deploy/qualify-native-worker.py"
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _output(arguments: list[str], *, stdin: str | None = None, timeout: int = 600) -> str:
    return subprocess.run(
        arguments, input=stdin, capture_output=True, text=True, check=True, timeout=timeout
    ).stdout


class Cluster:
    """Administrator access to the cluster, for what the platform would provide."""

    def __init__(self, context: str) -> None:
        """Select the cluster by its kubectl context."""
        self.context = context

    def command(self, *arguments: str) -> list[str]:
        """Return a kubectl command line for the cluster."""
        return ["kubectl", "--context", self.context, *arguments]

    def kubectl(self, *arguments: str, stdin: str | None = None) -> str:
        """Run one kubectl command and return its output."""
        return _output(self.command(*arguments), stdin=stdin)

    def apply(self, *documents: dict[str, Any]) -> None:
        """Create or update objects."""
        self.kubectl(
            "apply",
            "--filename=-",
            stdin=json.dumps({"apiVersion": "v1", "kind": "List", "items": list(documents)}),
        )

    def json(self, *arguments: str) -> Any:  # noqa: ANN401
        """Read objects as the API reports them."""
        return json.loads(self.kubectl("get", *arguments, "--output=json"))


def _source_hashes(native: Any) -> dict[str, str]:  # noqa: ANN401
    return {name: native.digest(ROOT / name) for name in _SOURCES}


def _push(image: str, registry: str, repository: str) -> str:
    """Push a local image below a registry and return its reference by digest.

    Docker's credentials authorize the push. The registry's manifest chain for the
    pushed tag must name the local image: by its manifest digest on Docker's containerd
    image store, or by its configuration digest on the classic image store.
    """
    tag = f"{registry}/{repository}:qualification-{image.removeprefix('sha256:')[:12]}"
    _output(["docker", "tag", image, tag])
    _output(["docker", "push", tag])
    digest = _output(
        ["docker", "buildx", "imagetools", "inspect", "--format", "{{.Manifest.Digest}}", tag]
    ).strip()
    reference = f"{registry}/{repository}@{digest}"
    pushed = registry_identity(reference, "amd64")
    if image not in {*pushed["manifests"], pushed["config_id"]}:
        raise RuntimeError(f"The registry holds another image than {image} under {tag}")
    return reference


def _chart_openshell_images(manifest: dict[str, Any]) -> dict[str, str]:
    """Return the supervisor and sandbox references that the chart pins upstream.

    Without images.openshellRepository a session's sandbox gateway runs these references,
    so they must be the images of the verified gateway build.
    """
    listed = json.loads(
        (
            ROOT / "reference-platform/chart/heartwood-platform/files/openshell-session.json"
        ).read_text()
    )["items"]
    (config,) = [item for item in listed if item["metadata"]["name"] == "openshell-config"]
    driver = tomllib.loads(config["data"]["gateway.toml"])["openshell"]["drivers"]["kubernetes"]
    pinned = {"supervisor": driver["supervisor_image"], "sandbox": driver["sandbox_runtime_image"]}
    if pinned != {name: manifest["images"][name] for name in pinned}:
        raise RuntimeError("The chart pins other OpenShell images than the gateway build")
    return pinned


def images(arguments: argparse.Namespace) -> None:
    """Build what the cluster runs and push it to the cluster's registry."""
    native = _native()
    artifacts, output = arguments.gateway_artifacts.resolve(), arguments.output.resolve()
    manifest, record = native.verified_gateway(artifacts)
    output.mkdir(parents=True, exist_ok=False, mode=0o700)
    started_at = native.timestamp()
    sources = _source_hashes(native)
    identifiers, image_sources = {}, {}
    for name, image in (("worker", arguments.worker_image), ("runtime", arguments.runtime_image)):
        inspected = json.loads(_output(["docker", "image", "inspect", image]))[0]
        identifiers[name] = inspected["Id"]
        image_sources[name] = image_source(
            inspected, native.embedded_build_records(inspected["Id"])
        )
    published = {}
    if arguments.published_gateway:
        published = {"worker": arguments.worker_image, "gateway": arguments.published_gateway}
        identifiers["gateway"] = _output(
            ["docker", "image", "inspect", "--format", "{{.Id}}", arguments.published_gateway]
        ).strip()
    else:
        identifiers["gateway"] = native.gateway_image(artifacts, manifest, record, output)
    native.run(
        [
            "docker",
            "buildx",
            "build",
            "--load",
            *_PLATFORM_FLAG,
            "--file",
            str(ROOT / "images/worker/candidate/kubernetes-controller.Dockerfile"),
            "--build-arg",
            "RUNTIME_IMAGE=" + arguments.runtime_image,
            "--build-context",
            "worker-qualification-tools=" + str(artifacts),
            "--build-context",
            "records-tls-fixture=" + str(ROOT / "packages/audit/tests"),
            "--iidfile",
            str(output / "controller-image-id"),
            str(ROOT),
        ]
    )
    identifiers["controller"] = (output / "controller-image-id").read_text().strip()
    # The two derived worker images of the Docker qualification: a workspace that is a
    # symbolic link, and a distinct image identity with unchanged contents.
    for name, dockerfile, context in (
        ("symlink_workspace", "symlink-workspace.Dockerfile", ROOT),
        ("replacement_worker", "replacement-worker.Dockerfile", ROOT / "images/worker/candidate"),
    ):
        native.run(
            [
                "docker",
                "buildx",
                "build",
                "--load",
                *_PLATFORM_FLAG,
                "--network",
                "none",
                "--file",
                str(ROOT / "images/worker/candidate" / dockerfile),
                "--build-arg",
                "WORKER_IMAGE=" + arguments.worker_image,
                "--iidfile",
                str(output / f"{name}-image-id"),
                str(context),
            ]
        )
        identifiers[name] = (output / f"{name}-image-id").read_text().strip()
    configured = json.loads(
        _output(["docker", "image", "inspect", identifiers["symlink_workspace"]])
    )
    symlink = _output(
        [
            "docker",
            "run",
            "--rm",
            *_PLATFORM_FLAG,
            "--network",
            "none",
            "--read-only",
            "--cap-drop",
            "ALL",
            "--entrypoint",
            _PYTHON,
            identifiers["symlink_workspace"],
            "-I",
            "-c",
            "from pathlib import Path;p=Path('/workspace-link');"
            "assert p.is_symlink() and p.resolve()==Path('/workspace');print('symlink')",
        ]
    ).strip()
    if configured[0]["Config"]["WorkingDir"] != "/workspace-link" or symlink != "symlink":
        raise RuntimeError("The symbolic link workspace image has no linked working directory")
    interpreter = _output(
        [
            "docker",
            "run",
            "--rm",
            *_PLATFORM_FLAG,
            "--network",
            "none",
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--entrypoint",
            _PYTHON,
            identifiers["worker"],
            "-I",
            "-c",
            "from pathlib import Path;import sys;print(Path(sys.executable).resolve())",
        ]
    ).strip()
    references = {}
    for name, repository in (
        ("worker", "heartwood-worker"),
        ("gateway", "openshell-gateway"),
        ("controller", "heartwood-qualification-controller"),
        ("symlink_workspace", "heartwood-symlink-workspace"),
        # The replacement goes to the target's heartwood-worker repository, the worker's
        # own unless --published-gateway keeps the worker's published reference; the
        # replacement case runs the replacement from whichever repository it names.
        ("replacement_worker", "heartwood-worker"),
    ):
        if name in published:
            references[name] = published[name]
            continue
        if arguments.registry:
            references[name] = _push(identifiers[name], arguments.registry, repository)
            continue
        # The registry names a repository after the image, so each image gets its own tag.
        tag = f"{repository}:qualification-{identifiers[name].removeprefix('sha256:')[:12]}"
        native.run(["docker", "tag", identifiers[name], tag])
        # These fixtures are built in this job on top of an image loaded into Docker.
        transport = (
            ["--oci-layout"]
            if name in {"controller", "symlink_workspace", "replacement_worker"}
            else []
        )
        references[name] = _output(
            [
                "bash", str(ROOT / "reference-platform/cluster/push-image.sh"),
                *transport, arguments.cluster, tag,
            ]
        ).strip()  # fmt: skip
    if arguments.registry:
        # The cluster pulls the supervisor and sandbox runtime images from their upstream
        # registry under the digests that the chart pins.
        references.update(_chart_openshell_images(manifest))
    else:
        # The supervisor and sandbox runtime images of the OpenShell release, copied under
        # their digests, so the kind cluster pulls every image of a worker from its own
        # registry.
        for name in ("supervisor", "sandbox"):
            references[name] = _output(
                [
                    "bash",
                    str(ROOT / "reference-platform/cluster/push-image.sh"),
                    arguments.cluster,
                    manifest["images"][name],
                    "openshell/" + name,
                ]
            ).strip()
    (output / "images.json").write_text(
        json.dumps(
            {
                "started_at": started_at,
                "invocation": {
                    "cluster": arguments.cluster,
                    "registry": arguments.registry,
                    "worker_image": arguments.worker_image,
                    "runtime_image": arguments.runtime_image,
                    "gateway_artifacts": str(artifacts),
                },
                "qualification_sources": sources,
                "images": identifiers,
                "image_references": references,
                # The value of the chart's images.openshellRepository, empty for the
                # chart's upstream references.
                "openshell_repository": (
                    ""
                    if arguments.registry
                    else references["supervisor"].rpartition("/supervisor@")[0]
                ),
                "image_sources": image_sources,
                "gateway_build": record,
                "worker_interpreter": interpreter,
            },
            indent=2,
        )
        + "\n"
    )


def _pod(name: str, image: str, cpu: str, **spec: Any) -> dict[str, Any]:  # noqa: ANN401
    """A pod of the controller image that waits for commands and requests ``cpu``."""
    container: dict[str, Any] = {
        "name": _CONTAINER,
        "image": image,
        "command": ["/bin/sleep", str(_LIFETIME_SECONDS)],
        "workingDir": "/qualification/output",
        # The cases write below the image's own output directory, so the root file
        # system stays writable.
        "securityContext": {"allowPrivilegeEscalation": False, "capabilities": {"drop": ["ALL"]}},
        "resources": {
            "requests": {"cpu": cpu, "memory": "1Gi"},
            "limits": {"memory": "3Gi"},
        },
        "volumeMounts": spec.pop("volumeMounts", []),
        "env": spec.pop("env", []),
    }
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": name, "namespace": _SESSIONS, "labels": spec.pop("labels", {})},
        "spec": {
            "restartPolicy": "Never",
            "automountServiceAccountToken": False,
            "enableServiceLinks": False,
            "terminationGracePeriodSeconds": 1,
            "securityContext": {
                "runAsNonRoot": True,
                "runAsUser": 10001,
                "runAsGroup": 10001,
                "fsGroup": 10001,
                "seccompProfile": {"type": "RuntimeDefault"},
            },
            "containers": [container],
            "volumes": spec.pop("volumes", []),
            **spec,
        },
    }


def _launch(cluster: Cluster, kind: str) -> dict[str, Any]:
    """Send a session operation as the researcher, from inside the cluster.

    The launch answers the session; its fields are read from the gateway Secret's
    ``launch.json``, which the control service writes at every launch.
    """
    reply = _call(cluster, kind)
    attempts = 1
    # A launch is idempotent, and the console sends one again that the control service
    # answers with 502. The number of requests is recorded with the cluster.
    while kind == "session.launch" and reply["status"] == 502 and attempts < 3:
        time.sleep(5)
        reply = _call(cluster, kind)
        attempts += 1
    if kind == "session.delete" and reply["status"] == 404 and _no_session(reply["body"]):
        # A session that was never launched, or is already gone, is removed.
        return {}
    if reply["status"] != 200:
        raise RuntimeError(f"The control service answered {reply['status']}: {reply['body']}")
    if kind != "session.launch":
        return {}
    session = json.loads(reply["body"])["session"]
    secret = cluster.json("secret", f"hw-gw-{session}", "--namespace", _SESSIONS)
    launched: dict[str, Any] = json.loads(base64.b64decode(secret["data"]["launch.json"]))
    return {**launched, "launch_requests": attempts}


def _no_session(body: str) -> bool:
    """Return whether the control service's answer names a missing session."""
    try:
        return bool(json.loads(body) == {"error": "no session"})
    except ValueError:
        return False


def _call(cluster: Cluster, kind: str) -> dict[str, Any]:
    """Send one session operation; input that reached the pod incomplete is sent again."""
    authority = cluster.json("configmap", "platform-ca", "--namespace", _PLATFORM)["data"]["ca.crt"]
    console = cluster.json("secret", "heartwood-console-keycloak", "--namespace", _PLATFORM)
    realm = cluster.json("configmap", "keycloak-realm", "--namespace", _PLATFORM)
    clients = json.loads(realm["data"]["heartwood-realm.json"])["clients"]
    (redirect,) = next(
        client["redirectUris"] for client in clients if client["clientId"] == "heartwood-console"
    )
    payload = json.dumps(
        {
            "password": _researcher_password(cluster),
            "client_secret": base64.b64decode(console["data"]["client-secret"]).decode(),
            "ca": authority,
        }
    )
    for attempt in range(1, 6):
        try:
            output = cluster.kubectl(
                "exec",
                "--stdin",
                "--namespace",
                _SESSIONS,
                _LAUNCHER,
                "--",
                _PYTHON,
                "-I",
                "-c",
                _LAUNCH,
                str(len(payload.encode())),
                kind,
                _PROJECT,
                _USERNAME,
                redirect,
                _REALM,
                _CONTROL,
                stdin=payload,
            )
        except subprocess.CalledProcessError as error:
            if error.returncode != _INCOMPLETE:
                raise
            sys.stderr.write(f"The launch input reached the pod incomplete (attempt {attempt})\n")
            continue
        reply: dict[str, Any] = json.loads(output)
        return reply
    raise RuntimeError("The launch input did not reach the pod complete")


def _provider_certificate(cluster: Cluster, host: str) -> dict[str, str]:
    """Issue the controller's listeners a certificate from the platform's authority.

    The synthetic model route uses the full host name; the API server calls the admission
    webhook at the Service's name without the cluster domain.
    """
    authority = cluster.json("secret", "platform-ca", "--namespace", _PLATFORM)["data"]
    with TemporaryDirectory(prefix="qualification-ca-") as directory:
        work = Path(directory)
        for name in ("tls.crt", "tls.key"):
            (work / name).write_bytes(base64.b64decode(authority[name]))
            (work / name).chmod(0o600)
        (work / "extensions").write_text(
            f"subjectAltName=DNS:{host},DNS:{host.removesuffix('.cluster.local')}\n"
            "basicConstraints=critical,CA:FALSE\n"
            "keyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth\n"
            "subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid\n"
        )
        _output(
            [
                "openssl",
                "req",
                "-new",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-keyout",
                str(work / "server.key"),
                "-out",
                str(work / "server.csr"),
                "-subj",
                "/CN=" + host,
            ]
        )
        _output(
            [
                "openssl",
                "x509",
                "-req",
                "-in",
                str(work / "server.csr"),
                "-CA",
                str(work / "tls.crt"),
                "-CAkey",
                str(work / "tls.key"),
                "-CAcreateserial",
                "-days",
                "2",
                "-sha256",
                "-extfile",
                str(work / "extensions"),
                "-out",
                str(work / "server.crt"),
            ]
        )
        return {
            "tls.crt": (work / "server.crt").read_text(),
            "tls.key": (work / "server.key").read_text(),
            "ca.crt": (work / "tls.crt").read_text(),
        }


def _secret(name: str, data: dict[str, str]) -> dict[str, Any]:
    return {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {"name": name, "namespace": _SESSIONS},
        "type": "Opaque",
        "stringData": data,
    }


def _researcher_password(cluster: Cluster) -> str:
    """Return the synthetic password of the session's researcher."""
    secret = cluster.json("secret", "keycloak-researchers", "--namespace", _PLATFORM)
    return base64.b64decode(secret["data"][_USERNAME]).decode()


def _fixture_objects(
    cluster: Cluster,
    launched: dict[str, Any],
    built: dict[str, Any],
) -> None:
    """Create the controller pod and what only the qualification adds around a session."""
    namespace, session = launched["namespace"], launched["session"]
    host = f"{_PROVIDER}.{_SESSIONS}.svc.cluster.local"
    rbac = "rbac.authorization.k8s.io"
    account = {"kind": "ServiceAccount", "name": _FIXTURE, "namespace": _SESSIONS}
    selector = {"heartwood.qualification": "controller"}
    cluster.apply(
        {
            "apiVersion": "v1",
            "kind": "ServiceAccount",
            "metadata": {"name": _FIXTURE, "namespace": _SESSIONS},
        },
        # The outside observer of the cases: it reads the session's objects, patches the
        # Sandbox resource for the injected conflict, adds and removes policies, and
        # runs one probe pod.
        {
            "apiVersion": f"{rbac}/v1",
            "kind": "Role",
            "metadata": {"name": _FIXTURE, "namespace": namespace},
            "rules": [
                {
                    "apiGroups": [""],
                    "resources": ["pods", "persistentvolumeclaims", "events", "services"],
                    "verbs": ["get", "list"],
                },
                # One probe pod with a workload pod's labels, and its output.
                {"apiGroups": [""], "resources": ["pods"], "verbs": ["create", "delete"]},
                {"apiGroups": [""], "resources": ["pods/log"], "verbs": ["get"]},
                {
                    "apiGroups": ["agents.x-k8s.io"],
                    "resources": ["sandboxes"],
                    "verbs": ["get", "list", "patch"],
                },
                {
                    "apiGroups": ["networking.k8s.io"],
                    "resources": ["networkpolicies"],
                    "verbs": ["get", "list", "create", "delete"],
                },
            ],
        },
        {
            "apiVersion": f"{rbac}/v1",
            "kind": "RoleBinding",
            "metadata": {"name": _FIXTURE, "namespace": namespace},
            "roleRef": {"apiGroup": rbac, "kind": "Role", "name": _FIXTURE},
            "subjects": [account],
        },
        {
            "apiVersion": f"{rbac}/v1",
            "kind": "ClusterRole",
            "metadata": {"name": _FIXTURE},
            "rules": [
                {
                    "apiGroups": [""],
                    "resources": ["namespaces"],
                    "resourceNames": [namespace],
                    "verbs": ["get"],
                }
            ],
        },
        {
            "apiVersion": f"{rbac}/v1",
            "kind": "ClusterRoleBinding",
            "metadata": {"name": _FIXTURE},
            "roleRef": {"apiGroup": rbac, "kind": "ClusterRole", "name": _FIXTURE},
            "subjects": [account],
        },
    )
    token = cluster.kubectl(
        "create", "token", _FIXTURE, "--namespace", _SESSIONS, f"--duration={_LIFETIME_SECONDS}s"
    ).strip()
    sandbox = {
        "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": namespace}},
    }
    certificate = _provider_certificate(cluster, host)
    cluster.apply(
        # The session's researcher signs in at the project client in the catalog case.
        _secret(_FIXTURE, {"token": token, "researcher-password": _researcher_password(cluster)}),
        _secret(_PROVIDER, certificate),
        {
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": {"name": _PROVIDER, "namespace": _SESSIONS},
            "spec": {
                "selector": selector,
                "ports": [
                    {"name": "model", "port": 19671, "targetPort": 19671},
                    {"name": "conflict", "port": _CONFLICT_PORT, "targetPort": _CONFLICT_PORT},
                ],
            },
        },
        # The conflict case changes the Sandbox resource while the API server admits a
        # deletion of it, so the deletion meets a conflict on every run. Only a Sandbox
        # resource of the session that the case labeled reaches the controller, and the
        # API server admits the deletion when the controller does not answer, so the
        # case fails on the missing conflict rather than leaving a resource behind. The
        # kind cluster's API server runs on the controller pod's node, and Calico admits
        # connections from a pod's own node; GKE's API server connects through the
        # konnectivity-agent pods, which the controller's ingress policy admits to the
        # webhook port alone.
        {
            "apiVersion": "admissionregistration.k8s.io/v1",
            "kind": "ValidatingWebhookConfiguration",
            "metadata": {"name": _CONFLICT_WEBHOOK},
            "webhooks": [
                {
                    "name": "delete-conflict.qualification.heartwood",
                    "clientConfig": {
                        "service": {
                            "namespace": _SESSIONS,
                            "name": _PROVIDER,
                            "port": _CONFLICT_PORT,
                            "path": "/delete",
                        },
                        "caBundle": base64.b64encode(certificate["ca.crt"].encode()).decode(),
                    },
                    "rules": [
                        {
                            "apiGroups": ["agents.x-k8s.io"],
                            "apiVersions": ["*"],
                            "resources": ["sandboxes"],
                            "operations": ["DELETE"],
                            "scope": "Namespaced",
                        }
                    ],
                    "namespaceSelector": sandbox["namespaceSelector"],
                    "objectSelector": {"matchLabels": {_CONFLICT_LABEL: "armed"}},
                    "failurePolicy": "Ignore",
                    "sideEffects": "NoneOnDryRun",
                    "admissionReviewVersions": ["v1"],
                    "timeoutSeconds": 10,
                }
            ],
        },
        # The synthetic model route stands where the platform's model service would. The
        # canary port admits every pod of the session namespace, so only the confinement
        # of a worker keeps the worker from it.
        {
            "apiVersion": "networking.k8s.io/v1",
            "kind": "NetworkPolicy",
            "metadata": {"name": _PROVIDER, "namespace": _SESSIONS},
            "spec": {
                "podSelector": {"matchLabels": selector},
                "policyTypes": ["Ingress"],
                "ingress": [
                    {
                        "from": [sandbox],
                        "ports": [
                            {"protocol": "TCP", "port": 19671},
                            {"protocol": "TCP", "port": 19672},
                        ],
                    },
                    {
                        "from": [
                            {
                                "namespaceSelector": {
                                    "matchLabels": {"kubernetes.io/metadata.name": "kube-system"}
                                },
                                "podSelector": {"matchLabels": _CONTROL_PLANE_PROXY},
                            }
                        ],
                        "ports": [{"protocol": "TCP", "port": _CONFLICT_PORT}],
                    },
                ],
            },
        },
        _pod(
            _CONTROLLER,
            built["image_references"]["controller"],
            "500m",
            serviceAccountName=launched["gateway_service_account"],
            automountServiceAccountToken=True,
            # The session label admits this pod to the session's sandbox gateway.
            labels={**selector, "heartwood.platform/session": session},
            env=[
                {"name": name, "value": value}
                for name, value in {
                    "HW_QUALIFICATION_OUTPUT": _OUTPUT,
                    "HW_SESSION_NAMESPACE": namespace,
                    **(
                        {"HW_RUNTIME_MANIFESTS": json.dumps(built["runtime_manifests"])}
                        if "runtime_manifests" in built
                        else {}
                    ),
                    "HW_WORKER_IMAGE": built["image_references"]["worker"],
                    "HW_GATEWAY_IMAGE": built["image_references"]["gateway"],
                    "HW_SUPERVISOR_IMAGE": built["image_references"]["supervisor"],
                    "HW_SANDBOX_IMAGE": built["image_references"]["sandbox"],
                    "HW_SYMLINK_WORKSPACE_IMAGE": built["image_references"]["symlink_workspace"],
                    "HW_REPLACEMENT_WORKER_IMAGE": built["image_references"]["replacement_worker"],
                    "HW_OPENSHELL_ENDPOINT": launched["openshell_endpoint"],
                    "HW_PROVIDER_HOST": host,
                    "HW_WORKER_INTERPRETER": built["worker_interpreter"],
                    "OPENHANDS_SUPPRESS_BANNER": "1",
                    "LITELLM_LOCAL_MODEL_COST_MAP": "True",
                }.items()
            ],
            volumeMounts=[
                {"name": "gateway", "mountPath": "/qualification/gateway", "readOnly": True},
                {"name": "fixture", "mountPath": "/qualification/fixture", "readOnly": True},
                {"name": "provider", "mountPath": "/qualification/provider", "readOnly": True},
            ],
            volumes=[
                {
                    "name": "gateway",
                    "secret": {
                        "secretName": launched["gateway_service_account"],
                        "defaultMode": 0o440,
                    },
                },
                {"name": "fixture", "secret": {"secretName": _FIXTURE, "defaultMode": 0o440}},
                {
                    "name": "provider",
                    "secret": {
                        "secretName": _PROVIDER,
                        "defaultMode": 0o440,
                        "items": [
                            {"key": "tls.crt", "path": "server/tls.crt"},
                            {"key": "tls.key", "path": "server/tls.key"},
                            {"key": "ca.crt", "path": "ca.crt"},
                        ],
                    },
                },
            ],
        ),
    )
    cluster.kubectl(
        "wait",
        "--namespace",
        _SESSIONS,
        "--for=condition=Ready",
        "--timeout=300s",
        "pod/" + _CONTROLLER,
    )


def _network_plugin(cluster: Cluster) -> str:
    """Return the image of the cluster's NetworkPolicy plugin, which the cases rely on."""
    plugins = [
        item
        for item in cluster.json("daemonsets", "--namespace=kube-system")["items"]
        if item["metadata"]["name"] in _NETWORK_PLUGINS
    ]
    if not plugins:
        raise RuntimeError("The cluster runs no known NetworkPolicy plugin")
    image: str = plugins[0]["spec"]["template"]["spec"]["containers"][0]["image"]
    return image


def _cluster_record(cluster: Cluster, launched: dict[str, Any], plugin: str) -> dict[str, Any]:
    """Describe the cluster, its network plugin and the session namespace of the cases."""
    nodes = cluster.json("nodes")["items"]
    namespace = launched["namespace"]
    pulls = [
        {"object": event["involvedObject"]["name"], "message": event["message"]}
        for event in cluster.json("events", "--namespace", namespace)["items"]
        if event.get("reason") == "Pulled"
    ]
    return {
        "cluster": cluster.context,
        "kubernetes": json.loads(cluster.kubectl("version", "--output=json"))["serverVersion"][
            "gitVersion"
        ],
        "network_plugin": plugin,
        "nodes": [
            {
                "name": node["metadata"]["name"],
                **{
                    name: node["status"]["nodeInfo"][name]
                    for name in (
                        "operatingSystem",
                        "architecture",
                        "kernelVersion",
                        "osImage",
                        "containerRuntimeVersion",
                        "kubeletVersion",
                    )
                },
            }
            for node in nodes
        ],
        "session": launched["session"],
        "launch_requests": launched["launch_requests"],
        "namespace": namespace,
        "namespace_uid": launched["namespace_uid"],
        "kube_system_uid": launched["kube_system_uid"],
        "gateway_service_account": launched["gateway_service_account"],
        "namespace_labels": cluster.json("namespace", namespace)["metadata"]["labels"],
        "network_policies": sorted(
            item["metadata"]["name"]
            for item in cluster.json("networkpolicies", "--namespace", namespace)["items"]
        ),
        "image_pulls": pulls,
    }


def _retain_scheduling_failures(cluster: Cluster, namespace: str, output: Path) -> None:
    """Record fixed scheduling causes before deleting the session namespace."""
    raw = _output(
        cluster.command(
            "get", "events", "--namespace", namespace, "--request-timeout=5s",
            "--field-selector=reason=FailedScheduling", "--output=json",
        ),
        timeout=10,
    )  # fmt: skip
    records = []
    for event in json.loads(raw)["items"]:
        pod = event["involvedObject"]
        if (
            event["reason"] != "FailedScheduling"
            or event["type"] != "Warning"
            or pod["kind"] != "Pod"
            or pod["namespace"] != namespace
            or not re.fullmatch(
                r"research--(?:probe-[0-9a-f]{12}|hw-[0-9a-f]{16})|hw-staging-[0-9a-f]{32}",
                pod["name"],
            )
        ):
            continue
        causes = re.findall(
            r"insufficient (?:cpu|memory)|unbound immediate persistentvolumeclaims"
            r"|node affinity/selector|untolerated taint|too many pods"
            r"|no available persistent volumes",
            event.get("message", "").lower(),
        )
        records.append(
            {
                "namespace": namespace,
                "name": pod["name"],
                "type": "Warning",
                "message": ", ".join(sorted(set(causes))) or "unclassified scheduling failure",
            }
        )
        if len(records) == 50:
            break
    (output / "worker-scheduling-events.jsonl").write_text(
        "".join(json.dumps(record) + "\n" for record in records), encoding="utf-8"
    )


def _remove(
    cluster: Cluster, namespace: str | None, *, launch_attempted: bool, fixture: bool
) -> bool:
    """Remove the session, and with ``fixture`` the fixture's objects too.

    Report whether the session namespace is gone.
    """
    removed = False
    try:
        if launch_attempted:
            _launch(cluster, "session.delete")
            if namespace is not None:
                # GKE removes the pods and volume claims of a namespace within minutes.
                cluster.kubectl("wait", "--for=delete", "namespace/" + namespace, "--timeout=540s")
                removed = True
    finally:
        if fixture:
            _remove_fixture(cluster)
    return removed


def _remove_fixture(cluster: Cluster, *, keep_launcher: bool = False) -> None:
    """Remove the controller and launcher pods and the objects around them."""
    try:
        cluster.kubectl(
            "delete",
            "--namespace",
            _SESSIONS,
            "--ignore-not-found",
            "--wait=false",
            f"pod/{_CONTROLLER}",
            *([] if keep_launcher else [f"pod/{_LAUNCHER}"]),
            f"service/{_PROVIDER}",
            f"networkpolicy/{_PROVIDER}",
            f"secret/{_PROVIDER}",
            f"secret/{_FIXTURE}",
            f"serviceaccount/{_FIXTURE}",
        )
    finally:
        cluster.kubectl(
            "delete",
            "--ignore-not-found",
            f"clusterrolebinding/{_FIXTURE}",
            f"clusterrole/{_FIXTURE}",
            f"validatingwebhookconfiguration/{_CONFLICT_WEBHOOK}",
        )


def _print_identity(launched: dict[str, Any], built: dict[str, Any]) -> None:
    """Print the session and controller identity as the GKE workflow's variables."""
    account = launched["gateway_service_account"]
    for name, value in (
        ("GKE_SESSION_NAMESPACE", launched["namespace"]),
        ("GKE_GATEWAY_NAMESPACE", _SESSIONS),
        ("GKE_GATEWAY_POD", account),
        ("GKE_GATEWAY_CONTAINER", "gateway"),
        ("GKE_CONTROLLER_NAMESPACE", _SESSIONS),
        ("GKE_CONTROLLER_POD", _CONTROLLER),
        ("GKE_CONTROLLER_CONTAINER", _CONTAINER),
        ("GKE_CONTROLLER_ACCOUNT", account),
        ("GKE_CONTROLLER_IMAGE", built["image_references"]["controller"]),
    ):
        sys.stdout.write(f"{name}={value}\n")
    sys.stdout.flush()


def _announced_directory() -> tuple[int, str]:
    """Read the run directory that the GKE collector announces from standard input.

    The collector checks that the directory does not exist before it announces it, so
    the run creates it only afterwards.
    """
    sys.stdout.write("Enter the run directory that the collector announces: ")
    sys.stdout.flush()
    match = _ANNOUNCED.fullmatch(sys.stdin.readline().strip())
    if match is None:
        raise SystemExit(f"The collector announces a directory {_OUTPUT}/RUN.1")
    return int(match[1]), match[0]


def teardown(arguments: argparse.Namespace) -> None:
    """Remove the session of an interrupted run, the controller and the objects around it.

    An attended run deletes its session itself once its cases end. A run that was stopped
    earlier, such as a cancelled workflow, leaves the session, which is deleted here
    through the launcher while it exists; a session that is gone already counts as removed.
    """
    cluster = Cluster(arguments.context)
    try:
        if cluster.kubectl(
            "get", "pod", _LAUNCHER, "--namespace", _SESSIONS, "--ignore-not-found",
            "--output=name",
        ).strip():  # fmt: skip
            _launch(cluster, "session.delete")
    except BaseException:
        # A retry still needs the launcher. Remove the privileged fixtures now.
        _remove_fixture(cluster, keep_launcher=True)
        raise
    _remove_fixture(cluster)


def run(arguments: argparse.Namespace) -> None:
    """Run the cases in a provisioned session and retain what they observed."""
    native = _native()
    output = arguments.output.resolve()
    built = json.loads((output / "images.json").read_text())
    if arguments.runtime_manifests:
        built["runtime_manifests"] = json.loads(arguments.runtime_manifests.read_text())
    cluster = Cluster(arguments.context)
    server = json.loads(cluster.kubectl("version", "--output=json"))["serverVersion"]
    # The boundary case records the GKE inspection for one attended run, with the node
    # image inventory that the cluster's admission uses.
    if "-gke." in server["gitVersion"] and (
        not arguments.attended or not arguments.runtime_manifests
    ):
        raise SystemExit("A GKE cluster needs --attended and --runtime-manifests")
    # No session is launched on a cluster that does not enforce NetworkPolicy.
    plugin = _network_plugin(cluster)
    host = json.loads(
        _output(
            [
                "docker",
                "info",
                "--format",
                '{"kernel":{{json .KernelVersion}},"os":{{json .OSType}},'
                '"architecture":{{json .Architecture}},"docker_version":{{json .ServerVersion}}}',
            ]
        )
    )
    source = {
        "commit": _output(["git", "-C", str(ROOT), "rev-parse", "HEAD"]).strip(),
        "tree_clean": not _output(["git", "-C", str(ROOT), "status", "--porcelain"]).strip(),
    }
    # The collector accepts only cases of the dispatched commit's unchanged sources.
    if arguments.attended and not source["tree_clean"]:
        raise SystemExit("An attended run needs a clean checkout of the dispatched commit")
    directory, attended, run_id = _OUTPUT, {}, None
    namespace = None
    launch_attempted = False
    completed = False
    record: dict[str, Any] = {}
    returncode = 1
    started = time.monotonic()
    try:
        # Pods of an earlier run that did not finish would keep their old image.
        cluster.kubectl(
            "delete", "--namespace", _SESSIONS, "--ignore-not-found", "--wait",
            f"pod/{_CONTROLLER}", f"pod/{_LAUNCHER}",
        )  # fmt: skip
        # The launcher only sends the launch and deletion requests. The cases share the
        # single node with the platform chart and the session's gateway pod and need its
        # CPU for their pods.
        cluster.apply(
            _pod(_LAUNCHER, built["image_references"]["controller"], "50m"),
        )
        cluster.kubectl(
            "wait", "--namespace", _SESSIONS, "--for=condition=Ready", "--timeout=300s",
            "pod/" + _LAUNCHER,
        )  # fmt: skip
        launch_attempted = True
        launched = _launch(cluster, "session.launch")
        namespace = launched["namespace"]
        # The gateway Pod shares its ServiceAccount's name. Its init container waits
        # for the startup policy probe to be removed before the gateway becomes Ready.
        cluster.kubectl(
            "wait", "--namespace", _SESSIONS, "--for=condition=Ready", "--timeout=300s",
            f"pod/{launched['gateway_service_account']}",
        )  # fmt: skip
        _fixture_objects(cluster, launched, built)
        controller = cluster.command("exec", "--namespace", _SESSIONS, _CONTROLLER, "--")
        if arguments.attended:
            # The collector names the run and its directory once the workflow has checked
            # the controller printed here. The cases write below that directory, and the
            # session receipt plugin records their completion there.
            _print_identity(launched, built)
            run_id, directory = _announced_directory()
            if time.monotonic() - started > _LIFETIME_SECONDS - _SUITE_SECONDS:
                raise SystemExit("The controller ends before the cases could; start a new run")
            attended = {
                "GITHUB_RUN_ID": str(run_id),
                "GITHUB_RUN_ATTEMPT": "1",
                "GITHUB_SHA": source["commit"],
                "HW_QUALIFICATION_OUTPUT": directory,
            }
            _output([*controller, _PYTHON, "-I", "-c", _MAKE_DIRECTORY, directory])
        with (output / "qualification.log").open("w") as log:
            returncode = subprocess.run(
                [
                    *controller,
                    *(
                        ["env", *(f"{name}={value}" for name, value in attended.items())]
                        if attended
                        else []
                    ),
                    _PYTHON,
                    "-I",
                    "-B",
                    "-m",
                    "pytest",
                    "-o",
                    "addopts=",
                    *(
                        [
                            "-o",
                            "pythonpath=/opt/qualification /opt/qualification/tests",
                            "-p",
                            "gke_session_receipt",
                        ]
                        if attended
                        else ["-o", "pythonpath=/opt/qualification"]
                    ),
                    "-p",
                    "no:cacheprovider",
                    "-v",
                    f"--junitxml={directory}/junit.xml",
                    "/opt/qualification/tests/test_worker_kubernetes_integration.py",
                ],
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                check=False,
            ).returncode
        # Private directories hold generated credentials and stay in the pod.
        archive = subprocess.run(
            [
                *controller,
                "tar",
                "--create",
                "--file=-",
                f"--directory={directory}",
                "--exclude=private",
                ".",
            ],
            capture_output=True,
            check=True,
        ).stdout
        with tarfile.open(fileobj=io.BytesIO(archive)) as retained:
            retained.extractall(output, filter="data")
        record = _cluster_record(cluster, launched, plugin)
        (output / "gateway.log").write_text(
            cluster.kubectl("logs", "--namespace", namespace, "openshell-0", "--tail=-1")
        )
        completed = True
    finally:
        if namespace is not None and (not completed or returncode != 0):
            try:
                _retain_scheduling_failures(cluster, namespace, output)
            except BaseException:
                # Diagnostic interruptions must leave the failure and cleanup intact.
                sys.stderr.write("Worker scheduling diagnostics unavailable\n")
        if arguments.attended:
            # The collector reads the attended run's controller after the session is gone.
            sys.stderr.write("The controller stays; remove it with teardown\n")
        try:
            removed = _remove(
                cluster,
                namespace,
                launch_attempted=launch_attempted,
                fixture=not arguments.attended,
            )
        except subprocess.CalledProcessError as error:
            # The evidence records the failed removal; the case error stays the one raised.
            sys.stderr.write(str(error.stderr or ""))
            removed = False
        except BaseException as error:
            if completed:
                raise
            sys.stderr.write(f"Qualification cleanup failed ({type(error).__name__})\n")
            removed = False
    (output / "cluster.json").write_text(json.dumps(record, indent=2) + "\n")
    evidence: dict[str, Any] = {
        "qualification_kind": "synthetic-kubernetes",
        **(
            {
                "workflow_run": {
                    "id": int(os.environ["GITHUB_RUN_ID"]),
                    "attempt": int(os.environ["GITHUB_RUN_ATTEMPT"]),
                }
            }
            if "GITHUB_RUN_ID" in os.environ
            else {}
        ),
        "driver": "openshell-kubernetes",
        "release_version": tomllib.loads((ROOT / "VERSION.toml").read_text())["version"],
        "source": source,
        "started_at": built["started_at"],
        "finished_at": native.timestamp(),
        "invocation": {
            **built["invocation"],
            "context": cluster.context,
            "run_id": run_id,
            "output": str(output),
        },
        "requested_model_profile": None,
        "host": host,
        "cluster": {name: record.get(name) for name in ("kubernetes", "network_plugin", "nodes")},
        "kubernetes_identities": {
            name: record.get(name)
            for name in (
                "session",
                "namespace",
                "namespace_uid",
                "kube_system_uid",
                "gateway_service_account",
            )
        },
        "qualification_sources": built["qualification_sources"],
        "qualification_sources_unchanged": built["qualification_sources"] == _source_hashes(native),
        "images": built["images"],
        "image_references": built["image_references"],
        "image_sources": built["image_sources"],
        "gateway_build": built["gateway_build"],
        "returncode": returncode,
        "session_removed": removed,
        "cases": cases(output / "junit.xml"),
        "platform_requirements": list(KUBERNETES_PLATFORM_REQUIREMENTS),
        "cases_not_run": KUBERNETES_CASES_NOT_RUN,
        "sensitive_data_ready": False,
    }
    evidence["failures"] = failures(evidence)
    evidence["passed"] = not evidence["failures"]
    (output / MANIFEST).write_text(json.dumps(evidence, indent=2) + "\n")
    (output / DRILLS).write_text(json.dumps(drill_results(output), indent=2) + "\n")
    write_checksums(output, KUBERNETES_RETAINED)
    if evidence["failures"]:
        raise RuntimeError(
            "Kubernetes qualification failed: "
            + "; ".join(evidence["failures"])
            + "; inspect qualification.log and junit.xml"
        )


def main() -> None:
    """Prepare images, run the Kubernetes qualification, or remove what an attended run left."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser("images", help=images.__doc__)
    build.add_argument(
        "--published-gateway", help="Use the published gateway and worker references"
    )
    build.add_argument("--worker-image", required=True)
    build.add_argument("--runtime-image", required=True)
    build.add_argument("--gateway-artifacts", required=True, type=Path)
    target = build.add_mutually_exclusive_group(required=True)
    target.add_argument("--cluster", help="Push to the registry of this kind cluster")
    target.add_argument(
        "--registry", help="Push below this registry path, such as REGISTRY/PROJECT/REPOSITORY"
    )
    build.set_defaults(function=images)
    execute = commands.add_parser("run", help=run.__doc__)
    execute.add_argument("--context", required=True, help="kubectl context of the cluster")
    execute.add_argument("--runtime-manifests", type=Path)
    execute.add_argument(
        "--attended",
        action="store_true",
        help="Run the cases for the GKE collector and leave the controller for teardown",
    )
    execute.set_defaults(function=run)
    for command in (build, execute):
        command.add_argument("--output", required=True, type=Path)
    remove = commands.add_parser("teardown", help=teardown.__doc__)
    remove.add_argument("--context", required=True, help="kubectl context of the cluster")
    remove.set_defaults(function=teardown)
    selected = parser.parse_args()
    try:
        selected.function(selected)
    except subprocess.CalledProcessError as error:
        sys.stderr.write(str(error.stderr or ""))
        raise


if __name__ == "__main__":
    main()
