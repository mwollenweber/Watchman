#!/bin/bash

source ./config.rc

# For OSX development
if [[ `uname` == "Darwin" ]]; then
    brew update
    echo "Installing Postgres"
    brew install postgresql
    brew services start postgresql
    echo "Installing Redis"
    brew install redis
    brew services start redis

    createdb $DBNAME
    psql $DBNAME -c  "CREATE USER $DBUSER WITH ENCRYPTED PASSWORD '$DBPASSWORD';"
    psql $DBNAME -c "GRANT ALL PRIVILEGES ON DATABASE $DBNAME to $DBUSER;"
    psql $DBNAME -c "ALTER DATABASE $DBNAME OWNER TO $DBUSER;"

else
    sudo apt update
    sudo apt install screen git gh python3 virtualenv postgresql-all redis
    sudo service postgresql start
    sudo service redis start

    sudo -u postgres createdb $DBNAME
    sudo -u postgres psql -c "CREATE USER $DBUSER WITH ENCRYPTED PASSWORD '$DBPASSWORD';"
    sudo -u postgres psql -c "GRANT ALL PRIVILEGES ON DATABASE $DBNAME to $DBUSER;"
    sudo -u postgres psql -c "ALTER DATABASE $DBNAME OWNER TO $DBUSER;"

fi


mkdir ./tmp
source ./python-env.sh
ensure_env || exit 1
source env/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
check_postgres || exit 1
python manage.py migrate
python manage.py init_zones
python manage.py enable_zone `echo $ENABLED_ZONES`
echo "Create an admin user. There are no passwords: you'll sign in with a code emailed to this address."
ADMIN_EMAIL=""
while [ -z "$ADMIN_EMAIL" ]; do
    read -p "Admin email address: " ADMIN_EMAIL || { echo "No admin email given" >&2; exit 1; }
done
python manage.py createsuperuser --noinput --email "$ADMIN_EMAIL" || exit 1
echo "Install Complete"
echo "To run a daily update launch ./run-daily.sh"
