# Putting the app online (PythonAnywhere)

Do this only after Sukrit approves going live.

## 1. Code and packages

```bash
git clone https://github.com/sukritduk/optra-daily-collections.git ~/optra-daily-collections
cd ~/optra-daily-collections
mkvirtualenv optra --python=python3.13   # or the newest Python PythonAnywhere offers
pip install -r requirements.txt mysqlclient
```

## 2. Secrets (`~/optra-daily-collections/.env`, never committed)

```
DJANGO_SECRET_KEY=<long random string>
DJANGO_DEBUG=0
DJANGO_ALLOWED_HOSTS=<username>.pythonanywhere.com,records.optracare.in
DB_ENGINE=mysql
DB_NAME=<username>$optra
DB_USER=<username>
DB_PASSWORD=<MySQL password>
DB_HOST=<username>.mysql.pythonanywhere-services.com
MEDIA_ROOT=/home/<username>/optra-media
FIELD_ENCRYPTION_KEY=<python manage.py generate_key>
BACKUP_ENCRYPTION_KEY=<python manage.py generate_key>
```

Print `BACKUP_ENCRYPTION_KEY` and keep it with Sukrit's backup codes. Without it no backup can be opened.

## 3. Database and first account

```bash
python manage.py migrate
python manage.py setup_clinics
python manage.py collectstatic --noinput
python manage.py createsuperuser          # username: sukrit
python manage.py shell -c "from accounts.models import User; u=User.objects.get(username='sukrit'); u.role='superadmin'; u.save()"
```

## 4. Web app

- Web tab: manual configuration, the virtualenv above, WSGI file pointing at `config.wsgi`.
- Static files: URL `/static/` to `/home/<username>/optra-daily-collections/staticfiles`.
- Do **not** map `/media/`: photos are served only through the app, after a permission check.
- Force HTTPS: on.

## 5. Scheduled task

Tasks tab, **hourly** at minute 30 (so the 9:30 PM summary goes out on time):

```
cd ~/optra-daily-collections && workon optra && python manage.py run_jobs
```

## 6. Inside the app (System page, Sukrit)

1. Telegram: create the bot with @BotFather, paste the token, then "Link my Telegram". Each admin links theirs from My account.
2. Google Drive: create an OAuth client (Web application) with the redirect address shown on the page, paste ID and secret, press Connect.
3. Press "Run a full backup now" once and confirm it says "Backup done and checked".

## Restoring from a backup

```bash
python manage.py decrypt_backup optra-full-YYYYMMDD-HHMM.bin backup.tar.gz
tar xzf backup.tar.gz                    # database.json.gz and media/
gunzip database.json.gz
python manage.py migrate && python manage.py loaddata database.json
cp -r media/* "$MEDIA_ROOT"/
```
