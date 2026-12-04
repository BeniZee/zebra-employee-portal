# Zebra Logistics — Employee Self-Service Portal

Employees sign in to clock in and out, check and fix their time card, ask for
time off, and update their details. Managers approve time off, see who is
clocked in, and fix time cards. An AI Assistant answers questions using the
employee's own hours.

```
zebra-ai-backend/
├─ app.py            # the server: pages, sign in, database, manager tools
├─ index.html        # the portal page
├─ requirements.txt  # Python packages
├─ .env.example      # settings (copy to .env)
├─ start.command     # double-click to start (Mac)
├─ start.bat         # double-click to start (Windows)
├─ zebra.db          # the database (created on first start) — keep private
└─ backups/          # daily copies of the database
```

## 1. Start it

Double-click **start.command** (Mac) or **start.bat** (Windows).
Or in a terminal:

```bash
cd zebra-ai-backend
pip install -r requirements.txt
python app.py
```

Open **http://127.0.0.1:5050**.

## 2. First manager

The first account becomes the **manager** automatically. Managers see a
**Manager** item in the menu. A manager can make other people managers.
You can also force one account to always be a manager with `ADMIN_EMAIL` in `.env`.

## 3. Settings (.env)

Copy `.env.example` to `.env`, fill in what you need, and restart.

- **AI Assistant:** set `AI_API_KEY`.
- **Email:** set the `SMTP_...` lines. Then password reset codes are emailed,
  managers get an email for new time off requests, and employees get an email
  when a request is approved or rejected.
  Without email, a reset code is only printed in the server window, so a
  manager should use **Manager → Reset password** instead (it gives a
  temporary password).
- **Turn off public sign up:** `SIGNUP_ENABLED=0`.

## What is saved

Everything is saved in `zebra.db`: accounts, clock in/out, time card edits
(with who changed what), and time off requests. A copy is saved every day in
`backups/` (the last 14 are kept). Managers can also click **Back up now**.
To restore, stop the server and copy a backup over `zebra.db`.

## Security built in

- Passwords are stored encrypted (hashed), never as plain text.
- Sign in creates a secure session; every page of data checks it on the server.
- After 5 wrong passwords, that account is locked for 15 minutes.
- Passwords need 8+ characters and two kinds of characters.
- Changing or resetting a password signs out other devices.
- Employees can only see their own data; manager pages check the role.

## Putting it online

The server uses **waitress**, a production web server. To let other computers
reach it:

1. Run it on a server or cloud machine with `HOST=0.0.0.0` in `.env`.
2. Put it behind **https** (for example Caddy, nginx, or your host's
   built-in https). Never use plain `http://` over the internet.
3. Set `SECURE_COOKIES=1` once https works.
4. Keep `zebra.db`, `.env`, `.secret_key` and `backups/` private and copy the
   backups to another place (another disk or cloud storage) regularly.
