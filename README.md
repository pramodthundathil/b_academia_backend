# B Academia backend and Super Admin panel (Django)

## First run

    python3.13 -m venv .venv
    .venv/bin/pip install -r requirements-dev.txt
    cp .env.example .env            # then fill in the database details
    make migrate
    .venv/bin/python manage.py createsuperuser
    make run

Open http://localhost:8000/panel/ and sign in with that email and password.

## Daily job

Trial reminders, trial expiry, renewals, suspensions and student access expiry run every day at 00:30 UTC through
`make worker` and `make beat` (both need Redis). Without Redis, run it by hand or from cron:

    .venv/bin/python manage.py run_lifecycle

## Other commands

    make test     # all tests
    make lint     # code style
    make css      # rebuild the panel's CSS (tooling lives in ../panel-css)

## Apps

| App | Holds |
|---|---|
| `home_auth` | Custom user (email login), invites, password reset, login lockout |
| `tenants` | Academies, plans, subscriptions, trials, platform invoices |
| `accounting` | Income, expenses, accounts and the GST report |
| `rbac` | Permission catalog, roles, memberships |
| `adminpanel` | Super Admin pages |
| `notifications` | Announcements to academies |
| `api` | JWT API for the React app, under `/api/v1/` |
| `courses` | Courses, curriculum, trainers on a course |
| `enrollments` | Fee plans, enrolments, student payments, access rules |
| `common` | Base models, tenant scoping, audit log, email |
