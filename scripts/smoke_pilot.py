"""Exercise a deployed pilot over TLS using only the generated synthetic PDFs."""
import argparse
from getpass import getpass
import os
import ssl
from urllib.parse import urlsplit

import httpx

from scripts.make_demo_package import demo_package


def require(response, status):
    if response.status_code != status:
        raise RuntimeError(f"{response.request.method} {response.request.url.path}: "
                           f"expected {status}, received {response.status_code}")
    return response


def login(client, role, origin):
    username = os.environ[f"DPR_SMOKE_{role}_USER"]
    password = os.environ.get(f"DPR_SMOKE_{role}_PASSWORD") or getpass(f"{role} password: ")
    response = require(client.post("/login", data={"username": username, "password": password},
                                   headers={"Origin": origin}), 303)
    cookie = response.headers.get("set-cookie", "").lower()
    if not all(flag in cookie for flag in ("secure", "httponly", "samesite=strict")):
        raise RuntimeError("Pilot session cookie is missing security flags.")


def smoke(origin, ca_file=None):
    tls = ssl.create_default_context(cafile=ca_file) if ca_file else True
    options = dict(base_url=origin, timeout=300, verify=tls, headers={"Origin": origin})
    with (httpx.Client(**options) as uploader, httpx.Client(**options) as reviewer,
          httpx.Client(**options) as approver):
        page = require(uploader.get("/login"), 200)
        for header in ("strict-transport-security", "content-security-policy", "x-frame-options",
                       "x-content-type-options", "referrer-policy", "permissions-policy"):
            if header not in page.headers:
                raise RuntimeError(f"Missing security header: {header}")
        require(uploader.get("/api/audits/" + "0" * 32), 401)
        login(uploader, "UPLOADER", origin)
        login(reviewer, "REVIEWER", origin)
        login(approver, "APPROVER", origin)
        pdfs = demo_package()
        upload = require(uploader.post("/package-audit/upload",
                                       files={k: (f"{k}.pdf", v, "application/pdf") for k, v in pdfs.items()},
                                       data={"name": "Synthetic pilot smoke", "continuous_alignments": "Main"}), 303)
        draft = upload.headers["location"].rsplit("/", 1)[-1]
        require(reviewer.get(f"/api/drafts/{draft}/sources/schedule.pdf"), 200)
        run = require(uploader.post(f"/package-audit/drafts/{draft}/audit",
                                    data={"include": list(pdfs)}), 303)
        audit = "/api/audits/" + run.headers["location"].rsplit("/", 1)[-1]
        findings = require(reviewer.get(audit), 200).json()["findings"]
        if len({f["rule_id"] for f in findings}) != 15 or {
            f["rule_id"] for f in findings if f["status"] == "fail"
        } != {"DPR-04", "DPR-06", "DPR-12", "DPR-13"}:
            raise RuntimeError("Unexpected synthetic audit findings.")
        review = {"reviewer": "Ignored", "decision": "confirmed", "rationale": "Verified synthetic inputs."}
        require(uploader.post(audit + "/review", json=review), 403)
        require(approver.get(audit + "/export.pdf"), 409)
        require(reviewer.post(audit + "/review", json=review), 200)
        approval = {"rationale": "Independent synthetic smoke approval."}
        require(reviewer.post(audit + "/approve", json=approval), 403)
        require(approver.post(audit + "/approve", json=approval), 200)
        for extension, signature in [("pdf", b"%PDF-"), ("xlsx", b"PK")]:
            response = require(approver.get(f"{audit}/export.{extension}"), 200)
            if not response.content.startswith(signature):
                raise RuntimeError(f"Invalid {extension} export.")
        print(f"Pilot smoke passed for {audit}.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("origin")
    parser.add_argument("--ca-file", help="Use the pilot CA for a private staging endpoint.")
    args = parser.parse_args()
    url = urlsplit(args.origin)
    if url.scheme != "https" or not url.hostname or url.username or url.path not in ("", "/") or url.query or url.fragment:
        parser.error("Supply an HTTPS origin only.")
    smoke(args.origin.rstrip("/"), args.ca_file)
