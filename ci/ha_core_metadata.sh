# Read public Core files from the exact selected tag or commit.
read_ha_core_file() {
  local repository="$1" ref="$2" path="$3" contents
  if [[ -n "${GH_TOKEN:-}" ]] && contents="$(gh api \
      -H 'Accept: application/vnd.github.raw+json' \
      "repos/$repository/contents/$path?ref=$ref")"; then
    printf '%s\n' "$contents"
    return
  fi
  curl -fsSL --retry 3 --retry-delay 5 --retry-max-time 60 \
    --connect-timeout 10 --max-time 30 \
    "https://raw.githubusercontent.com/$repository/$ref/$path"
}
