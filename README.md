# Zebra Employee Services
Local full-stack development project. Existing frontend, Express API, PostgreSQL persistence.

## Docker Desktop (Mac)
Copy `.env.example` to `.env`. Set matching database passwords in POSTGRES_PASSWORD and DATABASE_URL (use URL-safe characters). Run `docker compose up --build` from this folder. Open http://localhost:3000. Register a new test account. Stop with Ctrl+C; data persists in the named volume.

## Without Docker
Install Node 22 and PostgreSQL, create a database and user. In backend, copy `.env.example` to `.env`, set DATABASE_URL, run `npm install` then `npm start`.

## Optional services
Set SMTP_URL and MAIL_FROM for email reset codes; OPENAI_API_KEY for assistant. Never put secrets in frontend. Printing uses browser and operating system; PDF saving depends on browser settings.

## Limitations
Development only. Self-registration is not employee verification. Employee time cards and requests are self-managed JSON records, not approved payroll or authoritative timekeeping. No admin approval, audit log, or production deployment/security review. Existing local demo accounts are not migrated. No live database, SMTP, browser or printer tests performed. Do not enter real employee data yet.
