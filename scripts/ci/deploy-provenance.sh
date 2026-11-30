#!/usr/bin/env bash
set -euo pipefail

fail() { printf '%s\n' "$*" >&2; exit 1; }

validate_github_json() {
  # jq keeps the last value of a duplicate member. Validate the original bytes
  # first, then pass the unchanged body to the endpoint-specific jq checks.
  python3 -I -c '
import json
import sys


def unique_members(pairs):
    members = {}
    for key, value in pairs:
        if key in members:
            raise ValueError("duplicate JSON member")
        members[key] = value
    return members


def reject_constant(_):
    raise ValueError("invalid JSON constant")


body, separator, status = sys.stdin.buffer.read().rpartition(b"\n")
if not separator or status != b"200":
    sys.exit(1)
try:
    json.loads(body.decode("utf-8"), object_pairs_hook=unique_members, parse_constant=reject_constant)
except (ValueError, RecursionError):
    sys.exit(1)
sys.stdout.buffer.write(body)
'
}

github_json() {
  [[ -n "${api_token:-}" && "$api_token" != *$'\r'* && "$api_token" != *$'\n'* ]] ||
    fail 'GitHub API credential is missing or invalid'
  printf 'Authorization: Bearer %s\n' "$api_token" |
    curl --disable --fail --silent --show-error --noproxy '*' \
      --connect-timeout 5 --max-time 20 --header @- \
      --write-out '\n%{http_code}' \
      --header 'Accept: application/vnd.github+json' \
      --header 'X-GitHub-Api-Version: 2022-11-28' \
      --header 'Cache-Control: no-cache' \
      "${GITHUB_API_URL}/repos/${GITHUB_REPOSITORY}/$1" |
    validate_github_json
}

current_tip() {
  local release="$1" response tip
  [[ "$release" =~ ^[0-9a-f]{40}$ ]] || fail 'invalid release SHA'
  response="$(github_json git/ref/heads/main)" || fail 'could not read live main tip'
  tip="$(jq -ers '
    select(length == 1) | .[0] |
    select(.ref == "refs/heads/main" and .object.type == "commit") |
    .object.sha | strings | select(length == 40 and test("^[0-9a-f]{40}$"))
  ' <<<"$response")" || fail 'invalid live main tip response'
  if [[ "$tip" == "$release" ]]; then
    printf 'true\n'
  elif [[ "$GITHUB_EVENT_NAME" == workflow_run ]]; then
    printf 'false\n'
  else
    fail 'manual deployment requires the current main SHA'
  fi
}

resolve_run() {
  local release run_id attempt response jobs current
  case "$GITHUB_EVENT_NAME" in
    workflow_run)
      release="$EVENT_RELEASE_SHA"
      run_id="$EVENT_CI_RUN_ID"
      attempt="$EVENT_CI_RUN_ATTEMPT"
      [[ "$attempt" =~ ^[1-9][0-9]{0,9}$ ]] || fail 'invalid triggering CI attempt'
      ;;
    workflow_dispatch)
      release="$MANUAL_RELEASE_SHA"
      run_id="$MANUAL_CI_RUN_ID"
      attempt=''
      [[ "$GITHUB_REF" == refs/heads/main && "$GITHUB_SHA" == "$release" ]] ||
        fail 'dispatch must target the requested main SHA'
      ;;
    *) fail 'unsupported deploy event' ;;
  esac
  [[ "$run_id" =~ ^[1-9][0-9]{0,19}$ ]] || fail 'invalid CI run ID'
  current="$(current_tip "$release")" || exit 1
  if [[ "$current" == false ]]; then
    printf 'superseded=true\n' >>"$GITHUB_OUTPUT"
    printf 'Skipping superseded automatic release %s\n' "$release"
    return 0
  fi

  response="$(github_json "actions/runs/$run_id")" || fail 'could not read CI run'
  attempt="$(jq -ers --arg release "$release" --arg repo "$GITHUB_REPOSITORY" \
    --arg id "$run_id" --arg attempt "$attempt" '
    select(length == 1) | .[0] |
    select((.id | numbers | tostring) == $id and .head_sha == $release and
      .head_repository.full_name == $repo and .head_branch == "main" and
      .event == "push" and .status == "completed" and .conclusion == "success" and
      .path == ".github/workflows/ci.yml") |
    .run_attempt | numbers | tostring |
    select(test("^[1-9][0-9]{0,9}$") and ($attempt == "" or . == $attempt))
  ' <<<"$response")" || fail 'CI run does not match the successful main release attempt'

  jobs="$(github_json "actions/runs/$run_id/attempts/$attempt/jobs?per_page=100")" ||
    fail 'could not read exact CI attempt jobs'
  jq -es '
    select(length == 1) | .[0] |
    type == "object" and (.jobs | type == "array") and
    (.total_count | type == "number") and
    (.total_count == (.jobs | length)) and
    all(.jobs[]; type == "object" and (.name | type == "string")) and
    ([.jobs[] | select(.name == "publish-image" or .name == "verify-published-image")] |
      length == 2 and
      ([.[].name] | sort == ["publish-image", "verify-published-image"]) and
      all(.[]; .status == "completed" and .conclusion == "success"))
  ' <<<"$jobs" >/dev/null || fail 'exact CI attempt did not publish and verify the image'

  printf 'release_sha=%s\nci_run_id=%s\nci_run_attempt=%s\n' \
    "$release" "$run_id" "$attempt" >>"$GITHUB_OUTPUT"
}

published_digest() {
  local manifest="$1" digest
  [[ -f "$manifest" && ! -L "$manifest" ]] || fail 'missing publication identity'
  digest="$(jq -ers --arg release "$RELEASE_SHA" --arg id "$CI_RUN_ID" \
    --arg attempt "$CI_RUN_ATTEMPT" '
    select(length == 1) | .[0] |
    select(.release_sha == $release and .ci_run_id == $id and .ci_run_attempt == $attempt) |
    .image_digest | strings | select(length == 71 and test("^sha256:[0-9a-f]{64}$"))
  ' "$manifest")" || fail 'publication identity does not match this CI run attempt'
  if [[ "$GITHUB_EVENT_NAME" == workflow_dispatch && "$digest" != "$MANUAL_IMAGE_DIGEST" ]]; then
    fail 'manual digest differs from the verified CI publication'
  fi
  printf 'image_digest=%s\n' "$digest" >>"$GITHUB_OUTPUT"
}

unset GH_TOKEN GHCR_TOKEN DEPLOY_CAPABILITY LLM_PROXY_DEPLOY_CAPABILITY api_token
if [[ "${1:-}" == resolve || "${1:-}" == current ]]; then
  IFS= read -r api_token || fail 'GitHub API credential is missing from stdin'
fi
case "${1:-}" in
  resolve) resolve_run ;;
  current) current_tip "$2" ;;
  digest) published_digest "$2" ;;
  *) fail 'expected resolve, current, or digest' ;;
esac
