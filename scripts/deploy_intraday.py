"""Protected dispatcher for the paired PAPER jobs. Never echo cloud responses."""

import json
import os
import re
import subprocess
import sys
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from google.cloud import storage
from quant_research.research.intraday_engine import CHECKS

NY = ZoneInfo("America/New_York")
ROLES = ("primary", "exit")


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def command(*args, data=None):
    return subprocess.run(args, input=data, capture_output=True, check=True).stdout


def image(env, sha):
    host = env["GCP_ARTIFACT_REGISTRY_HOSTNAME"]
    repo = f'{host}/{env["GCP_PROJECT_ID"]}/{env["GCP_ARTIFACT_REGISTRY_REPOSITORY"]}/longbridgeplatform/{env["CLOUD_RUN_SERVICE"]}'
    tag = f'{repo}:{sha}-{env["GITHUB_RUN_ID"]}'
    command("gcloud", "auth", "configure-docker", host, "--quiet")
    command("docker", "build", "--pull", "--build-arg", "V7_PAPER_SOURCE_COMMIT=" + sha,
            "-t", tag, "-", data=command("git", "archive", sha))
    command("docker", "push", tag)
    digest = command("gcloud", "artifacts", "docker", "images", "describe", tag,
                     "--format=value(image_summary.digest)").decode().strip()
    require(re.fullmatch("sha256:[0-9a-f]{64}", digest), "digest")
    return repo + "@" + digest


def outside_session():
    now = datetime.now(NY)
    require(not time(9, 15) <= now.time() < time(16, 15), "session")
    return now


def read(blob):
    if not blob.exists():
        return {}
    blob.reload()
    return json.loads(blob.download_as_bytes(if_generation_match=blob.generation))


def write(blob, value):
    blob.upload_from_string(json.dumps(value), "application/json", if_generation_match=blob.generation or 0)


def local(value):
    dt = datetime.fromisoformat(value)
    require(dt.utcoffset() is not None, "timestamp")
    return dt.astimezone(NY)


def completed(row, role, revision, now):
    require(row["revision"] == revision and row["role"] == role and row["shadow"] is True, "peer")
    require(row["calendar"] is True and row["flat"] is True and row["review"] == row["attempt"] == "", "flat")
    ready, end = local(row["ready"]), local(row["at"])
    close = datetime.combine(ready.date(), time.fromisoformat(row["session_close"]), NY)
    require(close.time() == time(16) and row["lost_supervision"] is False
            and row.get("alarm") != "lost_supervision", "supervision")
    require(ready.weekday() < 5 and ready.time() <= time(9, 25) and ready.date() == end.date(), "start")
    require(timedelta() <= end - local(row["broker_at"]) <= timedelta(seconds=120), "broker")
    if role == "primary":
        for slot in CHECKS:
            check = datetime.combine(ready.date(), slot, NY)
            sample = row["samples"][f"{slot:%H%M}+10"]
            poll, at = local(sample["polled"]), local(sample["at"])
            require(check + timedelta(seconds=10) <= poll <= at <= check + timedelta(seconds=60)
                    and check <= local(sample["through"]) <= poll and sample["action"]
                    and sample["target"] in (None, "TQQQ", "SQQQ"), "decision")
    for delay in (0, 5):
        stamp = local(row["receipts"][f"close+{delay}"])
        require(close + timedelta(minutes=delay) <= stamp <= end <= now, "receipt")
    return end.date()


def shadow_proof(blob, root, account, revision, now):
    latest = {r: read(blob(f"{root}/shadow/{account}/{r}.json")) for r in ROLES}
    for row in latest.values():
        require(row["revision"] == revision and row["flat"] is True and row["review"] == row["attempt"] == "", "review")
    try:
        days = {completed(latest[r], r, revision, now) for r in ROLES}
        require(len(days) == 1, "session")
    except (KeyError, TypeError, ValueError):
        saved = read(blob(f"{root}/watch/{account}/{revision}.json"))
        days = {completed(saved[r], r, revision, now) for r in ROLES}
        require(len(days) == 1, "session")
        for row in latest.values():
            if row.get("lost_supervision") or row.get("alarm") == "lost_supervision":
                require(local(row["at"]).date() not in days, "supervision")


def schedule(env, item, action, job):
    args = ["gcloud", "scheduler", "jobs", action]
    if action in ("create", "update"):
        args += ["http", item["scheduler"], "--schedule", item["cron"], "--time-zone", env["ZONE"],
                 "--uri", f"https://run.googleapis.com/v2/{job}:run", "--http-method=POST",
                 "--oauth-service-account-email", item["invoker"], "--max-retry-attempts=0",
                 "--max-retry-duration=0s", "--message-body={}"]
    else:
        args += [item["scheduler"]]
    command(*args, "--location", env["CLOUD_SCHEDULER_LOCATION"], "--quiet")


def install(env, item, role, settings, digest):
    values = dict(INTRADAY_SCOPE="PAPER", INTRADAY_SETTINGS=json.dumps(settings),
                  LONGBRIDGE_PHYSICAL_ACCOUNT_ID=env["LONGBRIDGE_PHYSICAL_ACCOUNT_ID"],
                  GCP_PROJECT_ID=env["GCP_PROJECT_NUMBER"])
    job = item["job"]
    region = "--region=" + env["CLOUD_RUN_REGION"]
    command("gcloud", "run", "jobs", "deploy", job, region, "--quiet", "--image", digest,
            "--service-account", item["runtime"], "--tasks=1", "--parallelism=1",
            "--task-timeout=8h", "--max-retries=0", "--cpu=1", "--memory=512Mi",
            "--command=python", "--args=-m,scripts.start_intraday," + ("exit_only" if role == "exit" else role),
            "--set-env-vars=^|^" + "|".join(f"{k}={v}" for k, v in values.items()))
    command("gcloud", "run", "jobs", "add-iam-policy-binding", job, region, "--quiet",
            "--member=serviceAccount:" + item["invoker"], "--role=roles/run.invoker")


def rollout(env, pair, jobs, settings, digest, seed):
    existing = json.loads(command("gcloud", "scheduler", "jobs", "list", "--format=json",
                                  "--location", env["CLOUD_SCHEDULER_LOCATION"]))
    states = {j["name"].split("/")[-1]: j["state"] for j in existing}
    for role, item in pair.items():
        state = states.get(item["scheduler"])
        if state == "ENABLED":
            schedule(env, item, "pause", jobs[role])
        else:
            require(state in (None, "PAUSED"), "scheduler")
    for item in pair.values():
        if item["scheduler"] in states:
            latest = json.loads(command("gcloud", "run", "jobs", "executions", "list", "--job", item["job"],
                                        "--region", env["CLOUD_RUN_REGION"], "--limit=1", "--format=json"))
            require(not latest or latest[0]["status"].get("completionTime"), "running")
    for role, item in pair.items():
        outside_session()
        install(env, item, role, settings, digest)
    if not seed.exists():
        command("gcloud", "run", "jobs", "execute", pair["primary"]["job"], "--wait",
                "--region", env["CLOUD_RUN_REGION"], "--args=-m,scripts.start_intraday,provision")
        require(seed.exists(), "seed")
    outside_session()
    for role, item in pair.items():
        schedule(env, item, "update" if item["scheduler"] in states else "create", jobs[role])
    for role, item in pair.items():
        if item["scheduler"] in states:
            schedule(env, item, "resume", jobs[role])


def release_mode(requested, old):
    mode = old.get("mode") if requested == "keep" else requested
    require(mode in ("paper", "shadow"), "mode")
    return mode


def deploy(env, blob):
    sha = env["SOURCE_COMMIT"]
    require(re.fullmatch("[0-9a-f]{40}", sha), "input")
    require(command("git", "cat-file", "-t", sha).strip() == b"commit", "commit")
    command("git", "merge-base", "--is-ancestor", sha, "HEAD")
    cfg = json.loads(env["INTRADAY_DEPLOY"])
    pair = {r: cfg[r] for r in ROLES}
    for key in ("scheduler", "runtime", "invoker", "job"):
        require(len({item[key] for item in pair.values()}) == 2, "roles")
    env = dict(env, ZONE=cfg["zone"])
    require(env["ZONE"] == NY.key and [v["cron"] for v in pair.values()] == ["20 9 * * 1-5", "22 9 * * 1-5"], "cron")
    account = env["LONGBRIDGE_PHYSICAL_ACCOUNT_ID"]
    root = cfg["settings"]["root"]
    require(cfg["settings"]["account"] == account and re.fullmatch(r"[\w.-]+", account), "account")
    base = f"{root}/control/{account}/"
    control, release = blob(base + "permit.json"), blob(base + "release.json")
    old, permit = read(release), read(control)
    mode = release_mode(env["MODE"], old)
    revision = mode + "-" + sha
    prefix = f'projects/{env["GCP_PROJECT_ID"]}/locations/{env["CLOUD_RUN_REGION"]}/jobs/'
    jobs = {r: prefix + pair[r]["job"] for r in ROLES}
    target = dict(mode=mode, revision=revision, jobs=jobs)
    require(not old.get("jobs") or old["jobs"] == jobs, "job_binding")
    if old.get("revision", "").endswith("-" + sha):
        target["image"] = old["image"]
    if old == target and permit.get("revision") == revision:
        return
    now = outside_session()
    if mode == "paper" and old.get("mode") != "paper":
        require(old.get("mode") == "shadow", "shadow")
        shadow_proof(blob, root, account, old["revision"], now)
    apply(env, control, release, old, permit, target, cfg, pair, blob(f"{root}/{mode}/{account}/journal/000000000000.json"))


def apply(env, control, release, old, permit, target, cfg, pair, seed):
    account = env["LONGBRIDGE_PHYSICAL_ACCOUNT_ID"]
    if old or permit:
        require(permit["account"] == account and permit["scope"] == "PAPER" and type(permit["enabled"]) is bool, "permit")
    else:
        require(not seed.exists(), "orphan")
    settings = dict(cfg["settings"], shadow=target["mode"] == "shadow", revision=target["revision"],
                    permit_uri=f"gs://{control.bucket.name}/{control.name}")
    target["image"] = target.get("image") or image(env, env["SOURCE_COMMIT"])
    now = outside_session()
    if not permit:
        permit = dict(scope="PAPER", account=account, enabled=True, revision="pending",
                      issued=now.isoformat(), expires=(now + timedelta(days=30)).isoformat())
        write(control, permit)
    write(release, dict(old, deploying=True))
    rollout(env, pair, target["jobs"], settings, target["image"], seed)
    outside_session()
    write(release, target)
    write(control, dict(permit, revision=target["revision"]))


if __name__ == "__main__":
    try:
        client = storage.Client()
        deploy(os.environ, lambda uri: storage.Blob.from_uri(uri, client=client))
    except Exception:
        sys.exit("Intraday PAPER deployment failed. Check binding, session, evidence and paired schedules.")
