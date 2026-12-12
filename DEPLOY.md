# Deployment

Use [pilot readiness](PILOT_READINESS.md#5-deploy-and-verify-the-pilot) for the hardened pilot configuration, Nginx setup and deployment verification. The local server instructions below remain available for demos.

This page describes how to run MargDrishti AI on a server. The steps have not been run end to end: the project has no deployment yet, and the `Dockerfile` has not been built. Treat it as a starting point and test it on your host before a demo.

## Before you start

- Use a host you are authorized to process DPR documents on. Original PDFs, extracted rows, file names and review decisions are stored in SQLite under `data/`. Apply your DPR access and retention policy to the database and its backups.
- Put the app behind a reverse proxy that terminates HTTPS. The app sets the `Secure` flag on the session cookie only when it sees an HTTPS request.
- Run one process. Sign-in throttling is held in memory, and the stores are SQLite files.

## Settings

| Variable | Purpose |
| --- | --- |
| `DPR_ALLOWED_HOSTS` | Comma-separated host names the app answers to, such as `audit.example.org`. Defaults to `127.0.0.1,localhost` |
| `DPR_AUTH` | Leave unset. `off` removes sign-in and must not be used on a shared host |
| `FORWARDED_ALLOW_IPS` | The proxy's address, so Uvicorn trusts its `X-Forwarded-Proto` header |
| `DPR_CORPUS_PATH` | A reviewed clause corpus file. See [Upstream integrations](INTEGRATIONS.md) |

The proxy must pass the original `Host` header and set `X-Forwarded-Proto`. Without both, form posts are refused with 403 because the request origin does not match the address the app believes it has.

## Run with Docker

```sh
docker build -t margdrishti .
docker volume create margdrishti-data
docker run -d --name margdrishti -p 127.0.0.1:8000:8000 \
  -v margdrishti-data:/srv/margdrishti/data \
  -e DPR_ALLOWED_HOSTS=audit.example.org \
  -e FORWARDED_ALLOW_IPS=172.17.0.1 \
  margdrishti
docker exec -it margdrishti python -m app.auth create asha --roles admin
```

Replace `audit.example.org` with your host name and `172.17.0.1` with the address your proxy connects from. The image holds the core app only. It reads born-digital tables from the text layer. Add `requirements-extraction.txt` to the image for Docling and OCR, which needs several gigabytes of disk for models.

## Run without Docker

```sh
python3.11 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m app.auth create asha --roles admin
DPR_ALLOWED_HOSTS=audit.example.org FORWARDED_ALLOW_IPS=127.0.0.1 \
  .venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --proxy-headers
```

## Check the deployment

1. Open the site over HTTPS. You should be redirected to the sign-in page.
2. Sign in, open Package audit, and run the synthetic package. A 403 here means the proxy headers above are not reaching the app.
3. Record a decision and download both reports.
4. Confirm that `https://<your host>/api/audits/` followed by 32 zeros returns 401 in a private window.

## Back up

Copy the `data/` folder, or the Docker volume, while the app is stopped. It holds `reviews.sqlite3`, `reviews-packages.sqlite3` and `reviews-users.sqlite3`.
