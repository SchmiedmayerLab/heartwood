# This source file is part of the Heartwood open-source project
#
# SPDX-FileCopyrightText: 2026 Stanford University and the project authors (see CONTRIBUTORS.md)
#
# SPDX-License-Identifier: MIT

from __future__ import annotations

import errno
import hashlib
import json
import os
import select
import subprocess
import sys
import textwrap
import time
import tomllib
from collections.abc import Sequence
from pathlib import Path

import pytest

from heartwood.adapters.platform import select_platform_adapter
from heartwood.gateway import (
    ProjectConfig,
    ProjectConfigStore,
    ProjectContext,
    persist_deployment_profile,
)
from heartwood.gateway._project_config import LocalModelSelection


def _write_executable(path: Path, contents: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(contents).lstrip(), encoding="utf-8")
    path.chmod(0o755)


def _write_python_executable(path: Path, contents: str) -> None:
    script = textwrap.dedent(contents).lstrip()
    _write_executable(path, f"#!{sys.executable}\n{script}")


def _write_model_snapshot(root: Path) -> None:
    root.mkdir(parents=True)
    weights = root / "weights.safetensors"
    weights.write_bytes(b"synthetic-carina-model")
    digest = hashlib.sha256(weights.read_bytes()).hexdigest()
    (root / "SHA256SUMS").write_text(f"{digest}  weights.safetensors\n", encoding="utf-8")


def _read_pty(fd: int) -> bytes:
    try:
        return os.read(fd, 65_536)
    except OSError as error:
        if error.errno == errno.EIO:
            return b""
        raise


def _run_with_pty(
    command: tuple[str, ...],
    *,
    cwd: Path,
    env: dict[str, str],
    steps: Sequence[tuple[str | None, str]],
    timeout: float,
) -> subprocess.CompletedProcess[str]:
    """Drive a terminal, writing each step's input only once its marker has been displayed.

    A step whose marker is None is written immediately. A decision such as `/allow` applies
    to the action set the terminal displayed, so it must not be typed before that display.
    """
    master, slave = os.openpty()
    process = subprocess.Popen(
        command,
        cwd=cwd,
        env=env,
        stdin=slave,
        stdout=slave,
        stderr=slave,
        close_fds=True,
    )
    os.close(slave)
    output = bytearray()
    pending = list(steps)
    deadline = time.monotonic() + timeout
    try:
        while process.poll() is None:
            while pending and (
                pending[0][0] is None or pending[0][0] in output.decode(errors="replace")
            ):
                os.write(master, pending.pop(0)[1].encode())
            if time.monotonic() >= deadline:
                process.kill()
                process.wait()
                awaited = pending[0][0] if pending else "process exit"
                raise AssertionError(
                    f"terminal did not reach {awaited!r} within {timeout:g} seconds:\n"
                    + output.decode(errors="replace")
                )
            readable, _, _ = select.select([master], [], [], 0.1)
            if readable:
                chunk = _read_pty(master)
                if not chunk:
                    break
                output.extend(chunk)
        if process.poll() is None:
            process.wait(timeout=max(0.1, deadline - time.monotonic()))
        while True:
            readable, _, _ = select.select([master], [], [], 0)
            if not readable:
                break
            chunk = _read_pty(master)
            if not chunk:
                break
            output.extend(chunk)
    finally:
        os.close(master)
    return subprocess.CompletedProcess(
        command,
        process.returncode,
        stdout=output.decode(errors="replace"),
        stderr="",
    )


def test_read_pty_treats_linux_end_of_file_as_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def raise_end_of_file(_fd: int, _size: int) -> bytes:
        raise OSError(errno.EIO, "synthetic PTY end of file")

    monkeypatch.setattr(os, "read", raise_end_of_file)

    assert _read_pty(1) == b""


def test_read_pty_preserves_unexpected_io_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def raise_bad_descriptor(_fd: int, _size: int) -> bytes:
        raise OSError(errno.EBADF, "synthetic bad descriptor")

    monkeypatch.setattr(os, "read", raise_bad_descriptor)

    with pytest.raises(OSError, match="synthetic bad descriptor"):
        _read_pty(1)


def test_carina_launch_handoff_setup_and_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_root = tmp_path / "agent-project"
    project_root.mkdir()
    project = ProjectContext(project_root)
    project.initialize()
    model_root = project.models_dir / "synthetic-model"
    scratch = tmp_path / "job-scratch"
    home = tmp_path / "home"
    scheduler_bin = tmp_path / "scheduler-bin"
    runtime_root = tmp_path / "runtimes" / "test"
    srun_log = tmp_path / "srun-export.txt"
    _write_model_snapshot(model_root)
    scratch.mkdir()
    home.mkdir(mode=0o700)

    carina_env = {"HEARTWOOD_PLATFORM": "carina"}
    persist_deployment_profile(project, model_source="heartwood", env=carina_env)
    adapter = select_platform_adapter(carina_env)
    ProjectConfigStore(
        project,
        ProjectConfig(
            platform_id="carina",
            policy=adapter.default_policy_profile(),
        ),
    ).select_local_model(
        LocalModelSelection(
            artifact_id="synthetic-model",
            path=str(model_root),
            runtime="vllm",
            model_id="test-model",
            minimum_gpu_count=2,
            minimum_gpu_memory_bytes=1,
            tool_call_parser="hermes",
            tensor_parallel_size=2,
        )
    )

    _write_executable(
        scheduler_bin / "sinfo",
        """
        #!/usr/bin/env bash
        set -euo pipefail
        printf 'dev*|gpu:nvidia_l40s:8|up|512000|128\n'
        """,
    )
    _write_executable(
        scheduler_bin / "srun",
        """
        #!/usr/bin/env bash
        set -euo pipefail
        log="${HEARTWOOD_TEST_SRUN_LOG:?}"
        scratch="${HEARTWOOD_TEST_SCRATCH:?}"
        export_value=""
        workdir=""
        command=()
        while (($#)); do
          case "$1" in
            --chdir=*) workdir="${1#--chdir=}"; shift ;;
            --export=*)
              export_value="${1#--export=}"
              shift
              command=("$@")
              break
              ;;
            *) shift ;;
          esac
        done
        : "${export_value:?missing Slurm export allowlist}"
        : "${workdir:?missing Slurm working directory}"
        ((${#command[@]})) || { echo "missing allocation command" >&2; exit 64; }
        printf '%s\n' "${export_value}" >"${log}"
        clean_environment=()
        IFS=',' read -r -a exports <<<"${export_value}"
        for entry in "${exports[@]}"; do
          if [[ "${entry}" == *=* ]]; then
            clean_environment+=("${entry}")
          elif [[ -n "${!entry-}" ]]; then
            clean_environment+=("${entry}=${!entry}")
          fi
        done
        clean_environment+=(
          "SLURM_JOB_ID=synthetic-job"
          "SLURM_JOB_PARTITION=dev"
          "SLURM_CLUSTER_NAME=carina"
          "LOCAL_SCRATCH_JOB=${scratch}"
          "CUDA_VISIBLE_DEVICES=0,1"
        )
        cd "${workdir}"
        exec env -i "${clean_environment[@]}" "${command[@]}"
        """,
    )
    _write_executable(
        scheduler_bin / "nvidia-smi",
        """
        #!/usr/bin/env bash
        set -euo pipefail
        printf '0, NVIDIA L40S, 46068, 45000, 570.148.08, 8.9\n'
        printf '1, NVIDIA L40S, 46068, 45000, 570.148.08, 8.9\n'
        """,
    )
    heartwood_runtime = runtime_root / "heartwood"
    heartwood_runtime.parent.mkdir(parents=True)
    # Keep the virtual environment's site configuration with its interpreter.
    heartwood_runtime.symlink_to(sys.prefix, target_is_directory=True)
    heartwood_python = heartwood_runtime / "bin" / "python"
    _write_executable(
        runtime_root / "vllm" / "bin" / "python",
        """
        #!/usr/bin/env bash
        set -euo pipefail
        echo '0.27.2rc1.dev77+gac7509e2b.cu129 2.13.0+cu129 12.9'
        """,
    )
    vllm_bin = runtime_root / "vllm" / "bin"
    wrapper = vllm_bin / "heartwood-vllm"
    wrapper.write_bytes((Path(__file__).parents[3] / "images/gpu/heartwood-vllm").read_bytes())
    wrapper.chmod(0o755)
    _write_python_executable(
        vllm_bin / "vllm",
        r"""
        import json
        import os
        import signal
        import sys
        from http.server import BaseHTTPRequestHandler
        from socketserver import ThreadingUnixStreamServer
        from pathlib import Path

        if sys.argv[1:] == ["__heartwood_verify_runtime__"]:
            print("Transformers 5.5.0 integration verified")
            raise SystemExit(0)

        model_id = sys.argv[sys.argv.index("--served-model-name") + 1]
        runtime = Path.cwd() / ".heartwood" / "runtime"
        runtime.mkdir(parents=True, exist_ok=True)
        (runtime / "synthetic-vllm-environment.json").write_text(
            json.dumps(
                {
                    "hf_home": os.environ.get("HF_HOME"),
                    "ld_library_path": os.environ.get("LD_LIBRARY_PATH"),
                    "path": os.environ.get("PATH"),
                    "sampler": os.environ.get("VLLM_USE_FLASHINFER_SAMPLER"),
                    "nccl_p2p_disable": os.environ.get("NCCL_P2P_DISABLE"),
                    "arguments": sys.argv[1:],
                    "secret_present": "HEARTWOOD_TEST_SECRET" in os.environ,
                },
                sort_keys=True,
            ),
            encoding="utf-8",
        )

        class Handler(BaseHTTPRequestHandler):
            call_count = 0

            def do_GET(self):
                if self.path == "/health":
                    payload = b"ok"
                elif self.path == "/v1/models":
                    payload = json.dumps({"data": [{"id": model_id}]}).encode()
                else:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header(
                    "Content-Type",
                    "application/json" if self.path == "/v1/models" else "text/plain",
                )
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_POST(self):
                if self.path != "/v1/chat/completions":
                    self.send_error(404)
                    return
                content_length = int(self.headers.get("Content-Length", "0"))
                budget = json.loads(self.rfile.read(content_length)).get("max_completion_tokens")
                with (runtime / "synthetic-vllm-token-budgets").open("a", encoding="utf-8") as log:
                    log.write(json.dumps(budget if type(budget) is int else None) + "\n")
                type(self).call_count += 1
                (runtime / "synthetic-vllm-call-count").write_text(
                    f"{type(self).call_count}\n",
                    encoding="utf-8",
                )
                if type(self).call_count == 1:
                    arguments = json.dumps(
                        {
                            "command": "create",
                            "path": str(Path.cwd() / "carina-agent-e2e.txt"),
                            "file_text": "carina-agent-e2e-ok\n",
                            "security_risk": "LOW",
                            "summary": "Create the synthetic Carina acceptance file",
                        }
                    )
                    chunks = [
                        {
                            "id": "chatcmpl-carina-tool",
                            "object": "chat.completion.chunk",
                            "created": 1,
                            "model": model_id,
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": {
                                        "role": "assistant",
                                        "tool_calls": [
                                            {
                                                "index": 0,
                                                "id": "call-carina-file",
                                                "type": "function",
                                                "function": {
                                                    "name": "file_editor",
                                                    "arguments": arguments,
                                                },
                                            }
                                        ],
                                    },
                                    "finish_reason": None,
                                }
                            ],
                        },
                        {
                            "id": "chatcmpl-carina-tool",
                            "object": "chat.completion.chunk",
                            "created": 1,
                            "model": model_id,
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": {},
                                    "finish_reason": "tool_calls",
                                }
                            ],
                            "usage": {
                                "prompt_tokens": 32,
                                "completion_tokens": 8,
                                "total_tokens": 40,
                            },
                        },
                    ]
                else:
                    chunks = [
                        {
                            "id": "chatcmpl-carina-finish",
                            "object": "chat.completion.chunk",
                            "created": 2,
                            "model": model_id,
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": {
                                        "role": "assistant",
                                        "content": "The synthetic Carina file was created.",
                                    },
                                    "finish_reason": None,
                                }
                            ],
                        },
                        {
                            "id": "chatcmpl-carina-finish",
                            "object": "chat.completion.chunk",
                            "created": 2,
                            "model": model_id,
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": {},
                                    "finish_reason": "stop",
                                }
                            ],
                            "usage": {
                                "prompt_tokens": 48,
                                "completion_tokens": 8,
                                "total_tokens": 56,
                            },
                        },
                    ]
                body = "".join(
                    f"data: {json.dumps(chunk)}\n\n" for chunk in chunks
                ) + "data: [DONE]\n\n"
                payload = body.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format, *args):
                pass

        def stop(_signum, _frame):
            (runtime / "synthetic-vllm-stopped").write_text("stopped\n", encoding="utf-8")
            raise SystemExit(0)

        signal.signal(signal.SIGTERM, stop)
        socket_path = sys.argv[sys.argv.index("--uds") + 1]
        os.umask(0o077)
        with ThreadingUnixStreamServer(socket_path, Handler) as server:
            server.serve_forever()
        """,
    )
    (runtime_root / "bootstrap" / "bin").mkdir(parents=True)
    (runtime_root / "bootstrap" / "lib").mkdir()

    # A pytest-only path must not shadow the installed SDK in the allocation.
    pytest_imports = tmp_path / "pytest-imports"
    pytest_imports.mkdir()
    (pytest_imports / "openhands.py").write_text("", encoding="utf-8")
    monkeypatch.syspath_prepend(str(pytest_imports))

    env = {
        "HOME": str(home),
        "PATH": f"{scheduler_bin}{os.pathsep}{os.environ['PATH']}",
        "HEARTWOOD_PLATFORM": "carina",
        "HEARTWOOD_TEST_SRUN_LOG": str(srun_log),
        "HEARTWOOD_TEST_SCRATCH": str(scratch),
        "HEARTWOOD_TEST_SECRET": "must-not-cross-allocation",
        "HEARTWOOD_CHECKPOINT_SIGNER_REGISTRY": str(tmp_path / "signers.toml"),
    }
    completed = _run_with_pty(
        (
            str(heartwood_python),
            "-m",
            "heartwood.cli",
            "--session-id",
            "carina-integration",
            "--plain",
            "runtime",
            "start",
            "--yes-request-allocation",
            "--startup-timeout",
            "10",
        ),
        steps=(
            (None, "Create carina-agent-e2e.txt with the exact requested synthetic marker.\n"),
            ("Review 1 action as one OpenHands action set", "/allow\n"),
            ("Action set approved (1 action)", "/replay\n/audit-export\n/exit\n"),
        ),
        timeout=90,
        env=env,
        cwd=project_root,
    )

    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "GPU partition: dev" in completed.stdout
    assert "[1/6] Verify the selected Heartwood-managed model" in completed.stdout
    assert "[6/6] Open session carina-integration" in completed.stdout
    assert "Readiness: ready" in completed.stdout
    assert "recovery-required" not in completed.stdout
    assert "Review 1 action as one OpenHands action set" in completed.stdout
    assert "Action set approved (1 action)" in completed.stdout
    assert "The synthetic Carina file was created." in completed.stdout
    assert (project_root / "carina-agent-e2e.txt").read_text(
        encoding="utf-8"
    ) == "carina-agent-e2e-ok\n"
    audit_export = project.sessions_dir / "carina-integration" / "audit-export.jsonl"
    assert audit_export.is_file()
    assert all(
        json.loads(line)["session_id"] == "carina-integration"
        for line in audit_export.read_text(encoding="utf-8").splitlines()
    )
    assert (project.runtime_dir / "synthetic-vllm-call-count").read_text(encoding="utf-8") == "2\n"
    assert (project.runtime_dir / "synthetic-vllm-token-budgets").read_bytes() == b"4096\n4096\n"
    export_value = srun_log.read_text(encoding="utf-8")
    assert "HEARTWOOD_CHECKPOINT_SIGNER_REGISTRY" in export_value
    assert "HEARTWOOD_HOME" not in export_value
    assert "HEARTWOOD_MODEL_CACHE" not in export_value
    assert "HEARTWOOD_TEST_SECRET" not in export_value
    runtime_environment = json.loads(
        (project.runtime_dir / "synthetic-vllm-environment.json").read_text(encoding="utf-8")
    )
    assert runtime_environment["hf_home"] == str(project.cache_dir / "huggingface")
    assert runtime_environment["ld_library_path"].startswith(
        str(runtime_root / "bootstrap" / "lib")
    )
    assert runtime_environment["sampler"] == "0"
    assert runtime_environment["nccl_p2p_disable"] == "1"
    assert runtime_environment["arguments"].count("--disable-custom-all-reduce") == 1
    context_index = runtime_environment["arguments"].index("--max-model-len")
    assert runtime_environment["arguments"][context_index + 1] == "32768"
    tensor_parallel_index = runtime_environment["arguments"].index("--tensor-parallel-size")
    assert runtime_environment["arguments"][tensor_parallel_index + 1] == "2"
    assert not runtime_environment["secret_present"]
    assert runtime_environment["path"].startswith(str(runtime_root / "bootstrap" / "bin"))
    config = tomllib.loads(project.config_path.read_text(encoding="utf-8"))
    assert config["platform_id"] == "carina"
    assert config["model_source"] == "heartwood"
    assert config["models"]["active_profile"] == "heartwood"
    profile = next(
        profile for profile in config["models"]["profiles"] if profile["profile_id"] == "heartwood"
    )
    assert profile["max_input_tokens"] == 28_672
    assert profile["max_output_tokens"] == 4_096
    assert (project.runtime_dir / "synthetic-vllm-stopped").is_file()
    assert not any(scratch.iterdir())
