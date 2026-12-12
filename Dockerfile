# See PILOT_READINESS.md for encrypted volumes, proxy setup and smoke testing.
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /srv/margdrishti

COPY requirements.txt requirements-extraction.txt ./
ARG INSTALL_OCR=0
RUN if [ "$INSTALL_OCR" = "1" ]; then pip install --no-cache-dir -r requirements-extraction.txt; """+"\
"+"""    else pip install --no-cache-dir -r requirements.txt; fi

COPY app ./app
COPY scripts ./scripts
# The width audit on the home page reads these two synthetic PDFs at startup.
COPY tests/fixtures ./tests/fixtures

RUN useradd --system --no-create-home dpr && mkdir data && chown dpr data
USER dpr
VOLUME /srv/margdrishti/data
EXPOSE 8000

# One worker: sign-in throttling and the SQLite stores assume a single process.
CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]
