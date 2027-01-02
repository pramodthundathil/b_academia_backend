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

## Books (PDF materials)

After updating, once on each server:

    .venv/bin/pip install -r requirements.txt
    .venv/bin/python manage.py migrate
    .venv/bin/python manage.py count_pdf_pages   # for PDFs uploaded before

The mobile app opens books at `WEB_URL`, so phones must be able to reach that address. Uploads arrive in
pieces of 8 MB: a proxy in front must allow that much per request.

| Request | Does |
|---|---|
| `GET /api/v1/materials/?view=pdf&status=draft` | Books, by page; `sort` also takes `pages` and `size` |
| `POST /api/v1/materials/`, then `PUT .../{id}/chunk/?offset=` | Upload, with `title`, `description`, `status`, `course`, `topic` |
| `PATCH`, `DELETE /api/v1/materials/{id}/` | Change or delete |
| `POST /api/v1/materials/{id}/replace/` | Start an upload that takes the place of the PDF; send the pieces to the `id` it returns |
| `PUT`, `DELETE /api/v1/materials/{id}/cover/` | Cover picture (`file`) |
| `GET /api/v1/learn/materials/{id}/` | For a student: a new link to the file, and where they stopped |
| `POST /api/v1/learn/materials/{id}/read/` | Save `page`, `seconds`, `bookmarked`, `complete` |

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
| `crm` | Each academy's leads, stages, calls, follow-ups and integrations |
| `common` | Base models, tenant scoping, audit log, email |
