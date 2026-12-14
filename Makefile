PY=.venv/bin/python

.PHONY: run test lint migrate css worker beat
run:
	$(PY) manage.py runserver
test:
	$(PY) -m pytest -q
lint:
	.venv/bin/ruff check . && .venv/bin/ruff format --check .
migrate:
	$(PY) manage.py migrate
css:
	npm --prefix ../panel-css run build
worker:
	.venv/bin/celery -A b_accademia worker -Q default,critical,notifications -l info
beat:
	.venv/bin/celery -A b_accademia beat -l info
