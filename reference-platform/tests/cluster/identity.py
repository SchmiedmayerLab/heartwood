# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Researcher sign-in and token exchange against the installed Keycloak.

Requests are sent with curl from a probe pod in heartwood-sessions, the namespace of the
Heartwood gateways. Passwords, client secrets and tokens reach curl through files in the
probe pod, written over standard input and checked, and never on a command line.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import re
import secrets
import subprocess
import warnings
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, nullcontext
from typing import Any
from urllib.parse import parse_qs, quote, urlencode, urljoin, urlsplit

from kube import PROBE_CA, Cluster

SESSIONS = "heartwood-sessions"
PLATFORM = "heartwood-platform"
CONTROL = "https://heartwood-control.heartwood-platform.svc.cluster.local:8443"
KEYCLOAK = "https://keycloak.heartwood-platform.svc.cluster.local:8443"
REALM = f"{KEYCLOAK}/realms/heartwood/protocol/openid-connect"
FIRST = "6d1f7c0a-51a4-4d0b-9c1e-0c5a6e2f0001"
SECOND = "6d1f7c0a-51a4-4d0b-9c1e-0c5a6e2f0002"
EXCHANGE = "urn:ietf:params:oauth:grant-type:token-exchange"
ACCESS_TOKEN = "urn:ietf:params:oauth:token-type:access_token"


@contextmanager
def probe(
    cluster: Cluster, name: str, image: str, labels: dict[str, str] | None = None
) -> Iterator[str]:
    """Run a pod with curl in heartwood-sessions, with labels when given."""
    pod = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": name, "namespace": SESSIONS, "labels": labels or {}},
        "spec": {
            "automountServiceAccountToken": False,
            "securityContext": {
                "runAsNonRoot": True,
                "runAsUser": 65534,
                "seccompProfile": {"type": "RuntimeDefault"},
            },
            "containers": [
                {
                    "name": "agnhost",
                    "image": image,
                    "args": ["pause"],
                    "securityContext": {
                        "allowPrivilegeEscalation": False,
                        "capabilities": {"drop": ["ALL"]},
                    },
                    "volumeMounts": [
                        {"name": "scratch", "mountPath": "/scratch"},
                        {"name": "platform-ca", "mountPath": "/etc/platform-ca"},
                    ],
                }
            ],
            "volumes": [
                {"name": "scratch", "emptyDir": {"medium": "Memory"}},
                {"name": "platform-ca", "configMap": {"name": PROBE_CA}},
            ],
        },
    }
    try:
        cluster.apply(pod)
        ready = cluster.kubectl(
            "wait", f"--namespace={SESSIONS}", "--for=condition=Ready", f"pod/{name}"
        )
        assert ready.returncode == 0, ready.stderr
        yield name
    finally:
        cluster.kubectl("delete", f"--namespace={SESSIONS}", f"pod/{name}", "--wait")


@contextmanager
def private_file(
    cluster: Cluster, pod: str, text: str, *, namespace: str = SESSIONS
) -> Iterator[str]:
    """Write ``text`` to a new file that only the probe reads, and remove it after use.

    Data sent to ``kubectl exec`` on standard input can arrive incomplete, so the
    write reports the size it wrote and is repeated until the size matches. Each
    incomplete write is reported as a warning, so a passing run shows whether a
    repetition was needed.
    """
    path = f"/scratch/{secrets.token_hex(8)}.data"
    expected = len(text.encode())
    try:
        for attempt in range(1, 6):
            written = cluster.kubectl(
                "exec",
                "--stdin",
                f"--namespace={namespace}",
                pod,
                "--",
                "sh",
                "-c",
                f"umask 077 && cat > {path} && wc -c < {path}",
                text_input=text,
            )
            if written.returncode == 0 and written.stdout.strip() == str(expected):
                yield path
                return
            warnings.warn(
                f"write {attempt} to the probe was incomplete: exit {written.returncode}, "
                f"expected {expected} bytes",
                stacklevel=2,
            )
        raise AssertionError(f"the probe did not receive {expected} bytes")
    finally:
        removed = cluster.kubectl("exec", f"--namespace={namespace}", pod, "--", "rm", "-f", path)
        if removed.returncode:
            raise AssertionError(
                f"removing {path} from {namespace}/{pod} failed (exit {removed.returncode})"
            )


def curl(
    cluster: Cluster, pod: str, *arguments: str, text_input: str = "", max_time: int = 60
) -> str:
    """Run curl in the probe pod and return its output.

    Arguments that read standard input (``@-``) read ``text_input`` from a file that
    is written and checked first.
    """
    try:
        with private_file(cluster, pod, text_input) if text_input else nullcontext() as path:
            if path is not None:
                arguments = tuple(
                    f"@{path}" if argument == "@-" else argument for argument in arguments
                )
            result = cluster.kubectl(
                "exec",
                f"--namespace={SESSIONS}",
                pod,
                "--",
                "curl",
                "--silent",
                "--show-error",
                # Without URL globbing, curl has no error that repeats the URL.
                "--globoff",
                "--max-time",
                str(max_time),
                # Keycloak is verified against the platform CA alone.
                "--cacert",
                "/etc/platform-ca/ca.crt",
                *arguments,
            )
    except subprocess.TimeoutExpired:
        raise AssertionError("Probe request timed out") from None
    if result.returncode:
        # curl can repeat an argument, such as a URL with a signature or token, verbatim.
        # Option names and short values are kept so that the reason stays readable.
        reason = result.stderr
        for argument in sorted(arguments, key=len, reverse=True):
            if len(argument) >= 4 and not argument.startswith("-"):
                reason = reason.replace(argument, "<argument>")
        reason = re.sub(r"\S+://\S+", "<url>", reason).strip()[-300:]
        raise AssertionError(f"Probe request failed with exit status {result.returncode}: {reason}")
    return result.stdout


def request(
    cluster: Cluster,
    pod: str,
    method: str,
    url: str,
    token: str | None = None,
    body: dict[str, Any] | None = None,
    max_time: int = 60,
) -> tuple[int, Any]:
    """Send a request, with a bearer token and a JSON body when given."""
    headers = ["Accept: application/json, text/event-stream"]
    if token is not None:
        headers.append(f"Authorization: Bearer {token}")
    if body is not None:
        headers.append("Content-Type: application/json")
    # The headers hold the token, so they reach curl through a file that only the
    # probe reads, and the body through another one.
    with private_file(cluster, pod, "\n".join(headers)) as path:
        arguments = ["--request", method, "--header", f"@{path}", "--write-out", "\n%{http_code}"]
        if body is not None:
            arguments += ["--data-binary", "@-"]
        output = curl(
            cluster,
            pod,
            *arguments,
            url,
            text_input="" if body is None else json.dumps(body),
            max_time=max_time,
        )
    text, _, status = output.rpartition("\n")
    try:
        return int(status), json.loads(text)
    except ValueError:
        return int(status), text


def spawner_token(cluster: Cluster) -> str:
    """Return a token of the Hub's ServiceAccount, the spawner, for the control service."""
    result = cluster.kubectl(
        "create", "token", "hub", f"--namespace={PLATFORM}", "--audience=heartwood-control"
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


# The researcher identifier key and the issuer of the installed chart, read once.
_IDENTIFIERS: dict[str, Any] = {}


def load_researcher_identifiers(cluster: Cluster) -> None:
    """Read the key and the issuer under which the platform names researchers."""
    result = cluster.kubectl(
        "get", f"--namespace={PLATFORM}", "configmap", "heartwood-hub", "--output=json"
    )
    assert result.returncode == 0, result.stderr
    settings = json.loads(json.loads(result.stdout)["data"]["settings.json"])
    key = secret(cluster, PLATFORM, "heartwood-researcher-ids", "key").removesuffix("\n")
    _IDENTIFIERS.update(issuer=settings["issuer"], key=key.encode())


def researcher(subject: str) -> str:
    """Return the researcher identifier that names a subject in paths and URLs."""
    message = f"{_IDENTIFIERS['issuer']}\0{subject}".encode()
    return f"r{hmac.new(_IDENTIFIERS['key'], message, hashlib.sha256).hexdigest()[:32]}"


def launch_url(subject: str, project: str) -> str:
    return f"{CONTROL}/v1/researchers/{researcher(subject)}/projects/{project}/launch"


def secret(cluster: Cluster, namespace: str, name: str, key: str) -> str:
    result = cluster.kubectl("get", f"--namespace={namespace}", "secret", name, "--output=json")
    assert result.returncode == 0, result.stderr
    return base64.b64decode(json.loads(result.stdout)["data"][key]).decode()


def console_redirect(cluster: Cluster) -> str:
    """Return the redirect URI of the console client, from the installed realm."""
    result = cluster.kubectl(
        "get", f"--namespace={PLATFORM}", "configmap", "keycloak-realm", "--output=json"
    )
    assert result.returncode == 0, result.stderr
    realm = json.loads(json.loads(result.stdout)["data"]["heartwood-realm.json"])
    (client,) = [item for item in realm["clients"] if item["clientId"] == "heartwood-console"]
    (redirect,) = client["redirectUris"]
    assert isinstance(redirect, str)
    return redirect


def claims(token: str) -> dict[str, Any]:
    """Return the claims of a token without verifying it."""
    payload = token.split(".")[1]
    decoded = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    assert isinstance(decoded, dict)
    return decoded


def token_request(
    cluster: Cluster,
    pod: str,
    form: dict[str, str],
    *,
    endpoint: str = "token",
    basic: tuple[str, str] | None = None,
    realm_endpoint: str | None = None,
) -> tuple[int, dict[str, Any]]:
    """Send a form to an endpoint of the realm, or to ``realm_endpoint`` when given.

    With ``basic``, the client authenticates with HTTP Basic, as the gateway does, and
    the header reaches curl through a file that only the probe reads.
    """
    arguments = ["--data", "@-", "--write-out", "\n%{http_code}"]
    with ExitStack() as files:
        if basic is not None:
            credentials = base64.b64encode(
                f"{quote(basic[0], safe='')}:{quote(basic[1], safe='')}".encode()
            ).decode()
            path = files.enter_context(
                private_file(cluster, pod, f"Authorization: Basic {credentials}")
            )
            arguments += ["--header", f"@{path}"]
        url = realm_endpoint or f"{REALM}/{endpoint}"
        output = curl(cluster, pod, *arguments, url, text_input=urlencode(form))
    text, _, status = output.rpartition("\n")
    body = json.loads(text)
    assert isinstance(body, dict)
    return int(status), body


def approve_device_code(
    cluster: Cluster,
    pod: str,
    url: str,
    *,
    jar: str,
    username: str,
    password: str | None = None,
) -> bool:
    """Confirm a device code at its verification URL in the browser with the cookie ``jar``.

    A browser with a live Keycloak session confirms it without the password. Returns
    whether Keycloak asked for the password.
    """
    cookies = ("--cookie", jar, "--cookie-jar", jar, "--location")
    page = curl(cluster, pod, *cookies, url)
    form = re.search(r'<form[^>]*id="kc-form-login"[^>]*action="([^"]+)"', page)
    if form is not None:
        if password is None:
            password = secret(cluster, PLATFORM, "keycloak-researchers", username)
        page = curl(
            cluster,
            pod,
            *cookies,
            "--data",
            "@-",
            html.unescape(form.group(1)),
            text_input=urlencode({"username": username, "password": password}),
        )
    # A public client asks the researcher to grant the requested scopes; the consent
    # form has a relative action and a hidden code.
    consent = re.search(r'<form[^>]*action="([^"]*login-actions/consent[^"]*)"', page)
    if consent is not None:
        fields = dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)"', page))
        curl(
            cluster,
            pod,
            *cookies,
            "--data",
            "@-",
            urljoin(KEYCLOAK, html.unescape(consent.group(1))),
            text_input=urlencode({**fields, "accept": "Yes"}),
        )
    return form is not None


def device_sign_in(
    cluster: Cluster, pod: str, *, username: str, scope: str, password: str | None = None
) -> dict[str, Any]:
    """Sign a researcher in with the device authorization grant of the command line client.

    The researcher approves the code in a browser, here curl with a cookie jar, and the
    command line client polls the token endpoint as ``heartwood identity token`` does.
    """
    status, grant = token_request(
        cluster, pod, {"client_id": "heartwood-cli", "scope": scope}, endpoint="auth/device"
    )
    assert status == 200, grant.get("error")
    jar = f"/scratch/{secrets.token_hex(8)}.cookies"
    try:
        # A browser without a Keycloak session asks for the password.
        assert approve_device_code(
            cluster,
            pod,
            grant["verification_uri_complete"],
            jar=jar,
            username=username,
            password=password,
        )
    finally:
        cluster.kubectl("exec", f"--namespace={SESSIONS}", pod, "--", "rm", "-f", jar)
    status, tokens = token_request(
        cluster,
        pod,
        {
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            "device_code": grant["device_code"],
            "client_id": "heartwood-cli",
        },
    )
    assert status == 200, tokens.get("error")
    return tokens


def sign_in(
    cluster: Cluster,
    pod: str,
    *,
    username: str,
    client_id: str,
    client_secret: str,
    redirect_uri: str,
    password: str | None = None,
    pkce: bool = False,
) -> dict[str, Any]:
    """Sign a researcher in with the authorization code flow, as a browser would.

    With ``pkce``, the sign-in sends an S256 code challenge and redeems the code with its
    verifier, as a client that requires PKCE must. Returns the token response of the
    client, or the page that Keycloak answered the sign-in form with when it issued no
    code.
    """
    jar = f"/scratch/{secrets.token_hex(8)}.cookies"
    state = secrets.token_urlsafe(16)
    verifier = secrets.token_urlsafe(48)
    parameters = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": "openid",
        "state": state,
    }
    if pkce:
        digest = hashlib.sha256(verifier.encode()).digest()
        parameters["code_challenge"] = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
        parameters["code_challenge_method"] = "S256"
    query = urlencode(parameters)
    page = curl(cluster, pod, "--cookie-jar", jar, f"{REALM}/auth?{query}")
    form = re.search(r'<form[^>]*id="kc-form-login"[^>]*action="([^"]+)"', page)
    assert form is not None, page[:400]
    if password is None:
        password = secret(cluster, PLATFORM, "keycloak-researchers", username)
    answer = curl(
        cluster,
        pod,
        "--cookie",
        jar,
        "--cookie-jar",
        jar,
        "--data",
        "@-",
        "--write-out",
        "\n%{redirect_url}",
        html.unescape(form.group(1)),
        text_input=urlencode({"username": username, "password": password}),
    )
    cluster.kubectl("exec", f"--namespace={SESSIONS}", pod, "--", "rm", "-f", jar)
    body, _, redirect = answer.rpartition("\n")
    if not redirect.startswith(redirect_uri):
        return {"error": "no-code", "page": body}
    returned = parse_qs(urlsplit(redirect).query)
    assert returned["state"] == [state]
    status, tokens = token_request(
        cluster,
        pod,
        {
            "grant_type": "authorization_code",
            "code": returned["code"][0],
            "redirect_uri": redirect_uri,
            "client_id": client_id,
            "client_secret": client_secret,
            **({"code_verifier": verifier} if pkce else {}),
        },
    )
    assert status == 200, tokens.get("error")
    return tokens


def exchange(
    cluster: Cluster,
    pod: str,
    *,
    client_id: str,
    client_secret: str,
    subject_token: str,
    service: str | None,
    audience: str | None = None,
    basic: bool = False,
) -> tuple[int, dict[str, Any]]:
    """Exchange a researcher token for a token of one platform service.

    The client authenticates in the form, or with HTTP Basic as the gateway does.
    """
    form = {
        "grant_type": EXCHANGE,
        **({} if basic else {"client_id": client_id, "client_secret": client_secret}),
        "subject_token": subject_token,
        "subject_token_type": ACCESS_TOKEN,
        "requested_token_type": ACCESS_TOKEN,
    }
    if service is not None:
        form["scope"] = f"svc-{service}"
    if audience is not None:
        form["audience"] = audience
    return token_request(cluster, pod, form, basic=(client_id, client_secret) if basic else None)
