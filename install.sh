#!/bin/sh
# Install a pinned Jarvis release for the current account; never use sudo.
set -eu

revision=v0.2.0
source_path=
install_dir=
bin_dir=
state_dir=
no_connect=false
python_command=${JARVIS_PYTHON:-python3}

usage() {
    cat <<'EOF'
Install Jarvis for your account, then open Codex in your project.

Usage: sh install.sh [--revision TAG_OR_COMMIT] [--source LOCAL_CHECKOUT]
                     [--install-dir DIRECTORY] [--bin-dir DIRECTORY] [--state-dir DIRECTORY]
                     [--no-connect]

Default release: v0.2.0. Requirements: Python 3.11+, Git and Codex CLI.
Use --no-connect to install first and run jarvis setup later.
EOF
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --revision|--source|--install-dir|--bin-dir|--state-dir)
            [ "$#" -ge 2 ] || { printf '%s\n' "Missing value for $1" >&2; exit 2; }
            case "$1" in
                --revision) revision=$2 ;;
                --source) source_path=$2 ;;
                --install-dir) install_dir=$2 ;;
                --bin-dir) bin_dir=$2 ;;
                --state-dir) state_dir=$2 ;;
            esac
            shift 2 ;;
        --no-connect) no_connect=true; shift ;;
        -h|--help) usage; exit 0 ;;
        *) printf '%s\n' "Unknown option: $1" >&2; usage >&2; exit 2 ;;
    esac
done

case "$revision" in
    ''|-*|*' '*|*'..'*|*'~'*|*'^'*|*':'*|*'\'*) printf '%s\n' 'Use a release tag or full commit for --revision.' >&2; exit 2 ;;
esac
command -v "$python_command" >/dev/null 2>&1 || {
    printf '%s\n' 'Python 3.11 or newer is required. Install Python and rerun this script.' >&2; exit 1;
}
"$python_command" -c 'import sys, venv; sys.exit(0 if sys.version_info >= (3, 11) else 1)' || {
    printf '%s\n' 'Python 3.11+ with venv is required. Install your system Python venv package and retry.' >&2; exit 1;
}
"$python_command" -c 'import re, sys; sys.exit(0 if re.fullmatch(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64}|v\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?)", sys.argv[1]) else 1)' "$revision" || {
    printf '%s\n' 'Choose a version tag such as v0.2.0 or a full commit hash; branch names are not pinned revisions.' >&2; exit 2;
}
if [ "$no_connect" = false ]; then
    command -v codex >/dev/null 2>&1 || {
        printf '%s\n' 'Install the Codex CLI first, then rerun this installer (https://developers.openai.com/codex/cli/).' >&2; exit 1;
    }
fi

temporary=
cleanup() { if [ -n "$temporary" ]; then rm -rf -- "$temporary"; fi; }
trap cleanup EXIT HUP INT TERM

if [ -z "$source_path" ]; then
    command -v git >/dev/null 2>&1 || { printf '%s\n' 'Git is required. Install Git and retry.' >&2; exit 1; }
    temporary=$(mktemp -d "${TMPDIR:-/tmp}/jarvis-install.XXXXXXXX")
    source_path=$temporary/source
    git init --quiet "$source_path"
    git -C "$source_path" remote add origin https://github.com/Fladver/-jarvis-orchestrator.git
    git -C "$source_path" -c core.hooksPath=/dev/null fetch --quiet --depth=1 origin "$revision"
    resolved=$(git -C "$source_path" rev-parse --verify 'FETCH_HEAD^{commit}')
    git -C "$source_path" -c core.hooksPath=/dev/null checkout --quiet --detach "$resolved"
    revision=$resolved
fi

[ -f "$source_path/jarvis_orchestrator/resources/installer.py" ] || {
    printf '%s\n' 'This revision does not include the Jarvis installer. Choose v0.2.0 or a newer release.' >&2; exit 1;
}
set -- "$source_path/jarvis_orchestrator/resources/installer.py" --source "$source_path" --revision "$revision"
if [ -n "$install_dir" ]; then set -- "$@" --install-dir "$install_dir"; fi
if [ -n "$bin_dir" ]; then set -- "$@" --bin-dir "$bin_dir"; fi
if [ -n "$state_dir" ]; then set -- "$@" --state-dir "$state_dir"; fi
if [ "$no_connect" = true ]; then set -- "$@" --no-connect; fi
"$python_command" "$@"
