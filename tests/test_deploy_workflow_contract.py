from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import subprocess
import sys

import pytest
import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
CI = ROOT / ".github" / "workflows" / "ci.yml"
DEPLOY = ROOT / ".github" / "workflows" / "deploy.yml"
INSTALLER = ROOT / "deploy" / "install-llm-proxy-deploy.sh"
SERVICE = ROOT / "deploy" / "arcanada-llm-proxy-rollback@.service"
TIMER = ROOT / "deploy" / "arcanada-llm-proxy-rollback@.timer"
RUNBOOK = ROOT / "docs" / "how-to" / "deploy-to-arcana-prod.md"
README = ROOT / "README.md"
ARCHITECTURE = ROOT / "docs" / "explanation" / "architecture.md"


def action_refs(text: str) -> list[str]:
    return re.findall(r"^\s*uses:\s*([^#\s]+)", text, flags=re.MULTILINE)


def installer_function(name: str) -> str:
    match = re.search(
        rf"^{re.escape(name)}\(\) \{{\n.*?^\}}$",
        INSTALLER.read_text(),
        flags=re.MULTILINE | re.DOTALL,
    )
    assert match is not None
    return match.group(0)


def run_broker_sudo_access_check(
    runner_user: str, permitted_action: str = ""
) -> subprocess.CompletedProcess[str]:
    functions = "\n".join(
        installer_function(name)
        for name in (
            "sudo_denial_output_is_expected",
            "sudo_policy_output_is_expected",
            "probe_sudo_command",
            "require_sudo_command_denied",
            "require_runner_cannot_invoke_broker",
        )
    )
    script = (
        "set -euo pipefail\n"
        f"{functions}\n"
        "sudo() {\n"
        '  if [ "${MOCK_ALLOWED_ACTION:-}" = "${6:-}" ]; then\n'
        '    printf "%s" "$5"\n'
        '    for sudo_arg in "${@:6}"; do printf " %s" "$sudo_arg"; done\n'
        "    printf '\\n'\n"
        "    return 0\n"
        "  fi\n"
        '  printf "User %s is not allowed to run sudo on arcana-prd.\\n" "$4"\n'
        "  return 1\n"
        "}\n"
        "hostname() { printf 'arcana-prd\\n'; }\n"
        'require_runner_cannot_invoke_broker "$1" "$2"\n'
    )
    environment = os.environ.copy()
    environment["MOCK_ALLOWED_ACTION"] = permitted_action
    return subprocess.run(
        ["/bin/bash", "-c", script, "bash", runner_user, ""],
        check=False,
        capture_output=True,
        text=True,
        env=environment,
    )


def run_deploy_state_access_check(
    runner_user: str,
    state_path: pathlib.Path,
    capability_path: pathlib.Path,
    *,
    accessible_path: pathlib.Path | None = None,
    accessible_mode: str = "",
) -> subprocess.CompletedProcess[str]:
    function_text = "\n".join(
        installer_function(name)
        for name in ("probe_runuser_access", "require_runner_cannot_access_deploy_state")
    )
    return run_installer_function(
        "require_runner_cannot_access_deploy_state",
        runner_user,
        str(state_path),
        str(capability_path),
        function_text=function_text,
        preamble="""runuser() {
  if [ "${2:-}" = "$MOCK_RUNNER_USER" ] &&
    [ "${6:-}" = "$MOCK_ACCESSIBLE_PATH" ] &&
    [ "${5:-}" = "$MOCK_ACCESSIBLE_MODE" ]; then
    return 0
  fi
  return 1
}""",
        extra_env={
            "MOCK_RUNNER_USER": runner_user,
            "MOCK_ACCESSIBLE_PATH": str(accessible_path or ""),
            "MOCK_ACCESSIBLE_MODE": accessible_mode,
        },
    )


def run_legacy_sudoers_preflight(path: pathlib.Path) -> subprocess.CompletedProcess[str]:
    script = (
        "set -euo pipefail\n"
        f"{installer_function('require_legacy_sudoers_absent')}\n"
        'require_legacy_sudoers_absent "$1"\n'
    )
    return subprocess.run(
        ["bash", "-c", script, "bash", str(path)],
        check=False,
        capture_output=True,
        text=True,
    )


def run_installer_function(
    name: str,
    *args: str,
    preamble: str = "",
    function_text: str | None = None,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    function_text = function_text or installer_function(name)
    script = (
        "set -uo pipefail\n"
        f"{function_text}\n"
        f"{preamble}\n"
        f'{name} "$@"\n'
    )
    environment = os.environ.copy()
    environment.update(extra_env or {})
    return subprocess.run(
        ["/bin/bash", "-c", script, "bash", *args],
        check=False,
        capture_output=True,
        text=True,
        env=environment,
    )


def run_retained_docker_gid_check(
    status_path: pathlib.Path,
    docker_gid: int,
    *,
    function_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    return run_installer_function(
        "process_has_group",
        str(status_path),
        str(docker_gid),
        function_text=function_text,
    )


def run_main_pid_check(
    main_pid: str,
    *,
    systemctl_status: int = 0,
    load_state: str = "loaded",
    load_state_status: int = 0,
) -> subprocess.CompletedProcess[str]:
    return run_installer_function(
        "require_runner_main_pid",
        "actions.runner.Arcanada-one.arcana-prd-ci.service",
        function_text="\n".join(
            (
                installer_function("require_runner_unit_exists"),
                installer_function("require_runner_main_pid"),
            )
        ),
        preamble="""systemctl() {
  case "${3:-}" in
    LoadState) printf '%s\n' "$MOCK_LOAD_STATE"; return "$MOCK_LOAD_STATE_STATUS" ;;
    MainPID) printf '%s\n' "$MOCK_MAIN_PID"; return "$MOCK_SYSTEMCTL_STATUS" ;;
    *) return 1 ;;
  esac
}""",
        extra_env={
            "MOCK_MAIN_PID": main_pid,
            "MOCK_SYSTEMCTL_STATUS": str(systemctl_status),
            "MOCK_LOAD_STATE": load_state,
            "MOCK_LOAD_STATE_STATUS": str(load_state_status),
        },
    )


def run_account_dockerless_check(
    groups: str,
    *,
    socket_accessible: bool,
    id_status: int = 0,
    function_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    account_check = function_text or installer_function("require_runner_account_dockerless")
    function_text = "\n".join(
        (installer_function("probe_runuser_access"), account_check)
    )
    return run_installer_function(
        "require_runner_account_dockerless",
        "ci-runner-ci",
        function_text=function_text,
        preamble="""id() {
  if [ "${1:-}" = "-nG" ]; then
    printf '%s\n' "$MOCK_GROUPS"
    return "$MOCK_ID_STATUS"
  else
    return 0
  fi
}
gpasswd() { return 0; }
runuser() { return "$MOCK_SOCKET_STATUS"; }""",
        extra_env={
            "MOCK_GROUPS": groups,
            "MOCK_ID_STATUS": str(id_status),
            "MOCK_SOCKET_STATUS": "0" if socket_accessible else "1",
        },
    )


def run_sudo_command_probe(
    status: int,
    output: str,
    *,
    path: str | None = None,
    command_args: tuple[str, ...] | None = None,
) -> subprocess.CompletedProcess[str]:
    function_text = "\n".join(
        (
            installer_function("sudo_denial_output_is_expected"),
            installer_function("sudo_policy_output_is_expected"),
            installer_function("probe_sudo_command"),
        )
    )
    extra_env = {"MOCK_SUDO_STATUS": str(status), "MOCK_SUDO_OUTPUT": output}
    preamble = """sudo() {
  printf '%s' "$MOCK_SUDO_OUTPUT"
  return "$MOCK_SUDO_STATUS"
}
hostname() {
  printf 'arcana-prd\n'
}"""
    if path is not None:
        extra_env["PATH"] = path
        preamble = ""
    if command_args is None:
        command_args = (
            "/usr/local/sbin/arcanada-llm-proxy-deploy",
            "health",
            "sample",
        )
    return run_installer_function(
        "probe_sudo_command",
        "ci-runner",
        *command_args,
        function_text=function_text,
        preamble=preamble,
        extra_env=extra_env,
    )


def run_sudo_policy_probe(
    status: int, output: str, runner_user: str = "ci-runner-ci"
) -> subprocess.CompletedProcess[str]:
    function_text = "\n".join(
        (
            installer_function("sudo_denial_output_is_expected"),
            installer_function("sudo_policy_output_is_expected"),
            installer_function("sudo_policy_commands_are_scoped"),
            installer_function("sudo_policy_expected_grant"),
            installer_function("probe_sudo_policy"),
        )
    )
    return run_installer_function(
        "probe_sudo_policy",
        runner_user,
        function_text=function_text,
        preamble="""sudo() {
  printf '%s' "$MOCK_SUDO_OUTPUT"
  return "$MOCK_SUDO_STATUS"
}
hostname() {
  printf 'arcana-prd\n'
}""",
        extra_env={"MOCK_SUDO_STATUS": str(status), "MOCK_SUDO_OUTPUT": output},
    )


def run_runuser_access_probe(
    status: int,
    output: str,
    *,
    path: str | None = None,
) -> subprocess.CompletedProcess[str]:
    extra_env = {"MOCK_RUNUSER_STATUS": str(status), "MOCK_RUNUSER_OUTPUT": output}
    if path is not None:
        extra_env["PATH"] = path
        preamble = ""
    else:
        preamble = """runuser() {
  printf '%s' "$MOCK_RUNUSER_OUTPUT"
  return "$MOCK_RUNUSER_STATUS"
}"""
    return run_installer_function(
        "probe_runuser_access",
        "ci-runner",
        "-r",
        "/protected/path",
        function_text=installer_function("probe_runuser_access"),
        preamble=preamble,
        extra_env=extra_env,
    )


def run_access_probe_binary_check(path: str) -> subprocess.CompletedProcess[str]:
    return run_installer_function(
        "require_access_probe_binaries",
        function_text=installer_function("require_access_probe_binaries"),
        extra_env={"PATH": path},
    )


def write_process_status(
    proc_root: pathlib.Path, pid: str, groups: str
) -> pathlib.Path:
    process_root = proc_root / pid
    process_root.mkdir(parents=True)
    status = process_root / "status"
    status.write_text(f"Name:\trunner\nGroups:\t{groups}\n")
    return status


def write_cgroup_processes(
    cgroup_root: pathlib.Path,
    control_group: str,
    pids: str,
    *,
    child: str | None = None,
) -> pathlib.Path:
    cgroup = cgroup_root / control_group.removeprefix("/")
    if child is not None:
        cgroup /= child
    cgroup.mkdir(parents=True, exist_ok=True)
    procs = cgroup / "cgroup.procs"
    procs.write_text(pids)
    return procs


def run_runner_process_gate(
    proc_root: pathlib.Path,
    docker_gid: str,
    *,
    main_pid: str,
    pids: str | None,
    cgroup_root: pathlib.Path | None = None,
    control_group: str = (
        "/system.slice/actions.runner.Arcanada-one.arcana-prd-ci.service"
    ),
    control_group_status: int = 0,
    pgrep_status: int = 0,
    pgrep_pids: str | None = None,
    parser_text: str | None = None,
    gate_text: str | None = None,
    collector_text: str | None = None,
    capture_text: str | None = None,
    snapshots: tuple[str, str] | None = None,
    second_snapshot_status: int = 0,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    cgroup_root = cgroup_root or proc_root.parent / "cgroup"
    cgroup_root.mkdir(parents=True, exist_ok=True)
    if pids is not None:
        write_cgroup_processes(cgroup_root, control_group, pids)
    snapshot_counter = proc_root.parent / "snapshot-counter"
    snapshot_counter.write_text("0")
    if snapshots is not None:
        capture_text = """capture_runner_cgroup_snapshot() {
  local count
  count="$(cat "$MOCK_SNAPSHOT_COUNTER")"
  if [ "$count" = 0 ]; then
    printf '1\n' >"$MOCK_SNAPSHOT_COUNTER"
    printf '%s\n' "$MOCK_FIRST_SNAPSHOT"
    return 0
  fi
  printf '%s\n' "$MOCK_SECOND_SNAPSHOT"
  return "$MOCK_SECOND_SNAPSHOT_STATUS"
}"""
    functions = "\n".join(
        (
            parser_text or installer_function("process_has_group"),
            installer_function("probe_runuser_access"),
            installer_function("require_runner_account_dockerless"),
            installer_function("require_runner_unit_exists"),
            installer_function("require_runner_main_pid"),
            installer_function("require_runner_control_group"),
            collector_text
            or installer_function("collect_runner_cgroup_snapshot_records"),
            capture_text or installer_function("capture_runner_cgroup_snapshot"),
            gate_text or installer_function("require_runner_processes_dockerless"),
        )
    )
    return run_installer_function(
        "require_runner_processes_dockerless",
        docker_gid,
        str(proc_root),
        str(cgroup_root),
        function_text=functions,
        preamble="""id() {
  if [ "${1:-}" = "-nG" ]; then
    printf '%s\n' ci-runner-ci
    return 0
  fi
  [ "${1:-}" = ci-runner-ci ]
}
gpasswd() { return 0; }
runuser() { return 1; }
systemctl() {
  case "${3:-}" in
    LoadState) printf '%s\n' "${MOCK_LOAD_STATE:-loaded}"; return "${MOCK_LOAD_STATE_STATUS:-0}" ;;
    MainPID) printf '%s\n' "$MOCK_MAIN_PID" ;;
    ControlGroup)
      printf '%s\n' "$MOCK_CONTROL_GROUP"
      return "$MOCK_CONTROL_GROUP_STATUS"
      ;;
    *) return 1 ;;
  esac
}
pgrep() {
  printf '%s' "$MOCK_PGREP_PIDS"
  return "$MOCK_PGREP_STATUS"
}""",
        extra_env={
            "MOCK_MAIN_PID": main_pid,
            "MOCK_LOAD_STATE": "loaded",
            "MOCK_LOAD_STATE_STATUS": "0",
            "MOCK_CONTROL_GROUP": control_group,
            "MOCK_CONTROL_GROUP_STATUS": str(control_group_status),
            "MOCK_PGREP_PIDS": pgrep_pids if pgrep_pids is not None else (pids or ""),
            "MOCK_PGREP_STATUS": str(pgrep_status),
            "MOCK_SNAPSHOT_COUNTER": str(snapshot_counter),
            "MOCK_FIRST_SNAPSHOT": snapshots[0] if snapshots is not None else "",
            "MOCK_SECOND_SNAPSHOT": snapshots[1] if snapshots is not None else "",
            "MOCK_SECOND_SNAPSHOT_STATUS": str(second_snapshot_status),
            **(extra_env or {}),
        },
    )


def test_main_ci_builds_tests_and_publishes_off_prod() -> None:
    text = CI.read_text()

    # The scheduling contract is "a Docker-capable pool that is not prod", not a
    # particular host name. This asserted `arcana-ai`, which names a machine
    # deleted 2026-07-01 (INFRA-0308, Hetzner VM 119476570) — so the test was
    # pinning the workflow to a dead server's label and would have failed any
    # attempt to stop naming it.
    assert "runs-on: [self-hosted, linux, docker, ci-general]" in text
    # What the original assertion was really protecting: this must not land on
    # the production runner. Stated directly, so it keeps holding whatever the
    # pool is called next.
    assert "arcana-prod" not in text
    assert "ghcr.io/arcanada-one/arcanada-llm-proxy:${{ github.sha }}" in text
    assert "org.opencontainers.image.revision=${{ github.sha }}" in text
    assert "io.arcanada.release_sha=${{ github.sha }}" in text
    assert "provenance: true" in text
    assert "sbom: true" in text
    assert "published-image.json" in text
    assert "verify-published-image:" in text
    assert "deploy:" not in text
    assert "arcana-prod" not in text
    assert "ubuntu-latest" not in text


def test_production_cutover_routes_current_main_ci_and_manual_dispatch() -> None:
    text = DEPLOY.read_text()

    assert "workflow_dispatch:" in text
    assert "push:" not in text
    assert "workflows: [CI]\n    branches: [main]\n    types: [completed]" in text
    assert "github.event.workflow_run.event == 'push'" in text
    assert "github.event.workflow_run.head_repository.full_name == github.repository" in text
    assert "github.event.workflow_run.conclusion == 'success'" in text
    assert "vars.LLM_PROXY_AUTO_DEPLOY_ENABLED == 'true'" in text
    assert "EVENT_RELEASE_SHA: ${{ github.event.workflow_run.head_sha }}" in text
    assert "run-id: ${{ steps.resolve.outputs.ci_run_id }}" in text
    assert "IMAGE_DIGEST: ${{ needs.guard.outputs.image_digest }}" in text
    assert "cancel-in-progress: false" in text
    assert "if: always() && needs.cutover.outputs.activation_attempted == 'true'" in text
    assert "environment: production" in text
    assert "runs-on: [self-hosted, linux, arcana-prod-ci]" in text
    assert "release_sha:" in text
    assert "image_digest:" in text
    assert "ci_run_id:" in text
    assert "await-authorization" not in text
    assert "sudo -n /usr/local/sbin/arcanada-llm-proxy-deploy deploy" in text
    assert "sudo -n /usr/local/sbin/arcanada-llm-proxy-deploy commit" in text
    assert text.count("secrets.LLM_PROXY_DEPLOY_CAPABILITY") == 2
    assert "printf '%s\\n' \"$capability\" |" in text
    assert "secrets.LLM_PROXY_DEPLOY_CAPABILITY" not in text.split("  cutover:", 1)[0]
    for command in ("deploy", "commit", "rollback"):
        assert re.search(
            rf'printf \'%s\\n\' "\$capability" \|\s+'
            rf"sudo -n /usr/local/sbin/arcanada-llm-proxy-deploy (?:\\\s+)?{command}",
            text,
        )
    assert "--capability" not in text

    forbidden = (
        "docker ",
        "/run/docker.sock",
        "/opt/arcanada-llm-proxy",
        ".env",
        "git reset",
        "git pull",
    )
    for token in forbidden:
        assert token not in text


def test_production_cutover_scopes_and_cleans_ghcr_login() -> None:
    text = DEPLOY.read_text()
    cutover = text.split("\n  cutover:\n", 1)[1].split("\n  finalize:\n", 1)[0]

    assert "runs-on: [self-hosted, linux, arcana-prod-ci]" in cutover
    assert "    permissions:\n      actions: read\n      contents: read\n      packages: read\n" in cutover
    assert text.count("packages: read") == 1
    assert "GHCR_LOGIN: /usr/local/sbin/auth-arcana-ghcr-login" in cutover

    login = cutover.split("      - name: Establish GHCR login for this run\n", 1)[1]
    login, remainder = login.split("      - name: Cut over exact digest\n", 1)
    assert "GHCR_ACTOR: ${{ github.actor }}" in login
    assert "api_token=${LP_STEP_API_TOKEN-}" in login
    assert "printf '%s' \"$api_token\" |" in login
    assert 'sudo -n "${GHCR_LOGIN}" login "${GHCR_ACTOR}"' in login
    assert login.index("deploy-provenance.sh current") < login.index('sudo -n "${GHCR_LOGIN}" login')
    assert "if: steps.authorization.outputs.superseded != 'true'" in remainder
    assert remainder.index("deploy-provenance.sh current") < remainder.index("activation_attempted=true")
    assert remainder.index("activation_attempted=true") < remainder.index("sudo -n /usr/local/sbin/arcanada-llm-proxy-deploy deploy")

    logout = remainder.split("      - name: Remove GHCR credentials\n", 1)[1]
    assert "if: always() && steps.authorization.outputs.login_attempted == 'true'" in logout
    assert 'run: sudo -n "${GHCR_LOGIN}" logout' in logout
    assert "GHCR_TOKEN" not in logout


RELEASE_FIXTURE = "a" * 40
DIGEST_FIXTURE = "sha256:" + "b" * 64


STEP_CREDENTIALS = {
    "Require exact successful main CI run": {"LP_STEP_API_TOKEN": "${{ github.token }}"},
    "Establish GHCR login for this run": {"LP_STEP_API_TOKEN": "${{ github.token }}"},
    "Cut over exact digest": {
        "LP_STEP_API_TOKEN": "${{ github.token }}",
        "LP_STEP_CAPABILITY": "${{ secrets.LLM_PROXY_DEPLOY_CAPABILITY }}",
    },
    "Commit green release or restore old container": {
        "LP_STEP_CAPABILITY": "${{ secrets.LLM_PROXY_DEPLOY_CAPABILITY }}",
    },
}
CREDENTIAL_EXPRESSION = re.compile(r"github\s*\.\s*token|\bsecrets\b", re.IGNORECASE)


@pytest.mark.parametrize("workflow_file", [CI, DEPLOY])
def test_workflow_uses_credentials_only_at_owned_step_boundary(workflow_file: pathlib.Path) -> None:
    workflow = yaml.safe_load(workflow_file.read_text())
    jobs = list(workflow["jobs"].values())
    steps = [step for job in jobs for step in job.get("steps", [])]
    for section in [workflow, *jobs]:
        assert not any(CREDENTIAL_EXPRESSION.search(str(value)) for value in section.get("env", {}).values())
    observed = {}
    for step in steps:
        credentials = {
            key: value for key, value in step.get("env", {}).items()
            if key.startswith("LP_STEP_") or CREDENTIAL_EXPRESSION.search(str(value))
        }
        if credentials:
            observed[step["name"]] = credentials
        if workflow_file == DEPLOY:
            assert "${{" not in step.get("run", "")
        else:
            assert not CREDENTIAL_EXPRESSION.search(step.get("run", ""))
    assert observed == (STEP_CREDENTIALS if workflow_file == DEPLOY else {})


@pytest.mark.parametrize(("step", "cutover", "reject_commit", "status", "calls"), [
    ("Require exact successful main CI run", "success", False, 0, ["bash", *(["curl", "jq"] * 3)]),
    ("Establish GHCR login for this run", "success", False, 0, ["bash", "curl", "jq", "login"]),
    ("Cut over exact digest", "success", False, 0, ["bash", "curl", "jq", "deploy"]),
    ("Commit green release or restore old container", "success", False, 0, ["health", "commit", "status"]),
    ("Commit green release or restore old container", "failure", False, 1, ["rollback"]),
    ("Commit green release or restore old container", "success", True, 1, ["health", "commit", "rollback"]),
])
def test_workflow_children_receive_no_credentials(
    tmp_path: pathlib.Path, step: str, cutover: str, reject_commit: bool, status: int, calls: list[str],
) -> None:
    workflow = yaml.safe_load(DEPLOY.read_text())
    body = next(candidate["run"] for job in workflow["jobs"].values()
                for candidate in job["steps"] if candidate.get("name") == step)
    capability = "c" * 64
    fixtures = {"LP_STEP_API_TOKEN": "synthetic-api-header", "LP_STEP_CAPABILITY": capability}
    step_env = {name: fixtures[name] for name in STEP_CREDENTIALS[step]}
    script = tmp_path / "workflow-step.sh"
    script.write_text(body)
    script.chmod(0o644)
    assert all(value not in script.read_text() for value in fixtures.values())
    trace_path = tmp_path / "trace"
    validator_trace = tmp_path / "validator-trace"
    real_tools = {name: shutil.which(name) for name in ("bash", "jq", "python3")}
    guard = (
        f"#!{sys.executable}\n"
        "import json, os, pathlib, sys\n"
        f"fixtures = ('synthetic-api-header', {capability!r})\n"
        "names = ('GH_TOKEN', 'GHCR_TOKEN', 'DEPLOY_CAPABILITY', 'LLM_PROXY_DEPLOY_CAPABILITY', "
        "'LP_STEP_API_TOKEN', 'LP_STEP_CAPABILITY', 'api_token', 'capability')\n"
        "assert not any(name in os.environ for name in names)\n"
        "assert not any(value in s for value in fixtures for s in (*sys.argv, *os.environ.values()))\n"
        "tool = pathlib.Path(sys.argv[0]).name\n"
        "args = sys.argv[1:]\n"
        "if tool == 'python3':\n"
        f"    with open({str(validator_trace)!r}, 'a') as trace: trace.write('validator\\n')\n"
        f"    executable = {real_tools!r}[tool]\n"
        "    os.execv(executable, [executable, *args])\n"
        f"with open({str(trace_path)!r}, 'a') as trace:\n"
        "    trace.write((args[2] if tool == 'sudo' else tool) + '\\n')\n"
        "if tool in {'bash', 'jq'}:\n"
        f"    os.execv({real_tools!r}[tool], [tool, *args])\n"
        "if tool == 'env':\n"
        "    raise AssertionError('do not launch env to remove exports')\n"
        "if tool == 'curl':\n"
        "    assert '--location' not in args and '--write-out' in args\n"
        "    assert sys.stdin.read() == 'Authorization: Bearer synthetic-api-header\\n'\n"
        "    if '/git/ref/heads/main' in args[-1]:\n"
        "        print(json.dumps({'ref':'refs/heads/main','object':{'type':'commit','sha':'a'*40}}))\n"
        "    elif args[-1].endswith('/actions/runs/123'):\n"
        "        print(json.dumps({'id':123,'head_sha':'a'*40,'head_branch':'main','event':'push',\n"
        "            'head_repository':{'full_name':'Example/llm-proxy'},'status':'completed',\n"
        "            'conclusion':'success','run_attempt':2,'path':'.github/workflows/ci.yml'}))\n"
        "    else:\n"
        "        assert args[-1].endswith('/actions/runs/123/attempts/2/jobs?per_page=100')\n"
        "        print(json.dumps({'total_count':2,'jobs':[{'name':name,'status':'completed','conclusion':'success'}\n"
        "            for name in ('publish-image','verify-published-image')]}))\n"
        "    print('200', end='')\n"
        "elif args[2] == 'login':\n"
        "    assert sys.stdin.read() == 'synthetic-api-header'\n"
        "elif args[2] in {'deploy', 'commit', 'rollback'}:\n"
        f"    assert sys.stdin.read() == {capability + chr(10)!r} and args[-1] == '345-2'\n"
        f"    if args[2] == 'commit' and {reject_commit!r}:\n"
        "        sys.exit(1)\n"
    )
    for tool in ("bash", "curl", "jq", "python3", "env", "sudo"):
        stub = tmp_path / tool
        stub.write_text(guard)
        stub.chmod(0o700)
    # setup-python's cached interpreter may need this to resolve libpython.
    loader_path = os.environ.get("LD_LIBRARY_PATH")
    loader_environment = {} if loader_path is None else {"LD_LIBRARY_PATH": loader_path}
    result = subprocess.run(
        ["/bin/bash", str(script)],
        cwd=ROOT, text=True, capture_output=True, timeout=10, check=False,
        env={
            **loader_environment,
            **step_env,
            "api_token": "fixture-local-env",
            "capability": "fixture-local-env",
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "GITHUB_OUTPUT": str(tmp_path / "output"),
            "GITHUB_API_URL": "https://api.example.invalid", "GITHUB_REPOSITORY": "Example/llm-proxy",
            "GITHUB_EVENT_NAME": "workflow_run", "GITHUB_RUN_ID": "345", "GITHUB_RUN_ATTEMPT": "2",
            "EVENT_RELEASE_SHA": RELEASE_FIXTURE, "EVENT_CI_RUN_ID": "123", "EVENT_CI_RUN_ATTEMPT": "2",
            "RELEASE_SHA": RELEASE_FIXTURE, "IMAGE_DIGEST": DIGEST_FIXTURE, "CI_RUN_ID": "123",
            "GHCR_LOGIN": "/fixture/login", "GHCR_ACTOR": "fixture-actor",
            "CUTOVER_RESULT": cutover, "GUARD_RESULT": "success",
        },
    )
    assert result.returncode == status, result.stderr
    assert script.stat().st_mode & 0o777 == 0o644
    assert trace_path.read_text().splitlines() == calls
    validators = validator_trace.read_text().splitlines() if validator_trace.exists() else []
    assert validators == ["validator"] * calls.count("curl")


def run_deploy_provenance(
    tmp_path: pathlib.Path, *args: str, response_run_id: int | str | bool = 123, **overrides: str
) -> tuple[subprocess.CompletedProcess[str], str]:
    api = tmp_path / "curl"
    api.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        "[[ ! -v GH_TOKEN && \"$*\" != *fixture-api-value* && \"$*\" == *'--header @-'* ]]\n"
        "[[ \"$*\" != *--location* && \"$*\" == *--write-out* ]]\n"
        "[[ \"$(cat)\" == 'Authorization: Bearer fixture-api-value' ]]\n"
        "case \"${!#}\" in\n"
        "  */git/ref/heads/main) [[ \"$MOCK_TIP\" != error ]]; printf '%s' \"$MOCK_TIP\" ;;\n"
        "  */actions/runs/123) printf '%s' \"$MOCK_RUN\" ;;\n"
        "  */actions/runs/123/attempts/2/jobs\\?per_page=100) printf '%s' \"$MOCK_JOBS\" ;;\n"
        "  *) exit 90 ;;\n"
        "esac\n"
        "printf '\\n%s' \"$MOCK_HTTP_STATUS\"\n"
    )
    api.chmod(0o700)
    output_file = tmp_path / "workflow-output"
    output_file.write_text("")
    repository = "Example/llm-proxy"
    jobs = [
        {"name": name, "status": "completed", "conclusion": "success"}
        for name in ("publish-image", "verify-published-image")
    ]
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "GH_TOKEN": "fixture-api-value",
        "GITHUB_API_URL": "https://api.example.invalid",
        "GITHUB_REPOSITORY": repository,
        "GITHUB_OUTPUT": str(output_file),
        "GITHUB_EVENT_NAME": "workflow_run",
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_SHA": RELEASE_FIXTURE,
        "EVENT_RELEASE_SHA": RELEASE_FIXTURE,
        "EVENT_CI_RUN_ID": "123",
        "EVENT_CI_RUN_ATTEMPT": "2",
        "MANUAL_RELEASE_SHA": RELEASE_FIXTURE,
        "MANUAL_CI_RUN_ID": "123",
        "MANUAL_IMAGE_DIGEST": DIGEST_FIXTURE,
        "RELEASE_SHA": RELEASE_FIXTURE,
        "CI_RUN_ID": "123",
        "CI_RUN_ATTEMPT": "2",
        "MOCK_TIP": json.dumps({
            "ref": "refs/heads/main",
            "object": {"type": "commit", "sha": RELEASE_FIXTURE},
        }),
        "MOCK_RUN": json.dumps({
            "id": response_run_id, "head_sha": RELEASE_FIXTURE, "head_branch": "main",
            "head_repository": {"full_name": repository}, "event": "push",
            "status": "completed", "conclusion": "success", "run_attempt": 2,
            "path": ".github/workflows/ci.yml",
        }),
        "MOCK_JOBS": json.dumps({"total_count": len(jobs), "jobs": jobs}),
        "MOCK_HTTP_STATUS": "200",
        **overrides,
    }
    result = subprocess.run(
        ["bash", str(ROOT / "scripts/ci/deploy-provenance.sh"), *args],
        env=env, input="fixture-api-value\n", capture_output=True, text=True, timeout=10, check=False,
    )
    return result, output_file.read_text()


@pytest.mark.parametrize("event", ["workflow_run", "workflow_dispatch"])
def test_deploy_resolves_exact_successful_attempt(tmp_path: pathlib.Path, event: str) -> None:
    result, outputs = run_deploy_provenance(tmp_path, "resolve", GITHUB_EVENT_NAME=event)
    assert result.returncode == 0, result.stderr
    assert outputs == f"release_sha={RELEASE_FIXTURE}\nci_run_id=123\nci_run_attempt=2\n"


@pytest.mark.parametrize("response_run_id", ["123", 124, True])
def test_deploy_refuses_non_numeric_or_wrong_run_id(
    tmp_path: pathlib.Path, response_run_id: int | str | bool,
) -> None:
    result, outputs = run_deploy_provenance(tmp_path, "resolve", response_run_id=response_run_id)
    assert result.returncode == 1
    assert outputs == ""


@pytest.mark.parametrize(("option", "value"), [
    ("EVENT_CI_RUN_ATTEMPT", "1"),
    ("MOCK_RUN", '{"event":"pull_request"}'),
    ("MOCK_JOBS", '{"total_count":1,"jobs":[{"name":"publish-image","status":"completed","conclusion":"success"}]}'),
    ("MOCK_JOBS", '{"total_count":2,"jobs":{'
        '"first":{"name":"publish-image","status":"completed","conclusion":"success"},'
        '"second":{"name":"verify-published-image","status":"completed","conclusion":"success"}}}'),
    ("MOCK_JOBS", '{"total_count":"0","jobs":[]}'),
])
def test_deploy_refuses_mismatched_or_unverified_ci(
    tmp_path: pathlib.Path, option: str, value: str
) -> None:
    result, outputs = run_deploy_provenance(tmp_path, "resolve", **{option: value})
    assert result.returncode == 1
    assert outputs == ""


def test_deploy_refuses_duplicate_attempt_job_count(tmp_path: pathlib.Path) -> None:
    jobs = (
        '{"total_count":9,"total_count":2,"jobs":['
        '{"name":"publish-image","status":"completed","conclusion":"success"},'
        '{"name":"verify-published-image","status":"completed","conclusion":"success"}]}'
    )
    result, outputs = run_deploy_provenance(tmp_path, "resolve", MOCK_JOBS=jobs)
    assert result.returncode == 1
    assert "could not read exact CI attempt jobs" in result.stderr
    assert outputs == ""


def test_deploy_supersession_and_api_failure_are_distinct(tmp_path: pathlib.Path) -> None:
    old_tip = json.dumps({
        "ref": "refs/heads/main", "object": {"type": "commit", "sha": "c" * 40},
    })
    automatic, outputs = run_deploy_provenance(tmp_path, "resolve", MOCK_TIP=old_tip)
    assert automatic.returncode == 0
    assert outputs == "superseded=true\n"
    late, _ = run_deploy_provenance(tmp_path, "current", RELEASE_FIXTURE, MOCK_TIP=old_tip)
    assert (late.returncode, late.stdout) == (0, "false\n")
    manual, _ = run_deploy_provenance(
        tmp_path, "current", RELEASE_FIXTURE, MOCK_TIP=old_tip, GITHUB_EVENT_NAME="workflow_dispatch",
    )
    assert manual.returncode == 1
    for response in ("error", '{"ref":"refs/heads/main"}', "{}\n{}"):
        failure, _ = run_deploy_provenance(tmp_path, "current", RELEASE_FIXTURE, MOCK_TIP=response)
        assert (failure.returncode, failure.stdout) == (1, "")
    for suffix in ("\n", " ", "\t"):
        bad_tip = json.dumps({
            "ref": "refs/heads/main",
            "object": {"type": "commit", "sha": RELEASE_FIXTURE + suffix},
        })
        failure, _ = run_deploy_provenance(tmp_path, "current", RELEASE_FIXTURE, MOCK_TIP=bad_tip)
        assert (failure.returncode, failure.stdout) == (1, "")
    for status in ("201", "302", "404"):
        failure, _ = run_deploy_provenance(tmp_path, "current", RELEASE_FIXTURE, MOCK_HTTP_STATUS=status)
        assert (failure.returncode, failure.stdout) == (1, "")


def test_deploy_uses_only_digest_bound_to_sha_run_and_attempt(tmp_path: pathlib.Path) -> None:
    manifest = tmp_path / "published-image.json"
    value = {
        "release_sha": RELEASE_FIXTURE, "image_digest": DIGEST_FIXTURE,
        "ci_run_id": "123", "ci_run_attempt": "2",
    }
    manifest.write_text(json.dumps(value))
    result, outputs = run_deploy_provenance(tmp_path, "digest", str(manifest))
    assert result.returncode == 0
    assert outputs == f"image_digest={DIGEST_FIXTURE}\n"
    result, _ = run_deploy_provenance(
        tmp_path, "digest", str(manifest), GITHUB_EVENT_NAME="workflow_dispatch",
        MANUAL_IMAGE_DIGEST="sha256:" + "c" * 64,
    )
    assert result.returncode == 1
    manifest.write_text(json.dumps({**value, "ci_run_attempt": "1"}))
    result, outputs = run_deploy_provenance(tmp_path, "digest", str(manifest))
    assert result.returncode == 1
    assert outputs == ""


def test_all_touched_workflow_actions_are_commit_pinned() -> None:
    for path in (CI, DEPLOY):
        refs = action_refs(path.read_text())
        assert refs
        for ref in refs:
            assert re.fullmatch(r"[^@\s]+@[0-9a-f]{40}", ref), (path, ref)


def test_installer_enforces_dockerless_prod_ci_runner_and_narrow_sudo() -> None:
    text = INSTALLER.read_text()

    assert "ci-runner" in text
    assert "ci-runner-ci" in text
    process_gate = installer_function("require_runner_processes_dockerless")
    assert (
        "'ci-runner:actions.runner.Arcanada-one.arcana-prod.service'"
        not in process_gate
    )
    assert (
        "'ci-runner-ci:actions.runner.Arcanada-one.arcana-prd-ci.service'" in process_gate
    )
    assert "runner_users=(ci-runner ci-runner-ci)" in text
    assert 'gpasswd --delete "$runner_user" docker' in text
    assert "legacy_deploy_root=/opt/arcanada-llm-proxy" in text
    assert 'legacy_deploy_tree="$legacy_deploy_root/code"' in text
    assert 'legacy_deploy_env="$legacy_deploy_tree/.env"' in text
    assert 'chmod 0700 "$protected_path"' in text
    assert 'chmod 0600 "$legacy_deploy_env"' in text
    assert 'runuser -u "$runner_user" -- test "$access_mode"' in text
    assert "legacy_sudoers=/etc/sudoers.d/10-hermes-orch" in text
    assert 'require_legacy_sudoers_absent "$legacy_sudoers"' in text
    assert 'sudo -n -l -U "$runner_user"' in text
    assert "legacy broad sudo remains active" in text
    assert "still belongs to docker group" in text
    assert "can still access Docker socket" in text
    assert "service retained Docker group" in text
    assert "NOPASSWD:NOSETENV:" in text
    assert "/usr/local/sbin/arcanada-llm-proxy-deploy" in text
    assert "deploy-capability.sha256" in text
    assert "chmod 0600" in text
    assert "capability-sha256" in text
    assert "printf '%s\\n' \"$4\"" in text
    assert "ALL=(ALL) NOPASSWD: ALL" not in text
    assert "ci-runner ALL=(root) NOPASSWD:NOSETENV:" not in text
    assert "ci-runner-ci ALL=(root) NOPASSWD:NOSETENV:" in text
    assert "can access deployment capability state" in text
    assert '"$capability_file"' in text


def test_installer_checks_shared_group_cannot_reach_capability_state(
    tmp_path: pathlib.Path,
) -> None:
    installer = INSTALLER.read_text()
    assert "install -d -o root -g root -m 0700" in installer
    assert "chmod 0600 \"$capability_tmp\"" in installer
    assert '"$capability_file"' in installer

    state = tmp_path / "deploy-state"
    state.mkdir(mode=0o700)
    capability = state / "deploy-capability.sha256"
    capability.write_text("0" * 64 + "\n")
    capability.chmod(0o600)

    assert state.stat().st_mode & 0o077 == 0
    assert capability.stat().st_mode & 0o077 == 0
    for runner_user in ("ci-runner", "ci-runner-ci"):
        inaccessible = run_deploy_state_access_check(
            runner_user, state, capability
        )
        assert inaccessible.returncode == 0


@pytest.mark.parametrize("runner_user", ("ci-runner", "ci-runner-ci"))
@pytest.mark.parametrize("path_name", ("state", "capability"))
@pytest.mark.parametrize("access_mode", ("-r", "-w", "-x"))
def test_installer_fails_if_runner_can_access_capability_state(
    tmp_path: pathlib.Path,
    runner_user: str,
    path_name: str,
    access_mode: str,
) -> None:
    state = tmp_path / "deploy-state"
    state.mkdir(mode=0o700)
    capability = state / "deploy-capability.sha256"
    capability.write_text("0" * 64 + "\n")
    capability.chmod(0o600)
    protected_path = state if path_name == "state" else capability

    accessible = run_deploy_state_access_check(
        runner_user,
        state,
        capability,
        accessible_path=protected_path,
        accessible_mode=access_mode,
    )

    assert accessible.returncode == 1
    assert "can access deployment capability state" in accessible.stderr


@pytest.mark.parametrize(
    "permitted_action",
    ("verify-bundle", "preflight", "deploy", "health", "commit", "rollback", "status"),
)
def test_installer_rejects_legacy_runner_sudo_path_to_broker(
    permitted_action: str,
) -> None:
    no_broker = run_broker_sudo_access_check("ci-runner")
    # The effective sudo check catches a command granted by alias or wildcard,
    # even when the `sudo -l` report does not contain the literal helper path.
    wildcard_or_alias_grant = run_broker_sudo_access_check(
        "ci-runner", permitted_action=permitted_action
    )

    assert no_broker.returncode == 0
    assert wildcard_or_alias_grant.returncode == 1
    assert "can invoke the deploy broker through sudo" in wildcard_or_alias_grant.stderr


def test_installer_host_awk_detects_retained_docker_gid(
    tmp_path: pathlib.Path,
) -> None:
    status = tmp_path / "status"
    status.write_text("Name:\trunner\nGroups:\t1000 988 1001\n")

    result = run_retained_docker_gid_check(status, 988)

    assert result.returncode == 0
    assert result.stderr == ""


def test_installer_host_awk_accepts_absent_docker_gid(
    tmp_path: pathlib.Path,
) -> None:
    status = tmp_path / "status"
    status.write_text("Name:\trunner\nGroups:\t1000 1001\n")

    result = run_retained_docker_gid_check(status, 988)

    assert result.returncode == 1
    assert result.stderr == ""


def test_installer_host_awk_matches_exact_numeric_group_token(
    tmp_path: pathlib.Path,
) -> None:
    status = tmp_path / "status"
    status.write_text("Name:\trunner\nGroups:\t1000 988 1001\n")

    result = run_retained_docker_gid_check(status, 98)

    assert result.returncode == 1
    assert result.stderr == ""


def test_installer_host_awk_fails_closed_on_bad_status_documents(
    tmp_path: pathlib.Path,
) -> None:
    malformed_documents = (
        "",
        "Name:\trunner\n",
        "Name:\trunner\nGroups:\n",
        "Name:\trunner\nGroups:\t1000 invalid\n",
        "Name:\trunner\nGroups:\t1000\nGroups:\t1001\n",
        "Name:\trunner\nGroups:1000 1001\n",
    )
    for position, document in enumerate(malformed_documents):
        status = tmp_path / f"status-{position}"
        status.write_text(document)
        result = run_retained_docker_gid_check(status, 988)
        assert result.returncode == 2, (document, result)

    missing = run_retained_docker_gid_check(tmp_path / "vanished-status", 988)
    assert missing.returncode == 2
    unreadable = tmp_path / "unreadable-status"
    unreadable.mkdir()
    assert run_retained_docker_gid_check(unreadable, 988).returncode == 2


def test_installer_host_awk_contract_kills_known_silent_bypass_mutants(
    tmp_path: pathlib.Path,
) -> None:
    status = tmp_path / "status"
    status.write_text("Name:\trunner\nGroups:\t1000 988 1001\n")
    malformed = tmp_path / "malformed"
    malformed.write_text("Name:\trunner\n")
    source = installer_function("process_has_group")
    mutants = (
        source.replace("field = 2", "index = 2").replace(
            "field <= NF; field += 1", "index <= NF; index += 1"
        ).replace("$field", "$index"),
        source.replace('("x" $field) == ("x" gid)', "index($field, gid) == 1"),
        source.replace("invalid || groups_seen != 1", "NR == 0"),
    )

    expected = ((status, 988, 0), (status, 98, 1), (malformed, 988, 2))
    for mutant in mutants:
        assert mutant != source
        outcomes = tuple(
            run_retained_docker_gid_check(
                path, gid, function_text=mutant
            ).returncode
            for path, gid, _ in expected
        )
        assert outcomes != tuple(code for _, _, code in expected)


def test_installer_main_pid_gate_accepts_only_live_positive_decimal_pid() -> None:
    live = run_main_pid_check(str(os.getpid()))
    assert live.returncode == 0
    assert live.stdout.strip() == str(os.getpid())

    missing_unit = run_main_pid_check(str(os.getpid()), load_state="not-found")
    assert missing_unit.returncode == 1
    assert "runner unit does not exist" in missing_unit.stderr

    unit_lookup_failure = run_main_pid_check(
        str(os.getpid()), load_state_status=1
    )
    assert unit_lookup_failure.returncode == 1
    assert "runner unit lookup failed" in unit_lookup_failure.stderr

    for invalid in ("", "0", "-1", "12x", "12\n13", "999999999"):
        result = run_main_pid_check(invalid)
        assert result.returncode == 1, (invalid, result)

    systemctl_failure = run_main_pid_check(str(os.getpid()), systemctl_status=1)
    assert systemctl_failure.returncode == 1


def test_installer_account_gate_rejects_primary_docker_group_and_socket_access() -> None:
    primary_group = run_account_dockerless_check(
        "docker ci-runner-ci", socket_accessible=False
    )
    assert primary_group.returncode == 1
    assert "still belongs to docker group" in primary_group.stderr

    socket_access = run_account_dockerless_check(
        "ci-runner-ci", socket_accessible=True
    )
    assert socket_access.returncode == 1
    assert "can still access Docker socket" in socket_access.stderr

    clean = run_account_dockerless_check("ci-runner-ci", socket_accessible=False)
    assert clean.returncode == 0
    identity_error = run_account_dockerless_check(
        "ci-runner-ci", socket_accessible=False, id_status=1
    )
    assert identity_error.returncode == 1
    assert "group lookup failed" in identity_error.stderr


def test_installer_account_gate_kills_primary_group_and_socket_bypass_mutants() -> None:
    source = installer_function("require_runner_account_dockerless")
    group_check = """  if printf '%s\\n' "$runner_groups" | tr ' ' '\\n' | grep -Fxq docker; then
    printf 'install-llm-proxy-deploy: %s still belongs to docker group\\n' \\
      "$runner_user" >&2
    return 1
  fi
"""
    socket_check = """  for access_mode in -r -w; do
    if probe_runuser_access "$runner_user" "$access_mode" /run/docker.sock; then
      printf 'install-llm-proxy-deploy: %s can still access Docker socket\\n' \\
        "$runner_user" >&2
      return 1
    else
      probe_status=$?
      if [ "$probe_status" -ne 1 ]; then
        return 2
      fi
    fi
  done
"""
    group_mutant = source.replace(group_check, "")
    socket_mutant = source.replace(socket_check, "")
    assert group_mutant != source
    assert socket_mutant != source

    assert (
        run_account_dockerless_check(
            "docker ci-runner-ci",
            socket_accessible=False,
            function_text=group_mutant,
        ).returncode
        == 0
    )
    assert (
        run_account_dockerless_check(
            "ci-runner-ci",
            socket_accessible=True,
            function_text=socket_mutant,
        ).returncode
        == 0
    )


def test_installer_process_gate_has_no_conditional_silent_skip() -> None:
    text = INSTALLER.read_text()

    assert '[[ ! "$docker_gid" =~ ^[1-9][0-9]*$ ]]' in text
    assert (
        'runner_pid="$(require_runner_main_pid "$runner_unit" "$proc_root")"'
        in text
    )
    assert (
        'control_group="$(require_runner_control_group "$runner_unit")"' in text
    )
    assert (
        'first_snapshot="$(capture_runner_cgroup_snapshot "$cgroup_path")"'
        in text
    )
    assert (
        'second_snapshot="$(capture_runner_cgroup_snapshot "$cgroup_path")"'
        in text
    )
    assert 'if [ "$first_snapshot" != "$second_snapshot" ]; then' in text
    assert "pgrep" not in text
    assert (
        'require_runner_processes_dockerless "$docker_gid" /proc /sys/fs/cgroup'
        in text
    )
    assert (
        'process_has_group "$proc_root/$runner_pid/status" "$docker_gid"' in text
    )
    assert re.search(r'group_check_status="\$\?"', text)
    assert 'if [ "$group_check_status" -ne 1 ]; then' in text
    assert re.search(r"\]\]\s*&&\s*awk", text) is None
    parser = installer_function("process_has_group")
    assert parser.count("exit ") == 2
    end = parser.index("END {")
    assert "exit " not in parser[:end]


def test_installer_runner_process_gate_checks_main_pid_and_every_child(
    tmp_path: pathlib.Path,
) -> None:
    proc_root = tmp_path / "proc"
    cgroup_root = tmp_path / "cgroup"
    control_group = (
        "/system.slice/actions.runner.Arcanada-one.arcana-prd-ci.service"
    )
    write_process_status(proc_root, "2001", "1000 1001")
    write_process_status(proc_root, "2002", "1000 1001")
    write_cgroup_processes(cgroup_root, control_group, "2002\n", child="worker")
    clean = run_runner_process_gate(
        proc_root,
        "988",
        main_pid="2001",
        pids="2001\n",
        cgroup_root=cgroup_root,
    )
    assert clean.returncode == 0, clean

    (proc_root / "2002" / "status").write_text(
        "Name:\trunner\nGroups:\t1000 988 1001\n"
    )
    retained_child = run_runner_process_gate(
        proc_root,
        "988",
        main_pid="2001",
        pids="2001\n",
        cgroup_root=cgroup_root,
    )
    assert retained_child.returncode == 1
    assert "service retained Docker group" in retained_child.stderr


def test_installer_runner_process_gate_ignores_same_uid_process_outside_unit(
    tmp_path: pathlib.Path,
) -> None:
    proc_root = tmp_path / "proc"
    write_process_status(proc_root, "2001", "1000 1001")
    write_process_status(proc_root, "2999", "1000 988 1001")

    result = run_runner_process_gate(
        proc_root,
        "988",
        main_pid="2001",
        pids="2001\n",
        pgrep_pids="2001\n2999\n",
    )

    assert result.returncode == 0, result


def test_installer_runner_process_gate_requires_exact_systemd_control_group(
    tmp_path: pathlib.Path,
) -> None:
    proc_root = tmp_path / "proc"
    write_process_status(proc_root, "2001", "1000 1001")
    expected = "/system.slice/actions.runner.Arcanada-one.arcana-prd-ci.service"
    clean = run_runner_process_gate(
        proc_root, "988", main_pid="2001", pids="2001\n", control_group=expected
    )
    assert clean.returncode == 0, clean

    for control_group, status in (
        ("", 0),
        ("/user.slice/ci-runner-ci.scope", 0),
        ("/system.slice/actions.runner.other.service", 0),
        (expected, 1),
    ):
        result = run_runner_process_gate(
            proc_root,
            "988",
            main_pid="2001",
            pids="2001\n",
            control_group=control_group,
            control_group_status=status,
        )
        assert result.returncode == 2, (control_group, status, result)


def test_installer_runner_process_gate_fails_closed_on_enumeration_drift(
    tmp_path: pathlib.Path,
) -> None:
    proc_root = tmp_path / "proc"
    write_process_status(proc_root, "2001", "1000 1001")
    write_process_status(proc_root, "2002", "1000 1001")
    cases = (
        ("main-absent", "2001", "2002\n"),
        ("invalid-pid", "2001", "invalid\n"),
        ("empty-cgroup", "2001", ""),
        ("duplicate-pid", "2001", "2001\n2001\n"),
    )
    for name, main_pid, pids in cases:
        result = run_runner_process_gate(
            proc_root,
            "988",
            main_pid=main_pid,
            pids=pids,
        )
        assert result.returncode == 2, (name, result)

    missing_cgroup = run_runner_process_gate(
        proc_root,
        "988",
        main_pid="2001",
        pids=None,
        cgroup_root=tmp_path / "missing-cgroup",
    )
    assert missing_cgroup.returncode == 2
    assert "cgroup enumeration failed" in missing_cgroup.stderr

    vanished_child = run_runner_process_gate(
        proc_root, "988", main_pid="2001", pids="2001\n2999\n"
    )
    assert vanished_child.returncode == 2
    assert "process groups are unreadable" in vanished_child.stderr

    unreadable_status = proc_root / "2003" / "status"
    unreadable_status.mkdir(parents=True)
    unreadable_child = run_runner_process_gate(
        proc_root, "988", main_pid="2001", pids="2001\n2003\n"
    )
    assert unreadable_child.returncode == 2
    assert "process groups are unreadable" in unreadable_child.stderr


def test_installer_runner_process_gate_rejects_symlink_or_incomplete_cgroup_tree(
    tmp_path: pathlib.Path,
) -> None:
    proc_root = tmp_path / "proc"
    write_process_status(proc_root, "2001", "1000 1001")
    control_group = (
        "/system.slice/actions.runner.Arcanada-one.arcana-prd-ci.service"
    )

    real_root = tmp_path / "real-cgroup"
    write_cgroup_processes(real_root, control_group, "2001\n")
    linked_root = tmp_path / "linked-cgroup"
    linked_root.symlink_to(real_root, target_is_directory=True)
    linked_root_result = run_runner_process_gate(
        proc_root,
        "988",
        main_pid="2001",
        pids=None,
        cgroup_root=linked_root,
    )
    assert linked_root_result.returncode == 2
    assert "cgroup root is invalid" in linked_root_result.stderr

    linked_service_root = tmp_path / "linked-service-root"
    real_service = tmp_path / "real-service"
    write_cgroup_processes(real_service, "/", "2001\n")
    service_parent = linked_service_root / "system.slice"
    service_parent.mkdir(parents=True)
    (service_parent / control_group.rsplit("/", 1)[1]).symlink_to(
        real_service, target_is_directory=True
    )
    linked_service = run_runner_process_gate(
        proc_root,
        "988",
        main_pid="2001",
        pids=None,
        cgroup_root=linked_service_root,
    )
    assert linked_service.returncode == 2
    assert "cgroup enumeration failed" in linked_service.stderr

    linked_procs_root = tmp_path / "linked-procs-root"
    service = linked_procs_root / control_group.removeprefix("/")
    service.mkdir(parents=True)
    external_procs = tmp_path / "external-cgroup.procs"
    external_procs.write_text("2001\n")
    (service / "cgroup.procs").symlink_to(external_procs)
    linked_procs = run_runner_process_gate(
        proc_root,
        "988",
        main_pid="2001",
        pids=None,
        cgroup_root=linked_procs_root,
    )
    assert linked_procs.returncode == 2
    assert "cgroup enumeration failed" in linked_procs.stderr

    incomplete_nested_root = tmp_path / "incomplete-nested-root"
    write_cgroup_processes(incomplete_nested_root, control_group, "2001\n")
    (
        incomplete_nested_root
        / control_group.removeprefix("/")
        / "worker"
    ).mkdir()
    incomplete_nested = run_runner_process_gate(
        proc_root,
        "988",
        main_pid="2001",
        pids=None,
        cgroup_root=incomplete_nested_root,
    )
    assert incomplete_nested.returncode == 2
    assert "cgroup enumeration failed" in incomplete_nested.stderr


def test_installer_runner_process_gate_rejects_snapshot_races_and_vanished_entry(
    tmp_path: pathlib.Path,
) -> None:
    proc_root = tmp_path / "proc"
    write_process_status(proc_root, "2001", "1000 1001")
    write_process_status(proc_root, "2002", "1000 1001")
    stable = "F|cgroup.procs\nP|cgroup.procs|2001"
    changed_snapshots = (
        stable + "\nP|cgroup.procs|2002",
        (
            "F|cgroup.procs\n"
            "F|worker/cgroup.procs\n"
            "P|cgroup.procs|2001\n"
            "P|worker/cgroup.procs|2002"
        ),
        "F|cgroup.procs\nP|cgroup.procs|2002",
    )
    for second_snapshot in changed_snapshots:
        result = run_runner_process_gate(
            proc_root,
            "988",
            main_pid="2001",
            pids=None,
            snapshots=(stable, second_snapshot),
        )
        assert result.returncode == 2, (second_snapshot, result)
        assert "cgroup changed during preflight" in result.stderr

    vanished_entry = run_runner_process_gate(
        proc_root,
        "988",
        main_pid="2001",
        pids=None,
        snapshots=(stable, stable),
        second_snapshot_status=1,
    )
    assert vanished_entry.returncode == 2
    assert "cgroup recheck failed" in vanished_entry.stderr


def test_installer_runner_process_gate_rejects_entry_vanishing_after_glob(
    tmp_path: pathlib.Path,
) -> None:
    proc_root = tmp_path / "proc"
    cgroup_root = tmp_path / "cgroup"
    control_group = (
        "/system.slice/actions.runner.Arcanada-one.arcana-prd-ci.service"
    )
    write_process_status(proc_root, "2001", "1000 1001")
    write_cgroup_processes(cgroup_root, control_group, "2001\n")
    disappearing_entry = (
        cgroup_root / control_group.removeprefix("/") / "disappearing"
    )
    disappearing_entry.mkdir()
    (disappearing_entry / "cgroup.procs").write_text("")

    collector = installer_function("collect_runner_cgroup_snapshot_records")
    loop_start = '  for entry in "$cgroup_path"/*; do\n'
    disappearance_hook = loop_start + """    if [ "$entry" = "$MOCK_DISAPPEARING_ENTRY" ]; then
      rm -f "$entry/cgroup.procs"
      rmdir "$entry"
    fi
"""
    hooked_collector = collector.replace(loop_start, disappearance_hook)
    assert hooked_collector != collector

    result = run_runner_process_gate(
        proc_root,
        "988",
        main_pid="2001",
        pids=None,
        cgroup_root=cgroup_root,
        collector_text=hooked_collector,
        extra_env={"MOCK_DISAPPEARING_ENTRY": str(disappearing_entry)},
    )
    assert result.returncode == 2
    assert "cgroup enumeration failed" in result.stderr

    fail_closed = """    elif [ -f "$entry" ]; then
      :
    else
      printf 'install-llm-proxy-deploy: runner cgroup entry vanished or is invalid\\n' >&2
      return 1
"""
    silent_skip_mutant = hooked_collector.replace(fail_closed, "")
    assert silent_skip_mutant != hooked_collector
    disappearing_entry.mkdir()
    (disappearing_entry / "cgroup.procs").write_text("")
    mutant = run_runner_process_gate(
        proc_root,
        "988",
        main_pid="2001",
        pids=None,
        cgroup_root=cgroup_root,
        collector_text=silent_skip_mutant,
        extra_env={"MOCK_DISAPPEARING_ENTRY": str(disappearing_entry)},
    )
    assert mutant.returncode == 0


def test_installer_runner_process_gate_validates_all_statuses_before_retained_result(
    tmp_path: pathlib.Path,
) -> None:
    proc_root = tmp_path / "proc"
    write_process_status(proc_root, "2001", "1000 988 1001")
    snapshot = (
        "F|cgroup.procs\n"
        "P|cgroup.procs|2001\n"
        "P|cgroup.procs|2002"
    )
    result = run_runner_process_gate(
        proc_root,
        "988",
        main_pid="2001",
        pids=None,
        snapshots=(snapshot, snapshot),
    )
    assert result.returncode == 2
    assert "process groups are unreadable" in result.stderr

    source = installer_function("require_runner_processes_dockerless")
    early_return_mutant = source.replace(
        "        retained_group_seen=1",
        "        return 1",
    )
    assert early_return_mutant != source
    mutant = run_runner_process_gate(
        proc_root,
        "988",
        main_pid="2001",
        pids=None,
        snapshots=(snapshot, snapshot),
        gate_text=early_return_mutant,
    )
    assert mutant.returncode == 1


def test_installer_runner_process_gate_kills_main_child_and_pgrep_bypass_mutants(
    tmp_path: pathlib.Path,
) -> None:
    proc_root = tmp_path / "proc"
    cgroup_root = tmp_path / "cgroup"
    control_group = (
        "/system.slice/actions.runner.Arcanada-one.arcana-prd-ci.service"
    )
    write_process_status(proc_root, "2001", "1000 1001")
    write_process_status(proc_root, "2002", "1000 1001")
    write_process_status(proc_root, "2999", "1000 988 1001")
    source = installer_function("require_runner_processes_dockerless")
    main_presence_check = """    if [ "$main_pid_seen" -ne 1 ]; then
      printf 'install-llm-proxy-deploy: runner MainPID vanished during preflight\\n' >&2
      return 2
    fi
"""
    missing_main_mutant = source.replace(main_presence_check, "")
    pgrep_capture_mutant = """capture_runner_cgroup_snapshot() {
  local pid
  printf '%s\n' 'F|cgroup.procs'
  while IFS= read -r pid; do
    printf 'P|cgroup.procs|%s\n' "$pid"
  done < <(pgrep -u ci-runner-ci)
}"""
    collector = installer_function("collect_runner_cgroup_snapshot_records")
    recursive_call = """      collect_runner_cgroup_snapshot_records \\
        "$entry" "$snapshot_root" || return 1"""
    root_only_collector_mutant = collector.replace(recursive_call, "      :")
    assert missing_main_mutant != source
    assert root_only_collector_mutant != collector

    missing_main = run_runner_process_gate(
        proc_root,
        "988",
        main_pid="2001",
        pids="2002\n",
        gate_text=missing_main_mutant,
    )
    assert missing_main.returncode == 0
    write_cgroup_processes(cgroup_root, control_group, "2002\n", child="worker")
    (proc_root / "2002" / "status").write_text("Name:\trunner\nGroups:\t1000 988 1001\n")

    root_only = run_runner_process_gate(
        proc_root,
        "988",
        main_pid="2001",
        pids="2001\n",
        cgroup_root=cgroup_root,
        collector_text=root_only_collector_mutant,
    )
    assert root_only.returncode == 0

    pgrep = run_runner_process_gate(
        proc_root,
        "988",
        main_pid="2001",
        pids="2001\n",
        pgrep_pids="2001\n2999\n",
        capture_text=pgrep_capture_mutant,
    )
    assert pgrep.returncode == 1
    assert "runner service retained Docker group" in pgrep.stderr


def test_installer_runner_process_gate_rejects_invalid_docker_gid_and_mutant(
    tmp_path: pathlib.Path,
) -> None:
    proc_root = tmp_path / "proc"
    write_process_status(proc_root, "2001", "1000 1001")
    for docker_gid in ("", "0", "-1", "98x"):
        result = run_runner_process_gate(
            proc_root, docker_gid, main_pid="2001", pids="2001\n"
        )
        assert result.returncode == 2, (docker_gid, result)

    parser = installer_function("process_has_group")
    parser_mutant = parser.replace(
        "invalid = (gid !~ /^[1-9][0-9]*$/)", "invalid = 0"
    )
    gate = installer_function("require_runner_processes_dockerless")
    gid_check = """  if [[ ! "$docker_gid" =~ ^[1-9][0-9]*$ ]]; then
    printf 'install-llm-proxy-deploy: Docker group GID is invalid\\n' >&2
    return 2
  fi
"""
    gate_mutant = gate.replace(gid_check, "")
    assert parser_mutant != parser
    assert gate_mutant != gate
    mutant = run_runner_process_gate(
        proc_root,
        "98x",
        main_pid="2001",
        pids="2001\n",
        parser_text=parser_mutant,
        gate_text=gate_mutant,
    )
    assert mutant.returncode == 0


def test_installer_fails_closed_on_any_legacy_sudoers_drift(
    tmp_path: pathlib.Path,
) -> None:
    legacy_sudoers = tmp_path / "10-hermes-orch"
    drift = "ci-runner ALL=(ALL) NOPASSWD: ALL\nunexpected extra rule\n"
    legacy_sudoers.write_text(drift)

    result = run_legacy_sudoers_preflight(legacy_sudoers)

    assert result.returncode == 1
    assert "must be removed by the global runner migration" in result.stderr
    assert legacy_sudoers.read_text() == drift


def test_installer_accepts_absent_legacy_sudoers_without_creating_rollback(
    tmp_path: pathlib.Path,
) -> None:
    legacy_sudoers = tmp_path / "10-hermes-orch"

    result = run_legacy_sudoers_preflight(legacy_sudoers)

    assert result.returncode == 0
    assert not legacy_sudoers.exists()
    assert list(tmp_path.iterdir()) == []


def test_installer_absence_preflight_is_idempotent(tmp_path: pathlib.Path) -> None:
    legacy_sudoers = tmp_path / "10-hermes-orch"

    first = run_legacy_sudoers_preflight(legacy_sudoers)
    second = run_legacy_sudoers_preflight(legacy_sudoers)

    assert first.returncode == 0
    assert second.returncode == 0
    assert list(tmp_path.iterdir()) == []


def test_installer_never_archives_or_removes_global_legacy_sudoers() -> None:
    text = INSTALLER.read_text()

    assert "disabled-sudoers" not in text
    assert 'mv -f -- "$legacy_sudoers"' not in text
    assert 'rm -f -- "$legacy_sudoers"' not in text


def test_legacy_sudoers_preflight_runs_before_any_host_mutation() -> None:
    text = INSTALLER.read_text()
    preflight = text.index('require_legacy_sudoers_absent "$legacy_sudoers"')

    assert preflight < text.index('gpasswd --delete "$runner_user" docker')
    assert preflight < text.index("install -d -o root -g root -m 0700")
    assert preflight < text.index('chown root:root "$protected_path"')


def test_watchdog_is_root_owned_hardened_and_recurring() -> None:
    service = SERVICE.read_text()
    timer = TIMER.read_text()

    assert "User=root" in service
    assert "ExecStart=/usr/local/sbin/arcanada-llm-proxy-deploy watchdog %i" in service
    assert "ProtectSystem=strict" in service
    assert "ReadWritePaths=/var/lib/arcanada-llm-proxy-deploy /run/docker.sock" in service
    assert "OnUnitActiveSec=10s" in timer
    assert "arcanada-llm-proxy-rollback@%i.service" in timer
    assert '"enable", "--now"' in (ROOT / "deploy" / "llm_proxy_deploy.py").read_text()
    assert '"disable", "--now"' in (ROOT / "deploy" / "llm_proxy_deploy.py").read_text()


def test_runbook_exposes_only_the_reviewed_operator_flow() -> None:
    text = RUNBOOK.read_text()

    assert "install-llm-proxy-deploy.sh" in text
    assert "workflow_dispatch" in text
    assert "release_sha" in text
    assert "image_digest" in text
    assert "ci_run_id" in text
    assert "root-only" in text
    assert "LLM_PROXY_DEPLOY_CAPABILITY" in text
    assert "stdin" in text
    assert "keep its existing Docker-group membership" in text
    assert "remove Docker-group membership from `ci-runner-ci`" in text
    assert "do not remove Docker access from `ci-runner`" in text
    assert "read:packages" in text
    assert "--password-stdin" in text
    assert "group-readable files under that runner's home and work directories" in text
    assert "/opt/arcanada-llm-proxy/code/.env" in text
    assert "10-hermes-orch" in text
    assert "global runner migration" in text
    assert "/root/SUP-0016-runner-evacuation-prestate.Mh5MJaqY" in text
    assert "sha256sum -c" in text
    assert "privilege-surfaces.tar.gz" in text
    assert "tar -xOf" in text
    assert "cmp --silent" in text
    assert "installer never removes or archives this global sudoers file" in text
    assert "docker compose up" not in text
    assert "git reset --hard" not in text


def test_dependency_docs_match_the_audited_starlette_pin() -> None:
    for path in (README, ARCHITECTURE):
        text = path.read_text()
        assert "Starlette 1.3.1" in text
        assert "Starlette 1.0.0" not in text


def test_sudo_command_probe_accepts_only_exact_denial_and_expected_access() -> None:
    denied = "User ci-runner is not allowed to run sudo on arcana-prd."
    allowed = "/usr/local/sbin/arcanada-llm-proxy-deploy health sample"

    assert run_sudo_command_probe(1, denied).returncode == 0
    assert run_sudo_command_probe(1, "").returncode == 0
    no_command = run_sudo_command_probe(1, "", command_args=())
    assert no_command.returncode == 2
    assert "requires a command" in no_command.stderr
    assert run_sudo_command_probe(0, allowed).returncode == 1

    unexpected_denial = run_sudo_command_probe(1, "sudo: a password is required")
    assert unexpected_denial.returncode == 2
    assert "unexpected denial output" in unexpected_denial.stderr

    unexpected_status = run_sudo_command_probe(2, denied)
    assert unexpected_status.returncode == 2
    assert "exited unexpectedly (2)" in unexpected_status.stderr

    unexpected_allowed_output = run_sudo_command_probe(0, "sudo query succeeded")
    assert unexpected_allowed_output.returncode == 2
    assert "unexpected output" in unexpected_allowed_output.stderr

    malformed_allowed_output = run_sudo_command_probe(
        0,
        "/usr/local/sbin/arcanada-llm-proxy-deploy health sample\n"
        "unexpected extra output",
    )
    assert malformed_allowed_output.returncode == 2
    assert "unexpected output" in malformed_allowed_output.stderr

    extra_denial_output = run_sudo_command_probe(1, denied + "\nextra")
    assert extra_denial_output.returncode == 2

    wrong_host_denial = run_sudo_command_probe(
        1, "User ci-runner is not allowed to run sudo on another-host."
    )
    assert wrong_host_denial.returncode == 2


def test_sudo_policy_probe_distinguishes_no_grant_from_probe_errors() -> None:
    denied = "User ci-runner is not allowed to run sudo on arcana-prd."
    allowed_grant = (
        "    (root) NOSETENV: NOPASSWD: /usr/local/sbin/arcanada-llm-proxy-deploy "
        "verify-bundle *, /usr/local/sbin/arcanada-llm-proxy-deploy preflight, "
        "/usr/local/sbin/arcanada-llm-proxy-deploy deploy * * * *, "
        "/usr/local/sbin/arcanada-llm-proxy-deploy health *, "
        "/usr/local/sbin/arcanada-llm-proxy-deploy commit * *, "
        "/usr/local/sbin/arcanada-llm-proxy-deploy rollback * *, "
        "/usr/local/sbin/arcanada-llm-proxy-deploy status *"
    )
    allowed = "\n".join(
        (
            "Matching Defaults entries for ci-runner-ci on arcana-prd:",
            "    env_reset, mail_badpass, secure_path=/usr/local/sbin\\:/usr/local/bin\\:/usr/sbin\\:/usr/bin\\:/sbin\\:/bin\\:/snap/bin, use_pty",
            "User ci-runner-ci may run the following commands on arcana-prd:",
            allowed_grant,
        )
    )

    assert run_sudo_policy_probe(1, denied, "ci-runner").returncode == 1
    required_grant_denied = run_sudo_policy_probe(1, denied.replace("ci-runner ", "ci-runner-ci "))
    assert required_grant_denied.returncode == 2
    assert "required sudo grant missing" in required_grant_denied.stderr
    accepted = run_sudo_policy_probe(0, allowed)
    assert accepted.returncode == 0
    assert accepted.stdout == allowed + "\n"

    assert run_sudo_policy_probe(1, "sudo: unknown user").returncode == 2
    assert run_sudo_policy_probe(2, denied).returncode == 2
    assert run_sudo_policy_probe(0, "unrecognized report").returncode == 2


def read_sudo_policy_fixture(runner_user: str) -> str:
    output = (ROOT / "tests" / "fixtures" / f"sudo-policy-shared-{runner_user}.txt").read_text()
    if runner_user == "ci-runner-ci":
        # Render the exact command list from the sudoers alias the installer writes.
        (commands,) = re.findall(
            r"^\s*'Cmnd_Alias ARCANADA_LLM_PROXY_DEPLOY = ([^'\n]+)'$",
            INSTALLER.read_text(),
            flags=re.MULTILINE,
        )
        output += f"    (root) NOSETENV: NOPASSWD: {commands}\n"
    return output


@pytest.mark.parametrize("runner_user", ("ci-runner-ci", "ci-runner"))
def test_sudo_policy_probe_accepts_synthetic_shared_output(runner_user: str) -> None:
    output = read_sudo_policy_fixture(runner_user)
    accepted = run_sudo_policy_probe(0, output, runner_user)

    assert accepted.returncode == 0, accepted.stderr
    assert accepted.stdout == output


@pytest.mark.parametrize(
    "mutation",
    ("duplicate", "widened", "runas-defaults", "missing", "wrong-runner", "matching-defaults"),
)
def test_sudo_policy_probe_refuses_llm_proxy_policy_mutants(mutation: str) -> None:
    broker = "/usr/local/sbin/arcanada-llm-proxy-deploy"
    original = read_sudo_policy_fixture("ci-runner-ci")
    (grant,) = [line for line in original.splitlines() if broker in line]
    runner_user = "ci-runner-ci"
    if mutation == "duplicate":
        output = original + grant + "\n"
    elif mutation == "widened":
        output = original.replace(grant, f"    (root) NOSETENV: NOPASSWD: {broker} *", 1)
    elif mutation == "runas-defaults":
        output = original.replace("\n\nUser ", f'\n    Defaults!{broker} deploy * env_keep+="EXTRA"\n\nUser ', 1)
    elif mutation == "missing":
        output = original.replace(grant + "\n", "", 1)
    elif mutation == "wrong-runner":
        runner_user = "ci-runner"
        original = read_sudo_policy_fixture(runner_user)
        output = original + grant + "\n"
    else:
        output = original.replace("use_pty", "!use_pty", 1)

    assert output != original
    assert run_sudo_policy_probe(0, original, runner_user).returncode == 0
    refused = run_sudo_policy_probe(0, output, runner_user)
    assert refused.returncode == 2
    assert "sudo policy probe returned unexpected output" in refused.stderr


@pytest.mark.parametrize("runner_user", ("ci-runner", "ci-runner-ci"))
@pytest.mark.parametrize(
    "grant",
    (
        "(root) NOPASSWD: ALL",
        "(ALL) NOPASSWD: /usr/local/sbin/*",
        "(root) NOPASSWD: /usr/local/sbin/",
        "(root) NOPASSWD: /usr/local/*",
        "(root) NOPASSWD: /usr/local/sbin/[a-z]*",
        "(root) NOPASSWD: ^/usr/local/sbin/.*$",
        "(root) NOPASSWD: sudoedit /etc/example.conf",
        "(root) NOPASSWD: /bin/sh",
        "(root) NOPASSWD: /usr/bin/env *",
        "(root) NOPASSWD: /usr/bin/systemctl *",
        "(root) NOPASSWD: /usr/local/sbin/example-tenant-deploy status, ALL",
        "(root) SETENV: NOPASSWD: /usr/local/sbin/example-tenant-deploy status",
    ),
)
def test_sudo_policy_probe_refuses_broad_grants(runner_user: str, grant: str) -> None:
    original = read_sudo_policy_fixture(runner_user)
    assert run_sudo_policy_probe(0, original, runner_user).returncode == 0
    refused = run_sudo_policy_probe(0, f"{original}    {grant}\n", runner_user)

    assert refused.returncode == 2
    assert "sudo policy probe returned unexpected output" in refused.stderr


@pytest.mark.parametrize(
    "defaults",
    (
        'Defaults!ALL env_keep+="EXAMPLE_VAR"',
        'Defaults!/usr/local/sbin/* env_keep+="EXAMPLE_VAR"',
        'Defaults>root env_keep+="EXAMPLE_VAR"',
    ),
)
def test_sudo_policy_probe_refuses_defaults_that_can_cover_the_broker(defaults: str) -> None:
    original = read_sudo_policy_fixture("ci-runner-ci")
    assert run_sudo_policy_probe(0, original).returncode == 0
    mutated = original.replace("\n\nUser ", f"\n    {defaults}\n\nUser ", 1)

    assert mutated != original
    assert run_sudo_policy_probe(0, mutated).returncode == 2


@pytest.mark.parametrize(
    ("expected_text", "replacement"),
    (
        ("Runas and Command-specific defaults for ci-runner-ci:", "Runas and Command-specific defaults for another-user:"),
        ("    Defaults!", "Defaults!"),
        ("    (root) NOPASSWD: /usr/bin/systemctl", "(root) NOPASSWD: /usr/bin/systemctl"),
        ("\n\nUser ", "\nUnexpected unindented section\n\nUser "),
        ("\n\nUser ", "\n\nRunas and Command-specific defaults for ci-runner-ci:\n\nUser "),
        ("fixture-host:", "fixture-host: unexpected"),
        ("use_pty", 'use_pty, env_keep+="EXTRA"'),
        ("use_pty\n", "use_pty\n    # unexpected sudo default\n"),
    ),
)
def test_sudo_policy_probe_refuses_malformed_reports(expected_text: str, replacement: str) -> None:
    output = read_sudo_policy_fixture("ci-runner-ci")
    malformed = output.replace(expected_text, replacement, 1)
    assert malformed != output
    assert run_sudo_policy_probe(0, output).returncode == 0
    assert run_sudo_policy_probe(0, malformed).returncode == 2


def test_runuser_probe_distinguishes_access_denial_from_probe_errors() -> None:
    permission_denied = "runuser: failed to execute test: Permission denied"

    assert run_runuser_access_probe(0, "").returncode == 0
    assert run_runuser_access_probe(1, "").returncode == 1
    assert run_runuser_access_probe(1, permission_denied).returncode == 1

    unexpected_output = run_runuser_access_probe(1, "runuser: account lookup failed")
    assert unexpected_output.returncode == 2
    assert "failed unexpectedly" in unexpected_output.stderr

    unexpected_status = run_runuser_access_probe(2, "")
    assert unexpected_status.returncode == 2
    assert "exited unexpectedly (2)" in unexpected_status.stderr

    successful_output = run_runuser_access_probe(0, "unexpected text")
    assert successful_output.returncode == 2
    assert "unexpected output" in successful_output.stderr


def test_missing_access_probe_binaries_abort_with_clear_errors(
    tmp_path: pathlib.Path,
) -> None:
    missing_sudo = tmp_path / "empty-path"
    missing_sudo.mkdir()
    no_sudo = run_access_probe_binary_check(str(missing_sudo))
    assert no_sudo.returncode == 1
    assert "required access probe command is missing: sudo" in no_sudo.stderr

    runuser_path = tmp_path / "sudo-only-path"
    runuser_path.mkdir()
    fake_sudo = runuser_path / "sudo"
    fake_sudo.write_text("#!/bin/sh\nexit 0\n")
    fake_sudo.chmod(0o755)
    no_runuser = run_access_probe_binary_check(str(runuser_path))
    assert no_runuser.returncode == 1
    assert "required access probe command is missing: runuser" in no_runuser.stderr

    sudo_runuser_path = tmp_path / "sudo-runuser-path"
    sudo_runuser_path.mkdir()
    for probe_binary in ("sudo", "runuser"):
        fake_binary = sudo_runuser_path / probe_binary
        fake_binary.write_text("#!/bin/sh\nexit 0\n")
        fake_binary.chmod(0o755)
    no_hostname = run_access_probe_binary_check(str(sudo_runuser_path))
    assert no_hostname.returncode == 1
    assert "required access probe command is missing: hostname" in no_hostname.stderr

    no_sudo_probe = run_sudo_command_probe(
        1,
        "User ci-runner is not allowed to run sudo on arcana-prd.",
        path=str(missing_sudo),
    )
    assert no_sudo_probe.returncode == 2
    assert "sudo access probe command is missing" in no_sudo_probe.stderr

    no_runuser_probe = run_runuser_access_probe(
        1,
        "",
        path=str(missing_sudo),
    )
    assert no_runuser_probe.returncode == 2
    assert "runuser access probe command is missing" in no_runuser_probe.stderr


def workflow_step(workflow_file: pathlib.Path, job: str, name: str) -> dict:
    workflow = yaml.safe_load(workflow_file.read_text())
    return next(candidate for candidate in workflow["jobs"][job]["steps"] if candidate.get("name") == name)


@pytest.mark.parametrize(("fault", "commands"), [
    ("none", ["pull", "oci", "release", "marker"]),
    ("pull", ["pull"]),
    ("oci", ["pull", "oci"]),
    ("release", ["pull", "oci", "release"]),
    ("marker", ["pull", "oci", "release", "marker"]),
])
def test_registry_verification_runs_exact_workflow_body(fault, commands):
    body = workflow_step(CI, "verify-published-image", "Pull and verify exact registry artifact")["run"]
    stub = r'''
docker() {
    local event
    case "$1 ${2:-}" in
        'pull ghcr.io/arcanada-one/arcanada-llm-proxy@'*) event=pull ;;
        'image inspect')
            if [[ "$4" == *org.opencontainers.image.revision* ]]; then event=oci
            elif [[ "$4" == *io.arcanada.release_sha* ]]; then event=release
            else return 99; fi ;;
        'run --rm')
            [[ "$*" == *'--network none --entrypoint /bin/cat'* && "${!#}" == /app/app/source-revision ]] || return 99
            event=marker ;;
        *) return 99 ;;
    esac
    [[ "$*" == *"ghcr.io/arcanada-one/arcanada-llm-proxy@$IMAGE_DIGEST"* ]] || return 99
    printf '%s\n' "$event" >&2
    if [[ "$event" == "$FAULT" ]]; then
        if [[ "$event" == pull ]]; then return 42; fi
        printf '%s\n' wrong-revision
    elif [[ "$event" != pull ]]; then
        printf '%s\n' "$RELEASE_SHA"
    fi
}
'''
    result = subprocess.run(
        ["/bin/bash", "-ec", stub + body], text=True, capture_output=True, timeout=5,
        env={"PATH": os.defpath, "RELEASE_SHA": RELEASE_FIXTURE, "IMAGE_DIGEST": DIGEST_FIXTURE, "FAULT": fault},
    )
    assert (result.returncode == 0) == (fault == "none")
    assert result.stderr.splitlines() == commands


@pytest.mark.parametrize(("fault", "calls"), [
    ("none", ["verify-bundle", "preflight"]),
    ("sha", []),
    ("mode", []),
    ("bundle", []),
    ("verify-bundle", ["verify-bundle"]),
    ("preflight", ["verify-bundle", "preflight"]),
])
def test_installed_boundary_preflight_uses_exact_workflow_body(fault, calls):
    body = workflow_step(DEPLOY, "cutover", "Verify installed root boundary")["run"]
    stub = r'''
git() {
    [[ "$FAULT" != sha ]] && printf '%s\n' "$RELEASE_SHA" || printf '%s\n' wrong
}
stat() {
    [[ "$FAULT" != mode ]] && printf '%s\n' root:root:755 || printf '%s\n' root:root:777
}
sha256sum() {
    case "$1" in
      deploy/llm_proxy_deploy.py) printf '%s\n' helper ;;
      *@.service) printf '%s\n' service ;;
      *@.timer) printf '%s\n' timer ;;
      /usr/local/sbin/arcanada-llm-proxy-deploy)
        [[ "$FAULT" != bundle ]] && printf '%s\n' helper || printf '%s\n' wrong ;;
      *) return 99 ;;
    esac
}
sudo() {
    [[ "$1" == -n && "$2" == /usr/local/sbin/arcanada-llm-proxy-deploy ]] || return 99
    printf '%s\n' "$3" >&2
    if [[ "$3" == verify-bundle ]]; then [[ "$4 $5 $6" == 'helper service timer' ]] || return 99; fi
    [[ "$FAULT" != "$3" ]]
}
'''
    result = subprocess.run(
        ["/bin/bash", "-ec", stub + body], text=True, capture_output=True, timeout=5,
        env={"PATH": os.defpath, "RELEASE_SHA": RELEASE_FIXTURE, "FAULT": fault},
    )
    assert (result.returncode == 0) == (fault == "none")
    assert result.stderr.splitlines() == calls


@pytest.mark.parametrize(("event", "first_read", "second_read", "status"), [
    ("workflow_run", "current", "stale", 0),
    ("workflow_dispatch", "current", "stale", 1),
    ("workflow_run", "current", "error", 1),
    ("workflow_run", "stale", None, 0),
    ("workflow_run", "nul", None, 1),
    ("workflow_dispatch", "nul", None, 1),
    ("workflow_run", "current", "nul", 1),
    ("workflow_dispatch", "current", "nul", 1),
    ("workflow_run", "duplicate-sha", None, 1),
    ("workflow_dispatch", "duplicate-sha", None, 1),
    ("workflow_run", "current", "duplicate-sha", 1),
    ("workflow_dispatch", "current", "duplicate-sha", 1),
])
def test_second_live_read_and_ghcr_logout(tmp_path, event, first_read, second_read, status):
    authorize = workflow_step(DEPLOY, "cutover", "Establish GHCR login for this run")
    activation = workflow_step(DEPLOY, "cutover", "Cut over exact digest")
    logout = workflow_step(DEPLOY, "cutover", "Remove GHCR credentials")
    assert activation["if"] == "steps.authorization.outputs.superseded != 'true'"
    assert logout["if"] == "always() && steps.authorization.outputs.login_attempted == 'true'"

    curl = tmp_path / "curl"
    curl.write_text(
        "#!/bin/bash\n"
        "IFS= read -r header; [[ $header == 'Authorization: Bearer synthetic-token' ]] || exit 99\n"
        "[[ $TIP != error ]] || exit 22\n"
        "if [[ $TIP == nul ]]; then\n"
        "  printf '{\"ref\":\"refs/heads/main\",\"object\":{\"type\":\"commit\",\"sha\":\"%s\\0%s\"}}\\n200' "
        "\"${RELEASE_SHA:0:20}\" \"${RELEASE_SHA:20}\"\n"
        "  exit 0\n"
        "fi\n"
        "if [[ $TIP == duplicate-sha ]]; then\n"
        "  printf '{\"ref\":\"refs/heads/main\",\"object\":{\"type\":\"commit\",\"sha\":\"%s\",\"sha\":\"%s\"}}\\n200' "
        "\"${RELEASE_SHA//a/f}\" \"$RELEASE_SHA\"\n"
        "  exit 0\n"
        "fi\n"
        "printf '{\"ref\":\"refs/heads/main\",\"object\":{\"type\":\"commit\",\"sha\":\"%s\"}}\\n200' \"$TIP\"\n"
    )
    curl.chmod(0o700)
    stub = r'''
sudo() {
    case "$3" in
      login) [[ "$(cat)" == synthetic-token ]] || return 99 ;;
      logout) ;;
      *) return 99 ;;
    esac
    printf '%s\n' "$3" >> "$TRACE"
}
'''
    output = tmp_path / "output"
    output.touch()
    trace = tmp_path / "trace"
    tips = {"stale": "f" * 40, "current": RELEASE_FIXTURE}
    loader = {key: os.environ[key] for key in ("LD_LIBRARY_PATH",) if key in os.environ}
    env = {**loader, "PATH": f"{tmp_path}:{os.environ['PATH']}", "GITHUB_EVENT_NAME": event,
           "GITHUB_API_URL": "https://api.example.invalid", "GITHUB_REPOSITORY": "Dummy/repo",
           "GITHUB_OUTPUT": str(output), "TRACE": str(trace), "GHCR_LOGIN": "/fixture/login",
           "GHCR_ACTOR": "fixture", "RELEASE_SHA": RELEASE_FIXTURE, "IMAGE_DIGEST": DIGEST_FIXTURE,
           "CI_RUN_ID": "123", "GITHUB_RUN_ID": "321", "GITHUB_RUN_ATTEMPT": "1"}

    result = subprocess.run(
        ["/bin/bash", "-ec", stub + authorize["run"]], cwd=ROOT, timeout=10,
        env={**env, "TIP": tips.get(first_read, first_read), "LP_STEP_API_TOKEN": "synthetic-token"},
        capture_output=True,
    )
    assert result.returncode == (status if second_read is None else 0), result.stderr
    recorded = output.read_text()
    if second_read is None:
        assert ("superseded=true" in recorded) == (first_read == "stale")
        assert not trace.exists()
    else:
        assert "login_attempted=true" in recorded
        result = subprocess.run(
            ["/bin/bash", "-ec", stub + activation["run"]], cwd=ROOT, timeout=10,
            env={**env, "TIP": tips.get(second_read, second_read), "LP_STEP_API_TOKEN": "synthetic-token",
                 "LP_STEP_CAPABILITY": "c" * 64},
            capture_output=True,
        )
        assert result.returncode == status, result.stderr
    if {first_read, second_read} & {"nul", "duplicate-sha"}:
        assert b"could not read live main tip" in result.stderr
    if "login_attempted=true" in recorded:
        subprocess.run(["/bin/bash", "-ec", stub + logout["run"]], env=env, timeout=5, check=True)
        assert trace.read_text().splitlines() == ["login", "logout"]
    assert "activation_attempted" not in output.read_text()


@pytest.mark.parametrize("damaged", [None, "helper", "service", "timer"])
def test_installer_exact_bundle_prefix_in_sandbox(tmp_path, damaged):
    import hashlib

    copied = tmp_path / "deploy"
    copied.mkdir()
    bundle = {"helper": ROOT / "deploy/llm_proxy_deploy.py", "service": SERVICE, "timer": TIMER}
    for path in bundle.values():
        shutil.copyfile(path, copied / path.name)
    digests = [hashlib.sha256(path.read_bytes()).hexdigest() for path in bundle.values()]
    if damaged:
        (copied / bundle[damaged].name).write_text("deliberately different fixture bytes\n")
    prefix = INSTALLER.read_text().split("# INFRA-0417:", 1)[0]
    assert prefix.count('test "$(sha256sum') == 3
    assert "systemctl" not in prefix and "install -" not in prefix
    fixture = copied / INSTALLER.name
    fixture.write_text(prefix + "\nprintf 'exact bundle accepted\\n'\n")
    stubs = tmp_path / "fixture-env"
    stubs.write_text("id() { printf '0\\n'; }\nsudo() { exit 91; }\nrunuser() { exit 92; }\nhostname() { exit 93; }\n")
    result = subprocess.run(
        ["/bin/bash", str(fixture), *digests, "d" * 64], cwd=tmp_path,
        env={"PATH": os.defpath, "BASH_ENV": str(stubs)}, text=True, capture_output=True, timeout=5,
    )
    assert result.returncode == (0 if damaged is None else 1)
    assert ("exact bundle accepted" in result.stdout) == (damaged is None)
