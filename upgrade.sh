#!/bin/bash
# Everything is inside main so bash reads the whole script before running it;
# git pull may rewrite this file mid-run.

main() {
    # A config path is relative to where the script was run from; resolve it
    # before moving to the repo folder, which everything below assumes.
    local config="config.rc"
    if [ $# -gt 0 ]; then
        local config_dir
        config_dir="$(cd "$(dirname "$1")" && pwd)" || return 1
        config="$config_dir/$(basename "$1")"
    fi
    cd "$(dirname "${BASH_SOURCE[0]}")" || return 1

    echo "Sourcing $config"
    source "$config" || { echo "Couldn't read config $config"; return 1; }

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
        # Most only changed Python-side field defaults and ran no SQL. One that
        # created or changed tables did, and the committed migration for the
        # same change will hit "already exists" unless it's marked applied.
        local schema
        schema=$(echo "$stray" | xargs grep -lE 'migrations\.(CreateModel|DeleteModel|AddField|RemoveField|RenameField|RenameModel|AddIndex|RemoveIndex|AddConstraint|RemoveConstraint|RunSQL|RunPython)' || true)
        if [ -n "$schema" ]; then
            echo
            echo "These also changed the database schema:"
            echo "$schema" | sed 's/^/    /'
            echo "After deleting them, when the committed migration for the same"
            echo "change arrives, mark it applied instead of running it:"
            echo "    python manage.py migrate <app> <committed_migration> --fake"
        fi
        echo
        echo "Delete the files listed above and run upgrade.sh again."
        exit 1
    fi

    source ./python-env.sh
    # Before ensure_env: a rebuilt env has no Django to ask the database with
    check_postgres || { echo "Dependencies weren't changed."; exit 1; }
    ensure_env
    source ./env/bin/activate
    pip install --upgrade pip
    pip install -r requirements.txt
    python manage.py migrate
}

main "$@"
exit
