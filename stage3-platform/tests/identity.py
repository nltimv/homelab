#!/usr/bin/env python3
"""Run authentik with identity/ and see that it takes all of it.

    tests/identity.py

Starts PostgreSQL and authentik with docker, with the image, settings and mounted
files the chart gives them. Then checks that every blueprint applies, that the
login page is the one from Git and does not let anyone in without a second
factor, that people and groups are there, and that a login link can be made.

Needs docker, helm, kubectl and internet, and takes a few minutes.
"""

import base64
import http.client
import json
import pathlib
import subprocess
import sys
import tempfile
import time

import yaml

from apply import ROOT, STAND_INS, build, chart, run

NAME = "homelab-identity"       # of the network, and in front of every container
HOST = "auth.nltimv.com"
POSTGRES = yaml.safe_load((ROOT / "databases/configs/postgres.yaml").read_text())["spec"]["imageName"]
TOKEN = "test-token"
failures = []


def report(ok, what, detail=""):
    print(f"{'ok  ' if ok else 'FAIL'}  {what}" + (f": {detail}" if detail and not ok else ""), flush=True)
    if not ok:
        failures.append(what)


def secret(name, key):
    return STAND_INS.get((name, key), "stand-in")


class Client:
    """What the Gateway passes on, from one browser."""

    def __init__(self, port, **headers):
        self.port, self.cookies = port, {}
        self.headers = {"Host": HOST, "X-Forwarded-Proto": "https", "Accept": "application/json", **headers}

    def __call__(self, path, body=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        connection.request("GET" if body is None else "POST", path, body and json.dumps(body), {
            **self.headers, "Content-Type": "application/json", "Cookie": "; ".join(f"{k}={v}" for k, v in self.cookies.items())})
        response = connection.getresponse()
        for header in response.headers.get_all("Set-Cookie") or []:
            key, _, value = header.split(";")[0].partition("=")
            self.cookies[key] = value
        text = response.read().decode()
        connection.close()
        return response.status, json.loads(text) if text[:1] in ("{", "[") else text


def start(deployment, config, files):
    """The one container of a Deployment, as the kubelet would run it."""
    pod = deployment["spec"]["template"]["spec"]
    container = pod["containers"][0]
    env = {k: base64.b64decode(v).decode() for k, v in config.items()}
    for entry in container["env"]:
        reference = entry.get("valueFrom", {}).get("secretKeyRef")
        env[entry["name"]] = secret(reference["name"], reference["key"]) if reference else entry["value"]
    env["AUTHENTIK_BOOTSTRAP_TOKEN"] = TOKEN      # only here, to look at the result with
    name = deployment["metadata"]["name"]
    mounts = [f"--volume={files / m['name']}:{m['mountPath']}:ro" for m in container.get("volumeMounts", [])]
    run("docker", "run", "--detach", f"--name={NAME}-{name}", f"--network={NAME}", "--publish=127.0.0.1::9000",
        f"--user={pod['securityContext']['runAsUser']}", "--cap-drop=ALL", "--security-opt=no-new-privileges",
        *(f"--env={k}={v}" for k, v in env.items()), *mounts, container["image"], *container["args"])
    return int(run("docker", "port", f"{NAME}-{name}", "9000").split(":")[-1])


def wait(what, minutes, done):
    until = time.time() + minutes * 60
    while time.time() < until:
        try:
            if result := done():
                return result
        except (OSError, http.client.HTTPException):
            pass        # not listening yet
        time.sleep(3)
    for container in ("authentik-server", "authentik-worker"):
        print(f"--- {container}\n" + subprocess.run(["docker", "logs", "--tail=60", f"{NAME}-{container}"], text=True,
                                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT).stdout)
    sys.exit(f"FAILED: waited {minutes} minutes until {what}")


def blueprints(api):
    def settled():
        status, found = api("/api/v3/managed/blueprints/?page_size=200")
        waiting = status != 200 or [b for b in found["results"] if b["status"] == "unknown"]
        return found["results"] if not waiting and any("mounted/" in b["path"] for b in found["results"]) else None

    found = wait("every blueprint was tried", 6, settled)
    time.sleep(5)
    # One that came before another it needs is tried again every hour. Now, here.
    for blueprint in (b for b in found if b["status"] != "successful"):
        print(f"      once more: {blueprint['name']}")
        api(f"/api/v3/managed/blueprints/{blueprint['pk']}/apply/", {})
    try_until = time.time() + 60
    while (found := settled() or found) and any(b["status"] != "successful" for b in found) and time.time() < try_until:
        time.sleep(3)
    for blueprint in found:
        if "mounted/" in blueprint["path"] or blueprint["status"] != "successful":
            report(blueprint["status"] == "successful", f"blueprint {blueprint['name']}", blueprint["status"])
    report(sum("mounted/" in b["path"] for b in found) == 3, "all three of ours were found")


def login(port):
    browser = Client(port)
    flow = "/api/v3/flows/executor/homelab-login/?query="
    page = browser(flow)[1]
    report(page.get("component") == "ak-stage-identification" and page.get("passkey_challenge"), "the login page offers a passkey", str(page)[:600])
    browser(flow, {"component": "ak-stage-identification", "uid_field": "akadmin"})
    page = browser(flow)[1]
    report(page.get("component") == "ak-stage-password", "a name is followed by the password", str(page)[:600])
    browser(flow, {"component": "ak-stage-password", "password": "wrong"})
    page = browser(flow)[1]
    report(page.get("component") == "ak-stage-password", "a wrong password goes nowhere", str(page)[:600])
    browser(flow, {"component": "ak-stage-password", "password": secret("authentik-keys", "bootstrap-password")})
    page = browser(flow)[1]
    choices = sorted(s["name"] for s in page.get("configuration_stages", []))
    report(page.get("component") == "ak-stage-authenticator-validate" and choices == ["Authenticator app", "Passkey"],
           "the right password of akadmin still needs a second factor, to be set up", str(page)[:600])
    report(browser("/api/v3/core/users/me/")[0] == 403, "and until then nobody is logged in")


def main():
    documents = build(ROOT / "identity")
    repositories = {d["metadata"]["name"]: d["spec"] for d in documents if d["kind"] == "HelmRepository"}
    rendered = chart(next(d for d in documents if d["kind"] == "HelmRelease"), repositories)
    config = next(d["data"] for d in rendered if d["kind"] == "Secret")
    server, worker = (next(d for d in rendered if d["kind"] == "Deployment" and d["metadata"]["name"] == f"authentik-{n}")
                      for n in ("server", "worker"))

    with tempfile.TemporaryDirectory() as scratch:
        files = pathlib.Path(scratch)
        files.chmod(0o755)
        for volume in worker["spec"]["template"]["spec"]["volumes"]:
            (files / volume["name"]).mkdir()
            if "secret" in volume:
                content = {key: value for (name, key), value in STAND_INS.items() if name == volume["secret"]["secretName"]}
            else:
                content = next(d["data"] for d in documents if d["kind"] == "ConfigMap" and d["metadata"]["name"] == volume["configMap"]["name"])
            for name, text in content.items():
                (files / volume["name"] / name).write_text(text)
        try:
            run("docker", "network", "create", NAME)
            # The same major version as the cluster's, by the image made for docker.
            run("docker", "run", "--detach", f"--name={NAME}-postgres", f"--network={NAME}",
                f"--network-alias={base64.b64decode(config['AUTHENTIK_POSTGRESQL__HOST']).decode()}",
                f"--env=POSTGRES_USER={secret('authentik-db', 'username')}", f"--env=POSTGRES_PASSWORD={secret('authentik-db', 'password')}",
                f"--env=POSTGRES_DB={base64.b64decode(config['AUTHENTIK_POSTGRESQL__NAME']).decode()}",
                f"docker.io/library/postgres:{POSTGRES.split(':')[1].split('.')[0]}-alpine")
            start(worker, config, files)
            port = start(server, config, files)
            api = Client(port, Authorization=f"Bearer {TOKEN}")
            wait("authentik answers", 8, lambda: api("/-/health/ready/")[0] == 200 and api("/api/v3/admin/system/")[0] == 200)
            print("ok    authentik runs, as the user and with the settings of the chart", flush=True)
            report(api("/api/v3/admin/system/")[1]["base_url"] == f"https://{HOST}", "it knows its own address")

            blueprints(api)
            # The server remembers for half a minute that there was no brand yet.
            brand = wait("there is a brand", 2, lambda: (b := Client(port)("/api/v3/core/brands/current/")[1])["matched_domain"] != "fallback" and b)
            report(brand.get("flow_authentication") == "homelab-login", "the login page is the one from Git", str(brand)[:600])
            report("flow_invalidation" in brand and "flow_user_settings" in brand, "the brand has its other flows", str(brand)[:600])
            login(port)

            members = {g["name"]: sorted(u["username"] for u in g["users_obj"])
                       for g in api("/api/v3/core/groups/?include_users=true&page_size=100")[1]["results"]}
            want = {"infra-admins": ["ann"], "household": ["ann", "bob"], "authentik Admins": ["akadmin"]}
            report({name: members.get(name) for name in want} == want, "people are in their groups", str(members))
            admins = [u["username"] for u in api("/api/v3/core/users/?is_superuser=true")[1]["results"]]
            report(admins == ["akadmin"], "only akadmin manages authentik itself", str(admins))

            link = run("docker", "exec", f"{NAME}-authentik-worker", "ak", "create_recovery_key", "60", "ann")
            link = next(line for line in link.splitlines() if line.startswith("/recovery/"))     # as tools/login_link.py does
            browser = Client(port)
            status, _ = browser(link)
            me = browser("/api/v3/core/users/me/")[1]
            report(status == 302 and isinstance(me, dict) and me.get("user", {}).get("username") == "ann", "a login link logs someone in", f"{status} {str(me)[:600]}")
        finally:
            for container in ("authentik-server", "authentik-worker", "postgres"):
                subprocess.run(["docker", "rm", "--force", "--volumes", f"{NAME}-{container}"], capture_output=True)
            subprocess.run(["docker", "network", "rm", NAME], capture_output=True)
    print(f"\n{len(failures)} failed" if failures else "\nauthentik takes everything in identity/")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
