#!/usr/bin/env bash
# Copy every key in a .env file into a GitHub Actions environment (default: production).
#
#   scripts/sync-github-env.sh                 # .env -> environment "production"
#   scripts/sync-github-env.sh .env.prod staging
#   DRY_RUN=1 scripts/sync-github-env.sh       # show what would be set, change nothing
#
# Sensitive keys (names containing KEY, SECRET, PASSWORD, SALT, TOKEN or EMAIL) become
# encrypted secrets; everything else becomes a plain variable. Values are passed on stdin,
# never on the command line, and never printed.
#
# Keys that only make sense on a laptop are skipped: TRIAGE_DB_PATH and LANGFUSE_HOST
# (the production compose file sets both).
#
# Needs: gh (https://cli.github.com), logged in with `gh auth login`, run inside the repo.
# Deploy access (DEPLOY_HOST, DEPLOY_USER, DEPLOY_SSH_KEY, DEPLOY_SSH_KNOWN_HOSTS) is not
# in .env: set those by hand, see README.md, "Put it online".

set -euo pipefail

ENV_FILE="${1:-.env}"
GH_ENV="${2:-production}"
DRY_RUN="${DRY_RUN:-0}"

SKIP_KEYS=" TRIAGE_DB_PATH LANGFUSE_HOST "
SECRET_PATTERN='(KEY|SECRET|PASSWORD|SALT|TOKEN|EMAIL)'
DEMO_PATTERN='(local-demo|change-me)'

command -v gh >/dev/null || { echo "gh CLI not found: https://cli.github.com" >&2; exit 1; }
[ -f "$ENV_FILE" ] || { echo "no such file: $ENV_FILE" >&2; exit 1; }

if [ "$DRY_RUN" != "1" ]; then
  gh auth status >/dev/null 2>&1 || { echo "run: gh auth login" >&2; exit 1; }
  repo="$(gh repo view --json nameWithOwner -q .nameWithOwner)"
  echo "repo: $repo  environment: $GH_ENV"
  # Create the environment if it does not exist (idempotent).
  gh api --method PUT "repos/$repo/environments/$GH_ENV" --silent
fi

secrets=0 vars=0 skipped=0 demo=()

while IFS= read -r line || [ -n "$line" ]; do
  line="${line%$'\r'}"
  [[ "$line" =~ ^[[:space:]]*(#|$) ]] && continue
  [[ "$line" =~ ^[[:space:]]*(export[[:space:]]+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$ ]] || continue
  name="${BASH_REMATCH[2]}"
  value="${BASH_REMATCH[3]}"
  # Strip one pair of surrounding quotes.
  if [[ "$value" =~ ^\"(.*)\"$ || "$value" =~ ^\'(.*)\'$ ]]; then value="${BASH_REMATCH[1]}"; fi

  if [[ "$SKIP_KEYS" == *" $name "* ]]; then
    echo "skip   $name (local only)"; skipped=$((skipped + 1)); continue
  fi
  if [ -z "$value" ]; then
    echo "skip   $name (empty)"; skipped=$((skipped + 1)); continue
  fi
  [[ "$value" =~ $DEMO_PATTERN ]] && demo+=("$name")

  if [[ "$name" =~ $SECRET_PATTERN ]]; then
    echo "secret $name"
    [ "$DRY_RUN" = "1" ] || printf '%s' "$value" | gh secret set "$name" --env "$GH_ENV"
    secrets=$((secrets + 1))
  else
    echo "var    $name"
    [ "$DRY_RUN" = "1" ] || printf '%s' "$value" | gh variable set "$name" --env "$GH_ENV"
    vars=$((vars + 1))
  fi
done < "$ENV_FILE"

note=""; [ "$DRY_RUN" = "1" ] && note=" (dry run, nothing changed)"
echo "done: $secrets secrets, $vars variables, $skipped skipped$note"
if [ ${#demo[@]} -gt 0 ]; then
  echo "WARNING: local demo values in: ${demo[*]}" >&2
  echo "         The CD deploy job refuses them. Replace them with real values first." >&2
fi
