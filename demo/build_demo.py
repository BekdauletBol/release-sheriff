"""Build the demo incident: a git repo with a three-commit release train, and the
requests that failed in "production" after it was deployed.

    python demo/build_demo.py work/            # release train with one bad commit
    python demo/build_demo.py work/ --outage   # payment provider outage, no bad commit

Writes work/shop (git repo, tags v1.0 and v1.1) and work/incident/
(failed.jsonl, healthy.jsonl, errors.log, incident.json).
Nothing is faked: the deployed release is started, sample traffic is replayed
against it, and only the requests that really failed are recorded.
"""
import argparse
import json
import os
import random
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))


def git(repo, *args, env=None):
    return subprocess.run(["git", "-C", repo, *args], check=True, capture_output=True, text=True, env=env).stdout.strip()


def commit(repo, message, author):
    name, email = author
    env = dict(os.environ, GIT_AUTHOR_NAME=name, GIT_AUTHOR_EMAIL=email,
               GIT_COMMITTER_NAME=name, GIT_COMMITTER_EMAIL=email)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message, env=env)


def edit(path, old, new):
    with open(path) as f:
        text = f.read()
    assert text.count(old) == 1, f"edit target not unique in {path}: {old!r}"
    with open(path, "w") as f:
        f.write(text.replace(old, new))


def build_repo(repo):
    os.makedirs(repo)
    git(repo, "init", "-q", "-b", "main")
    shutil.copy(os.path.join(HERE, "service", "app.py"), os.path.join(repo, "app.py"))
    with open(os.path.join(repo, "README.md"), "w") as f:
        f.write("# shop-api\n\nStart: `python app.py 8080`\n")
    commit(repo, "shop-api v1.0", ("Aigerim S.", "aigerim@example.com"))
    git(repo, "tag", "v1.0")

    app = os.path.join(repo, "app.py")
    # 1. the bad commit: a "faster" price index that only covers the first 20 products
    edit(app, 'COUPONS = {"WELCOME10": 10, "WINTER25": 25}\n',
         'COUPONS = {"WELCOME10": 10, "WINTER25": 25}\n'
         'PRICE_BY_ID = {p["id"]: p["price_cents"] for p in PRODUCTS[:20]}  # hot items first\n')
    edit(app, '''def price_of(product_id):
    for p in PRODUCTS:
        if p["id"] == product_id:
            return p["price_cents"]
    raise LookupError(f"unknown product {product_id}")''',
         '''def price_of(product_id):
    return PRICE_BY_ID.get(product_id)''')
    commit(repo, "perf: index product prices by id", ("Daniyar K.", "daniyar@example.com"))

    # 2. harmless: tolerate spaces around coupon codes
    edit(app, 'coupon = (body.get("coupon") or "").upper()', 'coupon = (body.get("coupon") or "").strip().upper()')
    commit(repo, "chore: accept coupon codes with surrounding spaces", ("Aigerim S.", "aigerim@example.com"))

    # 3. harmless: docs
    os.makedirs(os.path.join(repo, "docs"))
    with open(os.path.join(repo, "docs", "API.md"), "w") as f:
        f.write("# Checkout API\n\nPOST /checkout {\"items\": [{\"id\": 3, \"qty\": 2}], \"coupon\": \"WELCOME10\"}\n")
    commit(repo, "docs: describe the checkout API", ("Marat T.", "marat@example.com"))
    git(repo, "tag", "v1.1")


def traffic(seed=7, n=60):
    rnd = random.Random(seed)
    reqs = []
    for _ in range(n):
        if rnd.random() < 0.25:
            reqs.append({"method": "GET", "path": "/products", "query": {"page": rnd.randint(1, 4)}})
        else:
            items = [{"id": rnd.randint(1, 40), "qty": rnd.randint(1, 3)} for _ in range(rnd.randint(1, 3))]
            body = {"items": items}
            if rnd.random() < 0.3:
                body["coupon"] = rnd.choice(["WELCOME10", "WINTER25", "BOGUS"])
            reqs.append({"method": "POST", "path": "/checkout", "body": body})
    return reqs


def send(port, req):
    url = f"http://127.0.0.1:{port}{req['path']}"
    if req.get("query"):
        url += "?" + "&".join(f"{k}={v}" for k, v in req["query"].items())
    data = json.dumps(req["body"]).encode() if "body" in req else None
    r = urllib.request.Request(url, data=data, method=req["method"], headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(r, timeout=5) as resp:
            return resp.status
    except urllib.error.HTTPError as exc:
        return exc.code


def record_production(repo, out, outage):
    """Deploy v1.1, send traffic, keep the requests that failed and the server's error log."""
    port = 18080
    env = dict(os.environ, PAYMENTS_DOWN="1" if outage else "0")
    log_path = os.path.join(out, "errors.log")
    with open(log_path, "w") as log:
        proc = subprocess.Popen([sys.executable, "app.py", str(port)], cwd=repo, env=env, stderr=log)
        try:
            for _ in range(100):
                try:
                    if send(port, {"method": "GET", "path": "/health"}) == 200:
                        break
                except OSError:
                    time.sleep(0.1)
            failed, healthy = [], []
            for req in traffic():
                (failed if send(port, req) >= 500 else healthy).append(req)
        finally:
            proc.terminate()
            proc.wait()
    for name, rows in (("failed.jsonl", failed), ("healthy.jsonl", healthy)):
        with open(os.path.join(out, name), "w") as f:
            f.writelines(json.dumps(r) + "\n" for r in rows)
    start = "env PAYMENTS_DOWN=1 python app.py {port}" if outage else "python app.py {port}"
    incident = {
        "service": "shop-api",
        "alert": f"{len(failed)} of {len(failed) + len(healthy)} sampled requests returned 5xx after deploying v1.1",
        "repo": os.path.abspath(repo),
        "deployed": "v1.1",
        "previous": "v1.0",
        "start": start,
        "health": "/health",
        "failed_requests": os.path.abspath(os.path.join(out, "failed.jsonl")),
        "healthy_requests": os.path.abspath(os.path.join(out, "healthy.jsonl")),
        "error_log": os.path.abspath(log_path),
    }
    with open(os.path.join(out, "incident.json"), "w") as f:
        json.dump(incident, f, indent=2)
    return incident


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("workdir")
    p.add_argument("--outage", action="store_true", help="payment provider down: failures are not caused by a commit")
    args = p.parse_args()
    if os.path.exists(args.workdir):
        shutil.rmtree(args.workdir)
    repo, out = os.path.join(args.workdir, "shop"), os.path.join(args.workdir, "incident")
    os.makedirs(out)
    build_repo(repo)
    incident = record_production(repo, out, args.outage)
    print(json.dumps(incident, indent=2))


if __name__ == "__main__":
    main()
