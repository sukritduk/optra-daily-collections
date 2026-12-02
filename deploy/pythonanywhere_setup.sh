#!/bin/bash
# Setup or update on a PythonAnywhere account. Upload the GitHub ZIP of the code to your home
# folder, then in a Bash console:
#   cd ~ && unzip -oq optra-daily-collections-*.zip && bash optra-daily-collections-*/deploy/pythonanywhere_setup.sh
# Safe to run again: it keeps an existing .env, database and photos.
set -euo pipefail
USER_NAME="$(whoami)"
APP="$HOME/optra-daily-collections"
VENV="$HOME/.virtualenvs/optra"
PY="$(ls /usr/bin/python3.1[0-9] 2>/dev/null | sort -V | tail -1)"
echo "Using $PY"

SRC="$(cd "$(dirname "$0")/.." && pwd)"
mkdir -p "$APP" "$HOME/optra-media"
if [ "$SRC" != "$APP" ]; then cp -r "$SRC/." "$APP/"; fi

if [ ! -d "$VENV" ]; then "$PY" -m venv "$VENV"; fi
"$VENV/bin/pip" install -q --upgrade pip
"$VENV/bin/pip" install -q -r "$APP/requirements.txt"

if [ ! -f "$APP/.env" ]; then
  KEYGEN='from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'
  BACKUP_KEY="$("$VENV/bin/python" -c "$KEYGEN")"
  cat > "$APP/.env" <<ENV
DJANGO_SECRET_KEY=$("$VENV/bin/python" -c 'import secrets; print(secrets.token_urlsafe(50))')
DJANGO_DEBUG=0
DJANGO_ALLOWED_HOSTS=$USER_NAME.pythonanywhere.com
MEDIA_ROOT=$HOME/optra-media
FIELD_ENCRYPTION_KEY=$("$VENV/bin/python" -c "$KEYGEN")
BACKUP_ENCRYPTION_KEY=$BACKUP_KEY
BACKUP_HOURS=21
ENV
  chmod 600 "$APP/.env"
  printf 'Backup encryption key for Optra Daily Collections\n\n%s\n\nPrint this and keep it safe. Without it no backup can be opened.\nDelete this file after printing.\n' "$BACKUP_KEY" > "$HOME/BACKUP_KEY_PRINT_ME.txt"
  chmod 600 "$HOME/BACKUP_KEY_PRINT_ME.txt"
fi

cd "$APP"
"$VENV/bin/python" manage.py migrate --noinput -v0
"$VENV/bin/python" manage.py setup_clinics
"$VENV/bin/python" manage.py collectstatic --noinput -v0

"$VENV/bin/python" manage.py shell -v0 -c "
import secrets
from accounts.models import User, Role
if not User.objects.filter(role=Role.SUPERADMIN).exists():
    pw = 'Optra-' + secrets.token_urlsafe(10)
    u = User(username='sukrit', first_name='Sukrit', role=Role.SUPERADMIN, must_change_password=True)
    u.set_password(pw)
    u.save()
    import os
    path = os.path.expanduser('~/FIRST_LOGIN.txt')
    with open(path, 'w') as f:
        f.write('Username: sukrit\nTemporary password: ' + pw + '\n\nYou will choose your own password and scan a QR code at first sign-in.\nDelete this file afterwards.\n')
    os.chmod(path, 0o600)
    print('Super admin created; sign-in details are in ~/FIRST_LOGIN.txt')
else:
    print('Super admin already exists')
"

WSGI="/var/www/${USER_NAME}_pythonanywhere_com_wsgi.py"
if [ -f "$WSGI" ]; then
  cat > "$WSGI" <<PYEOF
import os
import sys

path = "$APP"
if path not in sys.path:
    sys.path.insert(0, path)
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

from django.core.wsgi import get_wsgi_application  # noqa: E402

application = get_wsgi_application()
PYEOF
  touch "$WSGI"
  echo "WSGI file written and web app reloaded"
else
  echo "No web app yet: create it on the Web tab, then run this script again"
fi
echo "SETUP FINISHED OK"
