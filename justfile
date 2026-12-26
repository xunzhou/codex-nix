# Run from a topic worktree. Arguments are passed literally.
set positional-arguments

default:
    @just --list

feature-new name *args:
    python3 scripts/feature.py new "$@"

feature-edit name *args:
    python3 scripts/feature.py edit "$@"

feature-test name *args:
    python3 scripts/feature.py test "$@"

feature-export name *args:
    python3 scripts/feature.py export "$@"

port-check version:
    python3 scripts/alpha-check.py "$@"

# Preview the dispatch decision without sending a workflow request.
port-report tag:
    python3 scripts/dots.py "$@"
