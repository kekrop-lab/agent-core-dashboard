#!/usr/bin/env bash
# publish-dashboard.sh — snapshot-publish a release tag to the public mirror.
#
# Project-specific to THIS repository's own CI (dashboard #3) — never vendored, never
# touched by bootstrap.sh, never shipped to a consumer. Adapted from agent-core's own
# scripts/publish-release.sh, with one deliberate deviation: THIS project publishes a
# CURATED tree, not the tag's full tree — see the allowlist below. This private
# repository's own tooling (`.claude/**`, `CLAUDE.md`) never leaves it; the public
# mirror carries only the dashboard artifact itself.
#
# Runs only in the `publish-release` CI job of `.gitlab-ci.yml`, on a vX.Y.Z tag
# pipeline in THIS (private/local) project. Builds ONE synthetic commit carrying ONLY
# the allowlisted files as they lie in the tagged commit — no task/branch history, no
# intermediate commits, no `.claude/**` or `CLAUDE.md` — chains it onto the public
# mirror's existing `master` tip (if any), tags it with the same vX.Y.Z, and pushes
# commit + tag to the public remote. Also repoints the public project's default branch
# `main` -> `master`, and creates a GitLab Release from the annotated tag's message —
# no install.sh / release-asset step: there is nothing to install here, the Release
# description is just the tag notes.
#
# Idempotent: if the tag already exists on the public remote, the publish step is a
# no-op; the default-branch step is safe to repeat unconditionally (setting it to its
# current value is a no-op on GitLab's side too); the release step re-uses an existing
# Release, so a re-run neither duplicates it nor fails on it.
#
# Required env:
#   CI_COMMIT_TAG          - the release tag being published (vX.Y.Z), set by GitLab CI
#   CI_COMMIT_SHA           - the commit the tag points to, set by GitLab CI
#   PUBLIC_PUBLISH_TOKEN    - masked+protected CI/CD variable, api + write_repository
#                             scope on the public project
#
# Never echo PUBLIC_PUBLISH_TOKEN. It is a *masked* CI/CD variable, so GitLab's own log
# masking redacts any accidental occurrence of its value in job output — but this
# script still avoids printing the credentialed URL anywhere, belt and braces.

set -euo pipefail

TAG="${CI_COMMIT_TAG:?CI_COMMIT_TAG is required — this script only runs on a tag pipeline}"
COMMIT_SHA="${CI_COMMIT_SHA:?CI_COMMIT_SHA is required}"
TOKEN="${PUBLIC_PUBLISH_TOKEN:?PUBLIC_PUBLISH_TOKEN CI/CD variable is not set}"

PUBLIC_HOST="gitlab.com"
PUBLIC_PATH="kekrop-lab/agent-core/dashboard"
PUBLIC_PATH_ENC="kekrop-lab%2Fagent-core%2Fdashboard"
AUTH_URL="https://publish-bot:${TOKEN}@${PUBLIC_HOST}/${PUBLIC_PATH}.git"
API_BASE="https://${PUBLIC_HOST}/api/v4/projects/${PUBLIC_PATH_ENC}"
# Credential-free — safe to print.
PUBLIC_WEB_URL="https://${PUBLIC_HOST}/${PUBLIC_PATH}"

# The curated tree (THE deviation from agent-core's full-tree publish, dashboard #3):
# only these paths cross into the public mirror. A listed file missing from the tag is
# a hard failure, never a silent skip — see the loop below.
#
# This is the single source of the allowlist: the CI `lint` job's allowlist-drift oracle
# (.gitlab-ci.yml) parses this exact line rather than carrying a second copy — never
# duplicate the list there.
ALLOWLIST="README.md LICENSE build.py ci/check_data.py index.html .gitlab-ci.yml .gitignore scripts/publish-dashboard.sh"

# Only ever asked to run for a real release tag; guard again here so a stray
# invocation is a clean no-op rather than a confusing failure.
case "$TAG" in
  v[0-9]*.[0-9]*.[0-9]*) ;;
  *)
    echo "publish-dashboard: '${TAG}' is not a vX.Y.Z release tag — nothing to publish."
    exit 0
    ;;
esac

echo "publish-dashboard: publishing ${TAG} to ${PUBLIC_PATH} (branch master)"

# `git ls-remote --exit-code` returns 2 for "no matching ref" but 128 for a genuine
# request failure (bad/expired token, DNS, network) — the two must not be conflated,
# or a real failure reads as "not published yet" and this (non-idempotent,
# can't-be-undone-after-the-fact) job proceeds to publish on a false premise. Capture
# the exit code and branch on it explicitly, following the same idiom agent-core uses
# for this exact trap in its own scripts/publish-release.sh.
TAG_LS_EXIT=0
git ls-remote --exit-code --tags "$AUTH_URL" "refs/tags/${TAG}" >/dev/null 2>&1 || TAG_LS_EXIT=$?
case "$TAG_LS_EXIT" in
  0)
    echo "publish-dashboard: refs/tags/${TAG} already exists on the public remote — publish step is a no-op."
    ;;
  2)
    # Build the curated tree via a temp index — never touches the working tree or the
    # real index, and never carries a file the allowlist doesn't name. `mktemp` then
    # `rm` (rather than `mktemp -u`) so GIT_INDEX_FILE names a path that does not yet
    # exist: `git update-index` on an existing-but-empty file fails ("index file
    # smaller than expected"), it only auto-creates a genuinely absent one.
    TMP_INDEX="$(mktemp)"
    rm -f "$TMP_INDEX"
    export GIT_INDEX_FILE="$TMP_INDEX"
    # shellcheck disable=SC2086 # intentional word-splitting: ALLOWLIST is a space-separated list of paths, none of which contain whitespace.
    for f in $ALLOWLIST; do
      ENTRY="$(git ls-tree "$COMMIT_SHA" -- "$f")"
      if [ -z "$ENTRY" ]; then
        echo "publish-dashboard: FAILED — allowlisted file '${f}' is missing from ${TAG} (${COMMIT_SHA})." >&2
        echo "                   this is a hard failure, never a silent skip." >&2
        rm -f "$TMP_INDEX"
        unset GIT_INDEX_FILE
        exit 1
      fi
      MODE="$(printf '%s\n' "$ENTRY" | awk '{print $1}')"
      BLOB_SHA="$(printf '%s\n' "$ENTRY" | awk '{print $3}')"
      git update-index --add --cacheinfo "${MODE},${BLOB_SHA},${f}"
    done
    TREE="$(git write-tree)"
    rm -f "$TMP_INDEX"
    unset GIT_INDEX_FILE

    # If the public master already has a tip, pull it in so the new synthetic commit
    # can chain onto it as its parent — a continuous, one-commit-per-release history
    # without ever transferring this private project's own task/branch commits (or
    # anything outside the allowlist).
    PARENT=""
    MASTER_LS_EXIT=0
    git ls-remote --exit-code --heads "$AUTH_URL" master >/dev/null 2>&1 || MASTER_LS_EXIT=$?
    case "$MASTER_LS_EXIT" in
      0)
        git fetch --no-tags "$AUTH_URL" master:refs/publish/public-master
        PARENT="$(git rev-parse refs/publish/public-master)"
        ;;
      2)
        : # no public master yet — PARENT stays empty, the synthetic commit becomes the root.
        ;;
      *)
        echo "publish-dashboard: FAILED — could not check for an existing master on ${PUBLIC_PATH} (ls-remote exit ${MASTER_LS_EXIT})." >&2
        echo "                   this is a real fetch failure (bad/expired PUBLIC_PUBLISH_TOKEN, unreachable" >&2
        echo "                   ${PUBLIC_HOST}, network error), not evidence that master is absent." >&2
        exit 1
        ;;
    esac

    export GIT_AUTHOR_NAME="dashboard publish bot"
    export GIT_AUTHOR_EMAIL="publish-bot@dashboard.local"
    export GIT_COMMITTER_NAME="$GIT_AUTHOR_NAME"
    export GIT_COMMITTER_EMAIL="$GIT_AUTHOR_EMAIL"

    if [ -n "$PARENT" ]; then
      NEW_COMMIT="$(git commit-tree "$TREE" -p "$PARENT" -m "Release ${TAG}")"
    else
      NEW_COMMIT="$(git commit-tree "$TREE" -m "Release ${TAG}")"
    fi

    echo "publish-dashboard: pushing synthetic commit as master"
    git push "$AUTH_URL" "${NEW_COMMIT}:refs/heads/master"

    echo "publish-dashboard: pushing tag ${TAG}"
    git push "$AUTH_URL" "${NEW_COMMIT}:refs/tags/${TAG}"
    ;;
  *)
    echo "publish-dashboard: FAILED — could not check for an existing refs/tags/${TAG} on ${PUBLIC_PATH} (ls-remote exit ${TAG_LS_EXIT})." >&2
    echo "                   this is a real fetch failure (bad/expired PUBLIC_PUBLISH_TOKEN, unreachable" >&2
    echo "                   ${PUBLIC_HOST}, network error), not evidence that the tag is unpublished." >&2
    exit 1
    ;;
esac

# --- default branch: set (idempotent) + confirm --------------------------------------
# The public project was created with default branch `main` and cannot be repointed
# while its repository is empty (PUT default_branch=master -> 400 before any branch
# exists). Now that `master` exists (pushed above, or on an earlier run), point HEAD
# at it.
CURRENT_DEFAULT="$(curl -sf --header "PRIVATE-TOKEN: ${TOKEN}" "${API_BASE}" | jq -r '.default_branch')"

if [ "$CURRENT_DEFAULT" != "master" ]; then
  echo "publish-dashboard: setting default branch to master (was: ${CURRENT_DEFAULT})"
  curl -sf --request PUT --header "PRIVATE-TOKEN: ${TOKEN}" \
    --data "default_branch=master" "${API_BASE}" >/dev/null
else
  echo "publish-dashboard: default branch already master — no-op."
fi

CONFIRMED_DEFAULT="$(curl -sf --header "PRIVATE-TOKEN: ${TOKEN}" "${API_BASE}" | jq -r '.default_branch')"
if [ "$CONFIRMED_DEFAULT" != "master" ]; then
  echo "publish-dashboard: FAILED — public project default branch is '${CONFIRMED_DEFAULT}', expected 'master'." >&2
  exit 1
fi

# --- GitLab Release: created from the annotated tag's message ------------------------
# No install.sh / asset step here — unlike agent-core, there is nothing to install; the
# Release description is just the tag notes.
WORK_DIR="$(mktemp -d)"
trap 'rm -rf "$WORK_DIR"' EXIT

RELEASE_JSON="${WORK_DIR}/release.json"
RELEASE_CODE="$(curl -s -o "$RELEASE_JSON" -w '%{http_code}' \
  --header "PRIVATE-TOKEN: ${TOKEN}" "${API_BASE}/releases/${TAG}")"

case "$RELEASE_CODE" in
  200)
    echo "publish-dashboard: release ${TAG} already exists on ${PUBLIC_PATH} — release step is a no-op."
    ;;
  404)
    # Release notes: this project's release notes ARE the annotated tag's message
    # (there is no version file — the tag is the release). The tag pushed to the
    # public mirror is a lightweight one (a commit sha pushed to refs/tags/), so those
    # notes have to be carried across explicitly; `%(contents)` on a lightweight tag
    # would return the COMMIT message instead, which is why the object type is
    # checked rather than assumed.
    TAG_OBJECT_TYPE="$(git for-each-ref --format='%(objecttype)' "refs/tags/${TAG}")"
    RELEASE_NOTES=""
    if [ "$TAG_OBJECT_TYPE" = "tag" ]; then
      RELEASE_NOTES="$(git for-each-ref --format='%(contents)' "refs/tags/${TAG}")"
    fi
    if [ -z "$(printf '%s' "$RELEASE_NOTES" | tr -d '[:space:]')" ]; then
      RELEASE_NOTES="Release ${TAG}."
    fi

    # jq builds the body: a release description is multi-line free text, and
    # hand-assembling JSON around it with printf would break on the first quote or
    # newline in someone's release notes.
    jq -n \
      --arg tag "$TAG" \
      --arg description "$RELEASE_NOTES" \
      '{tag_name: $tag, name: $tag, description: $description}' \
      > "${WORK_DIR}/release-body.json"

    echo "publish-dashboard: creating release ${TAG}"
    curl -sf --request POST --header "PRIVATE-TOKEN: ${TOKEN}" \
      --header "Content-Type: application/json" \
      --data "@${WORK_DIR}/release-body.json" "${API_BASE}/releases" -o /dev/null || {
      echo "publish-dashboard: FAILED — could not create release ${TAG} on ${PUBLIC_PATH}." >&2
      exit 1
    }
    ;;
  *)
    echo "publish-dashboard: FAILED — unexpected HTTP ${RELEASE_CODE} reading release ${TAG} on ${PUBLIC_PATH}." >&2
    echo "                   this is a real API failure (bad/expired PUBLIC_PUBLISH_TOKEN, unreachable" >&2
    echo "                   ${PUBLIC_HOST}, network error), not evidence that the release is absent." >&2
    exit 1
    ;;
esac

echo "publish-dashboard: confirmed — ${TAG} published, public default branch is master."
echo "                   ${PUBLIC_WEB_URL}"
