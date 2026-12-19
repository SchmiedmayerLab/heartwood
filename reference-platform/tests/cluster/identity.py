# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

"""Researcher sign-in and token exchange against the installed Keycloak.

Requests are sent with curl from a probe pod in heartwood-sessions, the namespace of the
Heartwood gateways. Passwords, client secrets and tokens reach curl through files in the
probe pod, written over standard input and checked, and never on a command line.

The probe reaches Keycloak at its Service. With a public keycloak.url, Keycloak names that
host in its links, redirects and form actions, and the helpers here send each of them to
the Service instead.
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
import time
import warnings
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, quote, urlencode, urljoin, urlsplit, urlunsplit

from kube import PROBE_CA, Cluster

SESSIONS = "heartwood-sessions"
PLATFORM = "heartwood-platform"
CONTROL = "https://heartwood-control.heartwood-platform.svc.cluster.local:8443"
KEYCLOAK = "https://keycloak.heartwood-platform.svc.cluster.local:8443"
REALM = f"{KEYCLOAK}/realms/heartwood/protocol/openid-connect"
FIRST = "6d1f7c0a-51a4-4d0b-9c1e-0c5a6e2f0001"
SECOND = "6d1f7c0a-51a4-4d0b-9c1e-0c5a6e2f0002"
THIRD = "6d1f7c0a-51a4-4d0b-9c1e-0c5a6e2f0003"
FOURTH = "6d1f7c0a-51a4-4d0b-9c1e-0c5a6e2f0004"
EXCHANGE = "urn:ietf:params:oauth:grant-type:token-exchange"
ACCESS_TOKEN = "urn:ietf:params:oauth:token-type:access_token"
# Keycloak's access tokens live five minutes; one closer than this to its expiry is replaced.
_TOKEN_MARGIN_SECONDS = 60
# The CA certificates in the probe pods: the platform CA, which Keycloak and the platform's
# services are verified against, and the cluster CA of the Kubernetes API server.
PLATFORM_CA = "/etc/platform-ca/ca.crt"
CLUSTER_CA = "/etc/cluster-ca/ca.crt"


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
                        {"name": "cluster-ca", "mountPath": "/etc/cluster-ca"},
                    ],
                }
            ],
            "volumes": [
                {"name": "scratch", "emptyDir": {"medium": "Memory"}},
                {"name": "platform-ca", "configMap": {"name": PROBE_CA}},
                # Kubernetes publishes the cluster CA in every namespace.
                {"name": "cluster-ca", "configMap": {"name": "kube-root-ca.crt"}},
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
    cluster: Cluster,
    pod: str,
    *arguments: str,
    text_input: str = "",
    max_time: int = 60,
    cacert: str = PLATFORM_CA,
) -> str:
    """Run curl in the probe pod and return its output.

    Arguments that read standard input (``@-``) read ``text_input`` from a file that
    is written and checked first. The server is verified against ``cacert`` alone.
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
                "--cacert",
                cacert,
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
    cacert: str = PLATFORM_CA,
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
            cacert=cacert,
        )
    text, _, status = output.rpartition("\n")
    try:
        return int(status), json.loads(text)
    except ValueError:
        return int(status), text


# The researcher identifier key and the issuer of the installed chart, read once.
_IDENTIFIERS: dict[str, Any] = {}


def issuer(cluster: Cluster) -> str:
    """Return the issuer of researcher tokens, from the control service's configuration."""
    result = cluster.kubectl(
        "get", f"--namespace={PLATFORM}", "configmap", "heartwood-control", "--output=json"
    )
    assert result.returncode == 0, result.stderr
    configuration = json.loads(json.loads(result.stdout)["data"]["configuration.json"])
    found = configuration["keycloak"]["issuer"]
    assert isinstance(found, str)
    return found


def load_researcher_identifiers(cluster: Cluster) -> None:
    """Read the key and the issuer under which the platform names researchers."""
    key = secret(cluster, PLATFORM, "heartwood-researcher-ids", "key").removesuffix("\n")
    _IDENTIFIERS.update(issuer=issuer(cluster), key=key.encode())


def researcher(subject: str) -> str:
    """Return the researcher identifier that names a subject in paths and URLs."""
    message = f"{_IDENTIFIERS['issuer']}\0{subject}".encode()
    return f"r{hmac.new(_IDENTIFIERS['key'], message, hashlib.sha256).hexdigest()[:32]}"


def in_cluster(url: str) -> str:
    """Return the address at which the probe reaches a URL that Keycloak named.

    Keycloak names the host of the issuer in its links and form actions. With a public
    keycloak.url, that host is served by the Gateway with a certificate that the probe does
    not trust, so a URL at it is sent to Keycloak's Service, where the cookie jar also
    holds Keycloak's cookies. Other URLs are returned unchanged.
    """
    parts = urlsplit(url)
    public = urlsplit(_IDENTIFIERS["issuer"])
    if (parts.scheme, parts.netloc) != (public.scheme, public.netloc):
        return url
    service = urlsplit(KEYCLOAK)
    return urlunsplit((service.scheme, service.netloc, parts.path, parts.query, parts.fragment))


def keycloak_message(page: str) -> str:
    """Return the error or feedback text of a Keycloak page, or else its heading."""
    found = re.findall(
        r'<div id="kc-error-message">(.*?)</div>|<span[^>]*kc-feedback-text[^>]*>(.*?)</span>',
        page,
        re.DOTALL,
    )
    texts = [error or feedback for error, feedback in found]
    if not texts:
        heading = re.search(r'<h1[^>]*id="kc-page-title"[^>]*>(.*?)</h1>', page, re.DOTALL)
        texts = [heading.group(1)] if heading else [page[:400]]
    plain = (html.unescape(re.sub(r"<[^>]+>", " ", text)) for text in texts)
    return "; ".join(" ".join(text.split()) for text in plain)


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


# The most requests that one Keycloak page with its redirects may take.
_KEYCLOAK_REQUESTS = 10


def _keycloak_page(
    cluster: Cluster, pod: str, jar: str, url: str, form: dict[str, str] | None = None
) -> str:
    """Request a Keycloak page with the cookie ``jar`` and follow its redirects by hand.

    Each hop goes to ``in_cluster`` of its URL, so a redirect to a public keycloak.url
    reaches Keycloak's Service with the cookies of the Service's host. A form is sent with
    the first request only, as a browser follows a 302 or 303 after a post with a GET;
    Keycloak answers these flows with neither 307 nor 308, which would repeat the post.
    """
    for _ in range(_KEYCLOAK_REQUESTS):
        target = in_cluster(url)
        output = curl(
            cluster,
            pod,
            "--cookie",
            jar,
            "--cookie-jar",
            jar,
            "--write-out",
            "\n%{redirect_url}",
            *(["--data", "@-"] if form is not None else []),
            target,
            text_input=urlencode(form) if form is not None else "",
        )
        page, _, location = output.rpartition("\n")
        if not location:
            return page
        url = urljoin(target, location)
        form = None
    raise AssertionError(f"Keycloak still redirected after {_KEYCLOAK_REQUESTS} requests")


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
    page = _keycloak_page(cluster, pod, jar, url)
    form = re.search(r'<form[^>]*id="kc-form-login"[^>]*action="([^"]+)"', page)
    if form is not None:
        if password is None:
            password = secret(cluster, PLATFORM, "keycloak-researchers", username)
        page = _keycloak_page(
            cluster,
            pod,
            jar,
            html.unescape(form.group(1)),
            {"username": username, "password": password},
        )
    # A public client asks the researcher to grant the requested scopes; the consent
    # form has a relative action and a hidden code.
    consent = re.search(r'<form[^>]*action="([^"]*login-actions/consent[^"]*)"', page)
    if consent is not None:
        fields = dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)"', page))
        _keycloak_page(
            cluster,
            pod,
            jar,
            urljoin(KEYCLOAK, html.unescape(consent.group(1))),
            {**fields, "accept": "Yes"},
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
        asked = approve_device_code(
            cluster,
            pod,
            grant["verification_uri_complete"],
            jar=jar,
            username=username,
            password=password,
        )
        assert asked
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
    output = curl(
        cluster, pod, "--cookie-jar", jar, "--write-out", "\n%{http_code}", f"{REALM}/auth?{query}"
    )
    page, _, status_text = output.rpartition("\n")
    form = re.search(r'<form[^>]*id="kc-form-login"[^>]*action="([^"]+)"', page)
    assert form is not None, (
        f"Keycloak answered the sign-in of {client_id} with status {status_text} and no "
        f"login form: {keycloak_message(page)}"
    )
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
        in_cluster(html.unescape(form.group(1))),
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


@dataclass(frozen=True)
class IssuedTokens:
    """Service tokens issued together, which are not renewed."""

    # Tokens stay out of the representation, which pytest prints with a failed assertion.
    tokens: dict[str, str] = field(repr=False)

    def __getitem__(self, service: str) -> str:
        return self.tokens[service]


class SessionTokens:
    """A researcher's tokens for platform services, taken at a session's project client.

    Tests that outlast a token's lifetime read each token here when they use it. The
    researcher signs in again and exchanges anew once a token is within a minute of
    its expiry. Each sign-in and exchange runs inside ``around``, such as a launch of a
    stopped session, since the project client has a session's redirect URI only while
    the session is launched.
    """

    def __init__(
        self,
        cluster: Cluster,
        pod: str,
        *,
        username: str,
        client_id: str,
        client_secret: str,
        redirect_uri: str,
        services: tuple[str, ...],
        around: Callable[[], AbstractContextManager[object]] = nullcontext,
    ) -> None:
        self._cluster = cluster
        self._pod = pod
        self._username = username
        self._client_id = client_id
        self._client_secret = client_secret
        self._redirect_uri = redirect_uri
        self._services = services
        self._around = around
        self._tokens = self._take()

    def _take(self) -> dict[str, str]:
        with self._around():
            signed_in = sign_in(
                self._cluster,
                self._pod,
                username=self._username,
                client_id=self._client_id,
                client_secret=self._client_secret,
                redirect_uri=self._redirect_uri,
            )
            tokens = {}
            for service in self._services:
                status, exchanged = exchange(
                    self._cluster,
                    self._pod,
                    client_id=self._client_id,
                    client_secret=self._client_secret,
                    subject_token=signed_in["access_token"],
                    service=service,
                    audience=f"heartwood-{service}",
                )
                assert status == 200, exchanged.get("error_description")
                token = exchanged["access_token"]
                assert isinstance(token, str)
                tokens[service] = token
        return tokens

    def __getitem__(self, service: str) -> str:
        """The token of a service, valid for at least another minute."""
        if claims(self._tokens[service])["exp"] - _TOKEN_MARGIN_SECONDS <= time.time():
            self._tokens = self._take()
        return self._tokens[service]

    def issue(self) -> IssuedTokens:
        """Sign in again now and return a new token of each service, issued together."""
        self._tokens = self._take()
        return IssuedTokens(dict(self._tokens))

    def __repr__(self) -> str:
        # Tokens stay out of the representation, which pytest prints with a failed assertion.
        return f"SessionTokens({self._username}, {self._client_id})"


def console_token(cluster: Cluster, pod: str, username: str = "researcher-one") -> str:
    """Sign a researcher in at the console client and exchange for the control service.

    Each call is a new password sign-in, so the token's sign-in time is recent.
    """
    client_secret = secret(cluster, PLATFORM, "heartwood-console-keycloak", "client-secret")
    signed_in = sign_in(
        cluster,
        pod,
        username=username,
        client_id="heartwood-console",
        client_secret=client_secret,
        redirect_uri=console_redirect(cluster),
        # The console client requires PKCE.
        pkce=True,
    )
    status, answer = exchange(
        cluster,
        pod,
        client_id="heartwood-console",
        client_secret=client_secret,
        subject_token=signed_in["access_token"],
        service="control",
        audience="heartwood-control",
    )
    assert status == 200, answer.get("error_description")
    token = answer["access_token"]
    authorized = claims(token)["azp"]
    assert authorized == "heartwood-console"
    assert isinstance(token, str)
    return token


def reviewed_operation(
    cluster: Cluster, pod: str, token: str, operation: dict[str, Any], *, max_time: int = 60
) -> tuple[int, Any]:
    """Confirm the typed operation that control reviewed with this console token."""
    status, review = request(
        cluster, pod, "POST", f"{CONTROL}/v1/operations/proposals", token, operation
    )
    if status != 200:
        return status, review
    assert review["operation"] == operation
    body = {"operation": operation, "proposal_sha256": review["proposal_sha256"]}
    return request(cluster, pod, "POST", f"{CONTROL}/v1/operations", token, body, max_time=max_time)


def operation(
    cluster: Cluster, pod: str, username: str, kind: str, project: str
) -> tuple[int, Any]:
    """Send a platform operation of a researcher in a project with a new console token."""
    return reviewed_operation(
        cluster,
        pod,
        console_token(cluster, pod, username),
        {"kind": kind, "project": project},
        max_time=300,
    )


def launch(cluster: Cluster, pod: str, username: str, project: str) -> dict[str, Any]:
    """Launch a researcher's session in a project; return the session's launch.

    The launch is read from launch.json in the session's gateway Secret, which the
    control service writes before it answers.
    """
    status, answer = operation(cluster, pod, username, "session.launch", project)
    assert status == 200, answer
    session = answer["session"]
    launched = json.loads(secret(cluster, SESSIONS, f"hw-gw-{session}", "launch.json"))
    assert isinstance(launched, dict)
    assert launched["session"] == session
    return launched


def delete(cluster: Cluster, pod: str, username: str, project: str) -> tuple[int, Any]:
    """Delete a researcher's session in a project; a missing session is answered with 404."""
    return operation(cluster, pod, username, "session.delete", project)
