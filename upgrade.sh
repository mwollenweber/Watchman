#!/bin/bash
# Everything is inside main so bash reads the whole script before running it;
# git pull may rewrite this file mid-run.

main() {
    if [ $# -eq 0 ]
      then
        echo "Sourcing config.rc"
        source config.rc
      else
        echo "Sourcing $1"
        source $1
    fi

    # Stop at the first failure so migrations don't run against a broken install
    set -e

    git pull

    # Migrations ship in the repo. Older versions of this script ran
    # makemigrations on the host, which left untracked migration files that
    # now conflict with the committed ones. Stop and say what to remove.
    local stray
    stray=$(git ls-files --others --exclude-standard -- '*/migrations/*.py')
    if [ -n "$stray" ]; then
        echo "Untracked migration files found, probably generated on this host:"
        echo "$stray" | sed 's/^/    /'
        echo "Delete them (rm the files listed above) and run upgrade.sh again."
        exit 1
    fi

    source ./python-env.sh
    ensure_env
    source ./env/bin/activate
    pip install --upgrade pip
    pip install -r requirements.txt
    python manage.py migrate
}

main "$@"
exit
