# Core image: HTTP fetcher only. ~120 MB, starts instantly, and it is all the
# demo needs - the local target site ships its data in the HTML, the way most
# real catalogs do.
#
# For --fetcher browser, build on Playwright's own image instead; it already
# carries Chromium and its system libraries:
#
#   FROM mcr.microsoft.com/playwright/python:v1.49.0-jammy
#   ... && pip install -r requirements-browser.txt
#
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# Dependencies first, so a code change does not re-run pip.
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY parser/ ./parser/
COPY demo/ ./demo/
COPY pyproject.toml .

# The crawl state and the export live on a volume: that is what makes a
# container restart a resume instead of a fresh start.
VOLUME ["/app/data"]

ENTRYPOINT ["python", "-m", "parser.cli"]
CMD ["stats"]
