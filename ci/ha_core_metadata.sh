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

# The HA manifest can request extras (e.g. openai[realtime]). Only the
# distribution's exact pin belongs in the downstream version outputs.
get_package_version() {
  python3 -c '
import json
import re
import sys

package = sys.argv[1]
pin = re.compile(
    re.escape(package) + r"(?:\[[\w., -]+\])?\s*==\s*([0-9][a-z0-9.+_-]*)",
    re.IGNORECASE | re.ASCII,
)
versions = [
    match[1] for requirement in json.load(sys.stdin)["requirements"]
    if (match := pin.fullmatch(requirement.strip()))
]
if len(versions) != 1:
    sys.exit(f"Expected one exact pin for {package} in the HA Core manifest")
print(versions[0])
' "$2" <<< "$1"
}
