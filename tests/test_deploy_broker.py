from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import pathlib
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "deploy" / "llm_proxy_deploy.py"


def load_broker():
    spec = importlib.util.spec_from_file_location("llm_proxy_deploy", MODULE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def healthy_runtime() -> dict:
    return {
        "Config": {
            "Env": [
                "LLM_PROXY_SHARED_SECRET=secret",
                "MC_BASE_URL=http://model-connector-model-connector-1:3900",
                "MC_API_KEY=secret",
                "LANGFUSE_OTLP_ENDPOINT=",
                "LANGFUSE_OTLP_HEADERS=",
                "PATH=/usr/local/bin:/usr/bin:/bin",
            ],
        },
        "HostConfig": {
            "Privileged": False,
            "NetworkMode": "code_default",
            "ReadonlyRootfs": False,
            "RestartPolicy": {"Name": "unless-stopped"},
            "PortBindings": {
                "4000/tcp": [{"HostIp": "127.0.0.1", "HostPort": "4000"}],
            },
        },
        "Mounts": [],
        "NetworkSettings": {
            "Networks": {
                "code_default": {},
                "model-connector_default": {},
            },
        },
        "State": {"Running": True, "Health": {"Status": "healthy"}},
        "Image": "sha256:" + "1" * 64,
    }


def test_exact_release_and_digest_validation() -> None:
    broker = load_broker()

    assert broker.validate_release("a" * 40) == "a" * 40
    assert (
        broker.validate_image_digest("sha256:" + "b" * 64)
        == "ghcr.io/arcanada-one/arcanada-llm-proxy@sha256:" + "b" * 64
    )
    with pytest.raises(ValueError):
        broker.validate_release("main")
    with pytest.raises(ValueError):
        broker.validate_image_digest("latest")
    with pytest.raises(ValueError):
        broker.validate_image_digest("sha256:" + "B" * 64)


def test_deploy_capability_is_exact_stdin_value_and_constant_time_hash() -> None:
    broker = load_broker()
    capability = "a" * 64
    expected_hash = broker.hashlib.sha256(capability.encode()).hexdigest()

    broker.verify_deploy_capability(io.StringIO(f"{capability}\n"), expected_hash)

    for supplied in ("", "b" * 64 + "\n", capability, capability.upper() + "\n"):
        with pytest.raises(broker.DeployError, match="deploy capability rejected") as error:
            broker.verify_deploy_capability(io.StringIO(supplied), expected_hash)
        assert capability not in str(error.value)
        if supplied.strip():
            assert supplied.strip() not in str(error.value)


def run_bootstrap_capability_hash(capability_file: pathlib.Path) -> subprocess.CompletedProcess[str]:
    bootstrap = (ROOT / "deploy" / "root-bootstrap.sh").read_text()
    start = bootstrap.index('capability_sha="$(')
    end = bootstrap.index('\n[[ "$capability_sha"', start)
    # Execute only the bootstrap hash assignment, with its remote shell simulated locally.
    remote_stdout = capability_file.with_name("remote-stdout")
    result = subprocess.run(
        [
            "/bin/bash",
            "-c",
            'set -euo pipefail\n'
            'capability_file="$1"\n'
            'remote_stdout="$2"\n'
            'ssh_target=synthetic-host\n'
            'ssh() { /bin/bash -c "$3" | tee "$remote_stdout"; }\n'
            f"{bootstrap[start:end]}\n"
            'printf "%s\\n" "$capability_sha"',
            "bootstrap-hash",
            str(capability_file),
            str(remote_stdout),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert remote_stdout.read_bytes() == result.stdout.encode()
    return result


def test_bootstrap_capability_hash_matches_workflow_stream(tmp_path: pathlib.Path) -> None:
    broker = load_broker()
    capability = "a" * 64
    capability_file = tmp_path / "deploy capability"
    capability_file.write_bytes(f"{capability}\n".encode("ascii"))

    result = run_bootstrap_capability_hash(capability_file)
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    digest = result.stdout.removesuffix("\n")

    def workflow_stream(value: str) -> io.StringIO:
        output = subprocess.check_output(["printf", "%s\n", value], text=True)
        return io.StringIO(output)

    broker.verify_deploy_capability(workflow_stream(capability), digest)
    with pytest.raises(broker.DeployError, match="deploy capability rejected"):
        broker.verify_deploy_capability(workflow_stream("b" * 64), digest)


@pytest.mark.parametrize(
    "contents",
    [
        b"",
        b"a" * 62 + b"\n",
        b"a" * 64,
        b"a" * 64 + b"\n\n",
        b"z" * 64 + b"\n",
        b"A" * 64 + b"\n",
        b"a" * 64 + b"\0",
        b"\n" + b"a" * 64,
        b"\n" + b"a" * 64 + b"\n",
        b"a" * 64 + b"\r",
    ],
    ids=(
        "empty",
        "63-bytes",
        "no-newline",
        "66-bytes",
        "non-hex",
        "uppercase",
        "nul",
        "leading-lf",
        "leading-and-trailing-lf",
        "trailing-cr",
    ),
)
def test_bootstrap_capability_hash_refuses_malformed_file(
    tmp_path: pathlib.Path, contents: bytes
) -> None:
    capability_file = tmp_path / "deploy-capability"
    capability_file.write_bytes(contents)

    result = run_bootstrap_capability_hash(capability_file)

    assert result.returncode != 0
    assert result.stdout == result.stderr == ""


@pytest.mark.parametrize("file_type", ("missing", "directory", "symlink"))
def test_bootstrap_capability_hash_refuses_unsafe_file_type(
    tmp_path: pathlib.Path, file_type: str
) -> None:
    capability_file = tmp_path / "deploy-capability"
    if file_type == "directory":
        capability_file.mkdir()
    elif file_type == "symlink":
        target = tmp_path / "target"
        target.write_bytes(b"a" * 64 + b"\n")
        capability_file.symlink_to(target)

    result = run_bootstrap_capability_hash(capability_file)

    assert result.returncode != 0
    assert result.stdout == result.stderr == ""


@pytest.mark.parametrize(
    ("command_name", "arguments"),
    [
        ("deploy", ["a" * 40, "sha256:" + "b" * 64, "123", "345-2"]),
        ("commit", ["a" * 40]),
        ("rollback", ["a" * 40]),
        ("commit", ["a" * 40, "345-2"]),
        ("rollback", ["a" * 40, "345-2"]),
    ],
)
def test_every_runner_invokable_mutator_requires_capability_before_action(
    monkeypatch: pytest.MonkeyPatch,
    command_name: str,
    arguments: list[str],
) -> None:
    broker = load_broker()
    checked: list[str] = []

    def reject_capability() -> None:
        checked.append("capability")
        raise broker.DeployError("expected capability stop")

    monkeypatch.setattr(broker, "require_deploy_capability", reject_capability)
    monkeypatch.setattr(
        broker,
        "deploy_lock",
        lambda: pytest.fail("mutation started before capability validation"),
    )

    with pytest.raises(broker.DeployError, match="expected capability stop"):
        getattr(broker, command_name)(*arguments)

    assert checked == ["capability"]


def test_runtime_topology_is_fail_closed() -> None:
    broker = load_broker()

    broker.validate_runtime_topology(healthy_runtime())

    for mutate in (
        lambda value: value["HostConfig"].update(Privileged=True),
        lambda value: value["HostConfig"]["PortBindings"]["4000/tcp"][0].update(HostIp="0.0.0.0"),
        lambda value: value["NetworkSettings"]["Networks"].pop("model-connector_default"),
        lambda value: value["Mounts"].append(
            {"Source": "/run/docker.sock", "Destination": "/run/docker.sock"}
        ),
    ):
        document = healthy_runtime()
        mutate(document)
        with pytest.raises(broker.DeployError):
            broker.validate_runtime_topology(document)


def test_environment_projection_rejects_duplicate_or_unknown_names() -> None:
    broker = load_broker()

    projected = broker.project_runtime_environment(healthy_runtime()["Config"]["Env"])
    assert projected["MC_BASE_URL"].startswith("http://model-connector-")
    assert set(projected) == {
        "LANGFUSE_OTLP_ENDPOINT",
        "LANGFUSE_OTLP_HEADERS",
        "LLM_PROXY_ALLOWED_NETWORKS",
        "LLM_PROXY_SHARED_SECRET",
        "MC_API_KEY",
        "MC_BASE_URL",
    }

    with pytest.raises(ValueError):
        broker.project_runtime_environment(["MC_API_KEY=a", "MC_API_KEY=b"])
    with pytest.raises(broker.DeployError):
        broker.project_runtime_environment(healthy_runtime()["Config"]["Env"] + ["UNREVIEWED_SECRET=value"])
    # #6519: the unused force-route knob is no longer a reviewed name.
    with pytest.raises(broker.DeployError):
        broker.project_runtime_environment(
            healthy_runtime()["Config"]["Env"] + ["LLM_PROXY_FORCE_ROUTE=codex"]
        )


def test_watchdog_decision_and_rollback_name_are_deterministic() -> None:
    broker = load_broker()

    assert broker.watchdog_decision(committed=False, healthy=True, now=99, deadline=100) == "wait"
    assert broker.watchdog_decision(committed=False, healthy=False, now=99, deadline=100) == "rollback"
    assert broker.watchdog_decision(committed=False, healthy=True, now=100, deadline=100) == "rollback"
    assert broker.watchdog_decision(committed=True, healthy=False, now=101, deadline=100) == "committed"
    assert (
        broker.rollback_container_name("0123456789abcdef" + "0" * 24)
        == "arcanada-llm-proxy-rollback-0123456789ab"
    )


def test_image_provenance_requires_both_release_labels() -> None:
    broker = load_broker()
    release = "c" * 40

    broker.validate_image_provenance(
        {
            "Config": {
                "Labels": {
                    "org.opencontainers.image.revision": release,
                    "io.arcanada.release_sha": release,
                }
            }
        },
        release,
    )
    with pytest.raises(broker.DeployError):
        broker.validate_image_provenance(
            {
                "Config": {
                    "Labels": {
                        "org.opencontainers.image.revision": release,
                    }
                }
            },
            release,
        )


def test_failed_pre_cutover_never_removes_the_live_container(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broker = load_broker()
    release = "d" * 40
    state = {
        "release_sha": release,
        "rollback_container": broker.rollback_container_name(release),
        "status": "preparing",
    }
    writes: list[dict] = []
    stopped_timers: list[str] = []

    monkeypatch.setattr(broker, "container_exists", lambda name: name == broker.CONTAINER)
    monkeypatch.setattr(broker, "stop_timer", stopped_timers.append)
    monkeypatch.setattr(
        broker,
        "atomic_json",
        lambda _path, value: writes.append(dict(value)),
    )
    monkeypatch.setattr(
        broker,
        "rollback_locked",
        lambda *_args: pytest.fail("rollback must not run before rename succeeds"),
    )

    broker.recover_after_deploy_error(release, state)

    assert writes[-1]["status"] == "failed_pre_cutover"
    assert stopped_timers == [release]


def test_failed_post_rename_uses_the_retained_container(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broker = load_broker()
    release = "e" * 40
    backup = broker.rollback_container_name(release)
    state = {
        "release_sha": release,
        "rollback_container": backup,
        "status": "preparing",
    }
    calls: list[str] = []

    monkeypatch.setattr(broker, "container_exists", lambda name: name == backup)
    monkeypatch.setattr(
        broker,
        "rollback_locked",
        lambda _release, _state: calls.append("rollback"),
    )

    broker.recover_after_deploy_error(release, state)

    assert calls == ["rollback"]


def test_rollback_never_deletes_candidate_without_verified_backup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broker = load_broker()
    release = "f" * 40
    state = {
        "old_image_id": "sha256:" + "1" * 64,
        "release_sha": release,
        "rollback_container": broker.rollback_container_name(release),
        "status": "deployed",
    }
    commands: list[list[str]] = []

    monkeypatch.setattr(broker, "container_exists", lambda name: name == broker.CONTAINER)
    monkeypatch.setattr(broker, "command", lambda args, **_kwargs: commands.append(list(args)))

    with pytest.raises(broker.DeployError, match="rollback container is unavailable"):
        broker.rollback_locked(release, state)

    assert commands == []


def test_rollback_rejects_backup_image_mismatch_before_candidate_delete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broker = load_broker()
    release = "f" * 40
    backup = broker.rollback_container_name(release)
    state = {
        "old_image_id": "sha256:" + "1" * 64,
        "release_sha": release,
        "rollback_container": backup,
        "status": "deployed",
    }
    commands: list[list[str]] = []

    monkeypatch.setattr(broker, "container_exists", lambda _name: True)
    monkeypatch.setattr(
        broker,
        "inspect_container",
        lambda _name=broker.CONTAINER: {"Image": "sha256:" + "2" * 64},
    )
    monkeypatch.setattr(broker, "command", lambda args, **_kwargs: commands.append(list(args)))
    monkeypatch.setattr(broker, "wait_for_health", lambda: True)

    with pytest.raises(broker.DeployError, match="rollback image identity"):
        broker.rollback_locked(release, state)

    assert commands == []


def test_rollback_timer_stops_only_after_old_image_is_healthy_and_recorded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broker = load_broker()
    release = "f" * 40
    backup = broker.rollback_container_name(release)
    old_image = "sha256:" + "1" * 64
    state = {
        "old_image_id": old_image,
        "release_sha": release,
        "rollback_container": backup,
        "status": "deployed",
    }
    events: list[str] = []

    monkeypatch.setattr(broker, "container_exists", lambda _name: True)

    def inspect(name: str = broker.CONTAINER) -> dict:
        if name == backup:
            return {"Image": old_image}
        restored = healthy_runtime()
        restored["Image"] = old_image
        return restored

    monkeypatch.setattr(broker, "inspect_container", inspect)
    monkeypatch.setattr(
        broker,
        "command",
        lambda args, **_kwargs: events.append(f"command:{' '.join(args)}"),
    )
    monkeypatch.setattr(
        broker,
        "wait_for_health",
        lambda: events.append("healthy") or True,
    )
    monkeypatch.setattr(
        broker,
        "atomic_json",
        lambda *_args: events.append(f"state:{state['status']}"),
    )
    monkeypatch.setattr(
        broker,
        "stop_timer",
        lambda _release: events.append("timer-stopped"),
    )

    broker.rollback_locked(release, state)

    assert state["status"] == "rolled_back"
    assert events.index("healthy") < events.index("state:rolled_back")
    assert events.index("state:rolled_back") < events.index("timer-stopped")


def test_failed_restore_keeps_watchdog_enabled_and_next_tick_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broker = load_broker()
    release = "f" * 40
    backup = broker.rollback_container_name(release)
    old_image = "sha256:" + "1" * 64
    state = {
        "old_image_id": old_image,
        "release_sha": release,
        "rollback_container": backup,
        "status": "deployed",
    }
    first_attempt = True
    timer_stops: list[str] = []

    def exists(name: str) -> bool:
        return name == broker.CONTAINER or (first_attempt and name == backup)

    def inspect(name: str = broker.CONTAINER) -> dict:
        if name == backup:
            return {"Image": old_image}
        restored = healthy_runtime()
        restored["Image"] = old_image
        return restored

    monkeypatch.setattr(broker, "container_exists", exists)
    monkeypatch.setattr(broker, "inspect_container", inspect)
    monkeypatch.setattr(broker, "command", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(broker, "atomic_json", lambda *_args: None)
    monkeypatch.setattr(broker, "stop_timer", timer_stops.append)
    monkeypatch.setattr(broker, "wait_for_health", lambda: not first_attempt)

    with pytest.raises(broker.DeployError, match="failed its health gate"):
        broker.rollback_locked(release, state)

    assert state["status"] == "restoring"
    assert timer_stops == []

    first_attempt = False
    broker.rollback_locked(release, state)

    assert state["status"] == "rolled_back"
    assert timer_stops == [release]


def test_watchdog_recovers_safely_when_cutover_never_renamed_current(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broker = load_broker()
    release = "a" * 40
    state = {
        "committed": False,
        "deadline": 1,
        "release_sha": release,
        "rollback_container": broker.rollback_container_name(release),
        "status": "preparing",
    }
    recovered: list[str] = []

    monkeypatch.setattr(broker, "deploy_lock", contextlib.nullcontext)
    monkeypatch.setattr(broker, "load_release", lambda _release: state)
    monkeypatch.setattr(broker, "local_health_ok", lambda: True)
    monkeypatch.setattr(broker.time, "time", lambda: 2)
    monkeypatch.setattr(
        broker,
        "recover_after_deploy_error",
        lambda requested, _state: recovered.append(requested),
    )
    monkeypatch.setattr(
        broker,
        "rollback_locked",
        lambda *_args: pytest.fail("watchdog must use phase-aware recovery"),
    )

    broker.watchdog(release)

    assert recovered == [release]


def test_deploy_arms_watchdog_before_destructive_rename(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    broker = load_broker()
    release = "b" * 40
    digest = "sha256:" + "c" * 64
    calls: list[list[str]] = []

    monkeypatch.setattr(broker, "deploy_lock", contextlib.nullcontext)
    monkeypatch.setattr(broker, "require_deploy_capability", lambda: None)
    monkeypatch.setattr(broker, "preflight", lambda: None)
    monkeypatch.setattr(broker, "release_path", lambda _release: tmp_path / "release.json")
    monkeypatch.setattr(broker, "environment_path", lambda _release: tmp_path / "release.env")
    monkeypatch.setattr(broker, "container_exists", lambda _name: False)
    monkeypatch.setattr(broker, "inspect_container", healthy_runtime)
    monkeypatch.setattr(
        broker,
        "inspect_image",
        lambda _image: {
            "Config": {
                "Labels": {
                    "org.opencontainers.image.revision": release,
                    "io.arcanada.release_sha": release,
                }
            }
        },
    )
    monkeypatch.setattr(broker, "atomic_environment", lambda *_args: None)
    monkeypatch.setattr(broker, "atomic_json", lambda *_args: None)
    monkeypatch.setattr(
        broker,
        "candidate_create_command",
        lambda *_args: ["/usr/bin/docker", "container", "create", "candidate"],
    )
    monkeypatch.setattr(broker, "wait_for_health", lambda: True)
    monkeypatch.setattr(broker, "command", lambda args, **_kwargs: calls.append(list(args)))
    monkeypatch.setattr(broker, "health", lambda _release: None)

    broker.deploy(release, digest, "123", "345-2")

    watchdog_start = [
        broker.SYSTEMCTL,
        "enable",
        "--now",
        broker.timer_unit(release),
    ]
    destructive_rename = [
        broker.DOCKER,
        "container",
        "rename",
        broker.CONTAINER,
        broker.rollback_container_name(release),
    ]
    assert calls.index(watchdog_start) < calls.index(destructive_rename)


def test_candidate_command_has_only_reviewed_runtime_surfaces() -> None:
    broker = load_broker()
    image = "ghcr.io/arcanada-one/arcanada-llm-proxy@sha256:" + "f" * 64
    env_path = pathlib.Path("/var/lib/arcanada-llm-proxy-deploy/releases/test.env")

    command = broker.candidate_create_command(image, env_path)

    assert command[:4] == [
        "/usr/bin/docker",
        "container",
        "create",
        "--name",
    ]
    assert command[-1] == image
    assert f"LLM_PROXY_IMAGE_DIGEST={image.split('@')[1]}" in command
    assert ["--publish", "127.0.0.1:4000:4000"] == command[
        command.index("--publish") : command.index("--publish") + 2
    ]
    assert ["--network", "code_default"] == command[
        command.index("--network") : command.index("--network") + 2
    ]
    assert "--volume" not in command
    assert "/run/docker.sock" not in command
    # #6519: bounded json-file logs on every candidate.
    assert ["--log-driver", "json-file"] == command[
        command.index("--log-driver") : command.index("--log-driver") + 2
    ]
    log_opts = [command[i + 1] for i, part in enumerate(command) if part == "--log-opt"]
    assert log_opts == ["max-size=10m", "max-file=3"]


@pytest.mark.parametrize(("committed", "activation", "mutates"), [
    (True, "345-1", False),
    (True, "345-2", False),
    (False, "345-1", False),
    (False, "345-2", True),
])
def test_workflow_rollback_binds_pending_state_to_activation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path,
    committed: bool, activation: str, mutates: bool,
) -> None:
    broker = load_broker()
    release = "a" * 40
    record = tmp_path / "release.json"
    record.touch()
    state = {
        "release_sha": release, "activation_id": activation,
        "committed": committed, "status": "committed" if committed else "deployed",
        "image": f"{broker.IMAGE_REPOSITORY}@sha256:" + "b" * 64,
    }
    monkeypatch.setattr(broker, "deploy_lock", contextlib.nullcontext)
    monkeypatch.setattr(broker, "require_deploy_capability", lambda: None)
    monkeypatch.setattr(broker, "preflight", lambda: None)
    monkeypatch.setattr(broker, "release_path", lambda _release: record)
    monkeypatch.setattr(broker, "load_release", lambda _release: state)
    monkeypatch.setattr(broker, "command", lambda *_a, **_k: pytest.fail("unexpected Docker mutation"))
    if committed:
        broker.deploy(release, "sha256:" + "b" * 64, "123", "345-2")
    restored = []
    monkeypatch.setattr(broker, "recover_after_deploy_error", lambda *_: restored.append(release))
    broker.rollback(release, "345-2")
    assert restored == ([release] if mutates else [])


def test_finalization_refuses_watchdog_rollback_after_successful_health(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path,
) -> None:
    broker = load_broker()
    release = "a" * 40
    image = f"{broker.IMAGE_REPOSITORY}@sha256:" + "b" * 64
    state = {
        "release_sha": release, "activation_id": "345-2", "image": image,
        "committed": False, "status": "deployed", "deadline": 1,
    }
    document = healthy_runtime()
    document["Config"]["Image"] = image
    record = tmp_path / "release.json"
    record.touch()
    monkeypatch.setattr(broker, "require_root", lambda: None)
    monkeypatch.setattr(broker, "ensure_layout", lambda: None)
    monkeypatch.setattr(broker, "require_deploy_capability", lambda: None)
    monkeypatch.setattr(broker, "deploy_lock", contextlib.nullcontext)
    monkeypatch.setattr(broker, "release_path", lambda _: record)
    monkeypatch.setattr(broker, "load_release", lambda _: state)
    monkeypatch.setattr(broker, "inspect_container", lambda: document)
    monkeypatch.setattr(broker, "release_health_ok", lambda _: True)
    monkeypatch.setattr(broker.time, "time", lambda: 2)

    def restore(_release, pending):
        pending.update(status="rolled_back", committed=False)
        document["Config"]["Image"] = "previous-image"

    monkeypatch.setattr(broker, "recover_after_deploy_error", restore)
    monkeypatch.setattr(broker, "atomic_json", lambda *_: pytest.fail("unexpected record write"))
    assert broker.main(["health", release]) == 0
    assert broker.main(["watchdog", release]) == 0
    assert broker.main(["commit", release, "345-2"]) == 1
    assert state["status"] == "rolled_back"
    assert state["committed"] is False


@pytest.mark.parametrize(("phase", "activation", "healthy", "accepted", "writes"), [
    ("deployed", "345-2", True, True, True),
    ("deployed", "345-1", True, False, False),
    ("committed", "345-1", True, False, False),
    ("committed", "345-2", True, True, False),
    ("committed", "345-2", False, False, False),
])
def test_commit_requires_owned_active_release(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path, phase: str,
    activation: str, healthy: bool, accepted: bool, writes: bool,
) -> None:
    broker = load_broker()
    release = "a" * 40
    record = tmp_path / "release.json"
    record.touch()
    state = {"activation_id": activation, "committed": phase == "committed", "status": phase}
    events = []

    @contextlib.contextmanager
    def lock():
        events.append("lock")
        yield
        events.append("unlock")

    def health(_release):
        events.append("health")
        if not healthy:
            raise broker.DeployError("candidate not active")

    monkeypatch.setattr(broker, "deploy_lock", lock)
    monkeypatch.setattr(broker, "require_deploy_capability", lambda: None)
    monkeypatch.setattr(broker, "release_path", lambda _: record)
    monkeypatch.setattr(broker, "load_release", lambda _: state)
    monkeypatch.setattr(broker, "health", health)
    monkeypatch.setattr(broker, "atomic_json", lambda *_: events.append("write"))
    monkeypatch.setattr(broker, "stop_timer", lambda _: events.append("stop"))
    if accepted:
        broker.commit(release, "345-2")
        assert state["status"] == "committed"
        assert state["committed"] is True
        assert events == (["lock", "health", "write", "stop", "unlock"] if writes else ["lock", "health", "unlock"])
    else:
        with pytest.raises(broker.DeployError):
            broker.commit(release, "345-2")
        assert events == (["lock", "health"] if activation == "345-2" else ["lock"])


@pytest.mark.parametrize(("reported_sha", "reported_digest", "expected"), [
    ("a" * 40, "sha256:" + "b" * 64, True),
    ("c" * 40, "sha256:" + "b" * 64, False),
    ("a" * 40, "sha256:" + "c" * 64, False),
    (None, None, False),
])
def test_broker_health_proves_served_sha_and_digest(
    monkeypatch: pytest.MonkeyPatch, reported_sha: str | None, reported_digest: str | None, expected: bool,
) -> None:
    broker = load_broker()

    class Response:
        status = 200

        def read(self, limit):
            assert limit == 8193
            return json.dumps({
                "status": "ok", "release_sha": reported_sha, "image_digest": reported_digest,
            }).encode()

    class Opener:
        def open(self, *_args, **_kwargs):
            return contextlib.nullcontext(Response())

    monkeypatch.setattr(broker.urllib.request, "build_opener", lambda *_args: Opener())
    state = {
        "activation_id": "345-2", "release_sha": "a" * 40,
        "image": f"{broker.IMAGE_REPOSITORY}@sha256:" + "b" * 64,
    }
    assert broker.release_health_ok(state) is expected
