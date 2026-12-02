# Optra Daily Collections

Daily collection and reconciliation records for Optra Care clinics (Django).

## Run it on your own computer

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python manage.py migrate
python manage.py setup_clinics          # creates the two clinics, payment methods, attachments, therapists
python manage.py createsuperuser        # then set role = Super admin (see below)
python manage.py runserver
```

Make the first account the super admin:

```bash
python manage.py shell -c "from accounts.models import User; u=User.objects.get(username='sukrit'); u.role='superadmin'; u.save()"
```

Open http://127.0.0.1:8000, sign in, and scan the QR code with an authenticator app.

## Putting it online

See [DEPLOY.md](DEPLOY.md).

## Tests

```bash
python manage.py test
```

## Rules built in

- Everyone signs in with a password plus a 6-digit authenticator code; 10 one-time backup codes.
- 5 wrong attempts lock an account for 15 minutes; 30 minutes idle signs you out.
- Receptionists can submit today or up to 4 days back. Admins can submit any past date. Nobody can submit a future date.
- One entry per clinic per day. Every required attachment must be present before Submit works.
- Session caps per clinic (30 min 16, 60 min 8, group 4, home visit no cap by default), changeable in Settings.
- A therapist with no sessions must be marked Leave, Week-off, NCNS or Present, no patients.
- The same file uploaded on another day is flagged.
- Photos are shrunk on upload and served only to signed-in people with access to that clinic.
