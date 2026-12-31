"""In-memory generations and a fake gcloud, with no credentials or network."""

import json
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import deploy_intraday as deploy
from test_intraday_paper import held

ROOT = "gs://example-bucket/day"
PERMIT = ROOT + "/control/sim/permit.json"
NOW = datetime(2026, 12, 18, 17, tzinfo=deploy.NY)


class Blob:
    def __init__(self, cloud, uri):
        self.cloud, self.uri = cloud, uri
        self.bucket = SimpleNamespace(name="example-bucket")
        self.name = uri.partition("example-bucket/")[2]
        self.generation = None

    def exists(self):
        return self.uri in self.cloud.objects

    def reload(self):
        self.generation = self.cloud.objects[self.uri][0]

    def download_as_bytes(self, if_generation_match):
        generation, row = self.cloud.objects[self.uri]
        assert if_generation_match == generation
        return json.dumps(row).encode()

    def upload_from_string(self, data, content, if_generation_match):
        version = self.cloud.objects.get(self.uri, (0,))[0]
        assert content == "application/json"
        if if_generation_match != version:
            raise RuntimeError("conflict")
        self.generation = version + 1
        self.cloud.objects[self.uri] = self.generation, json.loads(data)


class Clock(datetime):
    current = NOW

    @classmethod
    def now(cls, tz):
        return cls.current.astimezone(tz)


class Cloud:
    def __init__(self):
        self.calls, self.objects, self.states, self.jobs = [], {}, {}, {}
        self.fail = self.pause = self.active = False
        cfg = dict(zone=deploy.NY.key, settings=dict(root=ROOT, account="sim", credential="example",
                                                    cap=2000, daily_limit=40, reserve=100))
        for role, minute in zip(deploy.ROLES, (20, 22), strict=True):
            cfg[role] = dict(job=role, scheduler="timer-" + role, runtime="run-" + role,
                             invoker="start-" + role, cron=f"{minute} 9 * * 1-5")
        self.env = dict(GCP_PROJECT_ID="example", GCP_PROJECT_NUMBER="123", CLOUD_RUN_REGION="region",
                        CLOUD_SCHEDULER_LOCATION="region", LONGBRIDGE_PHYSICAL_ACCOUNT_ID="sim",
                        GCP_ARTIFACT_REGISTRY_REPOSITORY="example", GCP_ARTIFACT_REGISTRY_HOSTNAME="example.invalid",
                        CLOUD_RUN_SERVICE="paired", GITHUB_RUN_ID="7", INTRADAY_DEPLOY=json.dumps(cfg))

    def deploy(self, mode="shadow", commit="a"):
        deploy.deploy(dict(self.env, MODE=mode, SOURCE_COMMIT=commit * 40), lambda uri: Blob(self, uri))

    def command(self, *args, data=None):
        self.calls.append(args)
        if args[1] == "cat-file":
            return b"commit"
        if args[1:4] == ("run", "jobs", "executions") and self.active:
            return b'[{"status":{}}]'
        if args[1] == "artifacts":
            return ("sha256:" + "e" * 64).encode()
        if args[1] == "scheduler":
            return self.scheduler(args)
        if args[1:4] == ("run", "jobs", "deploy"):
            if self.fail and args[4] == "exit":
                raise RuntimeError("install")
            self.jobs[args[4]] = args
        if args[1:4] == ("run", "jobs", "execute"):
            assert "--wait" in args and args[-1].endswith(",provision")
            prefix = "shadow" if '"shadow": true' in self.jobs["primary"][-1] else "paper"
            key = ROOT + "/" + prefix + "/sim/journal/000000000000.json"
            assert key not in self.objects
            self.objects[key] = 1, {"opening": 10000}
        return b"[]"

    def scheduler(self, args):
        if args[3] == "list":
            return json.dumps([dict(name=k, state=v) for k, v in self.states.items()])
        if args[3] in ("create", "update"):
            assert "--max-retry-attempts=0" in args
            self.states.setdefault(args[5], "ENABLED")
        if args[3] == "pause":
            self.states[args[4]] = "PAUSED"
        if args[3] == "resume":
            assert self.states[args[4]] == "PAUSED"
            self.states[args[4]] = "ENABLED"
            if self.pause:
                self.stop()

    def stop(self):
        generation, before = self.objects[PERMIT]
        self.objects[PERMIT] = generation + 1, dict(before, enabled=False)

    def proof(self, **changes):
        for role in deploy.ROLES:
            samples = {}
            for slot in deploy.CHECKS:
                at = NOW.replace(hour=slot.hour, minute=slot.minute, second=10).isoformat()
                samples[f"{slot:%H%M}+10"] = dict(at=at, polled=at, through=at, action="wait", target=None)
            row = dict(role=role, revision="shadow-" + "a" * 40, shadow=True, calendar=True, flat=True, review="",
                       session_close="16:00:00", lost_supervision=False, samples=samples if role == "primary" else {},
                       attempt="", ready=NOW.replace(hour=9, minute=22).isoformat(),
                       at=NOW.replace(hour=16, minute=9).isoformat(), broker_at=NOW.replace(hour=16, minute=9).isoformat(),
                       receipts={f"close+{i}": NOW.replace(hour=16, minute=i).isoformat() for i in (0, 5)})
            if role == "exit":
                row.update(changes)
            self.objects[f"{ROOT}/shadow/sim/{role}.json"] = 1, row


@pytest.fixture
def cloud(monkeypatch):
    cloud = Cloud()
    monkeypatch.setattr(deploy, "command", cloud.command)
    monkeypatch.setattr(deploy, "datetime", Clock)
    return cloud


def test_dispatch_and_idempotent_pair(cloud):
    workflow = Path(".github/workflows/deploy-intraday-paper.yml").read_text()
    for item in ("workflow_dispatch:", "refs/heads/main", "environment: longbridge-paper",
                 "persist-credentials: false", "python -m scripts.deploy_intraday",
                 "secrets.INTRADAY_ACCOUNT", "secrets.INTRADAY_IMAGE_REPOSITORY",
                 "secrets.INTRADAY_DEPLOY_PROVIDER", "secrets.INTRADAY_DEPLOYER"):
        assert item in workflow
    cloud.deploy()
    assert len(cloud.states) == len(cloud.jobs) == 2
    for role, job in cloud.jobs.items():
        assert {"--tasks=1", "--max-retries=0", "--task-timeout=8h"} <= set(job)
        assert job[job.index("--image") + 1].endswith("@sha256:" + "e" * 64)
        assert PERMIT in job[-1] and f"run-{role}" in job
    before = cloud.objects.copy()
    cloud.calls.clear()
    cloud.deploy()
    assert before == cloud.objects and all(call[0] == "git" for call in cloud.calls)
    cloud.stop()
    cloud.deploy(commit="b")
    assert not cloud.objects[PERMIT][1]["enabled"]
    assert not any("execute" in call for call in cloud.calls)
    assert all("b" * 40 in job[-1] for job in cloud.jobs.values())


def test_keep_updates_only_the_deployed_mode(cloud):
    workflow = Path(".github/workflows/deploy-intraday-paper.yml").read_text()
    assert "default: keep" in workflow and "${{ inputs.commit || github.sha }}" in workflow
    with pytest.raises(ValueError, match="mode"):
        cloud.deploy("keep")
    assert not cloud.objects and not cloud.jobs
    release = PERMIT.replace("permit", "release")
    cloud.deploy()
    cloud.deploy("keep", "b")
    assert cloud.objects[release][1]["revision"] == "shadow-" + "b" * 40
    cloud.deploy()
    cloud.proof()
    cloud.deploy("paper")
    cloud.deploy("keep", "b")
    assert cloud.objects[release][1]["revision"] == "paper-" + "b" * 40
    assert cloud.objects[PERMIT][1]["revision"] == "paper-" + "b" * 40


@pytest.mark.parametrize("hour,minute", [(9, 15), (12, 0), (16, 14)])
def test_no_change_during_session(cloud, monkeypatch, hour, minute):
    monkeypatch.setattr(Clock, "current", NOW.replace(hour=hour, minute=minute))
    with pytest.raises(ValueError, match="session"):
        cloud.deploy()
    assert not cloud.objects and not cloud.jobs


@pytest.mark.parametrize("bad", [dict(ready=NOW.replace(hour=10).isoformat()), dict(review="open"),
                                 dict(flat=False), dict(receipts={}), dict(attempt="submit"), dict(shadow=False),
                                 dict(revision="old"), dict(calendar=False), dict(broker_at=NOW.isoformat())])
def test_paper_requires_complete_shadow(cloud, bad):
    with pytest.raises(ValueError):
        cloud.deploy("paper")
    cloud.deploy()
    cloud.proof(**bad)
    with pytest.raises((ValueError, KeyError)):
        cloud.deploy("paper")
    cloud.proof()
    cloud.stop()
    cloud.calls.clear()
    cloud.deploy("paper")
    assert not any(call[0] == "docker" for call in cloud.calls)
    assert not cloud.objects[PERMIT][1]["enabled"]
    assert len([k for k in cloud.objects if "/journal/" in k]) == 2


def test_partial_install_fenced_and_concurrent_pause_wins(cloud):
    cloud.deploy()
    cloud.fail = True
    with pytest.raises(RuntimeError, match="install"):
        cloud.deploy(commit="b")
    assert set(cloud.states.values()) == {"PAUSED"}
    cloud.fail, cloud.pause = False, True
    with pytest.raises(RuntimeError, match="conflict"):
        cloud.deploy(commit="b")
    cloud.pause = False
    cloud.deploy(commit="b")
    assert not cloud.objects[PERMIT][1]["enabled"]


def test_account_permit_during_position():
    r = held()
    r.primary.s = replace(r.primary.s, permit_uri=PERMIT)
    r.objects[PERMIT] = json.dumps(dict(r.exit.read("permit"), enabled=False))
    status = r.primary.tick()
    assert status["closing"] and r.working
    r.fill()
    status = r.primary.tick()
    assert status["flat"] and status["stopped"] and status["position_value"] == 0
    assert status["last_trade"]["side"] == "sell" and status["token_expires"]


def test_active_execution_prevents_replacement(cloud):
    cloud.deploy()
    before = cloud.jobs.copy()
    cloud.active = True
    with pytest.raises(ValueError, match="running"):
        cloud.deploy(commit="b")
    assert cloud.jobs == before and set(cloud.states.values()) == {"PAUSED"}


def test_invalid_digest_never_reaches_cloud_run(cloud, monkeypatch):
    def bad(*args, **kwargs):
        return b"unknown" if args[1] == "artifacts" else cloud.command(*args, **kwargs)

    monkeypatch.setattr(deploy, "command", bad)
    with pytest.raises(ValueError, match="digest"):
        cloud.deploy()
    assert not cloud.objects and not cloud.jobs


def test_saved_full_day_survives_a_holiday_but_cannot_clear_review(cloud):
    cloud.deploy()
    cloud.proof()
    rows = {r: cloud.objects[f"{ROOT}/shadow/sim/{r}.json"][1] for r in deploy.ROLES}
    cloud.objects[ROOT + "/watch/sim/shadow-" + "a" * 40 + ".json"] = 1, rows
    cloud.proof(calendar=False, receipts={}, review="unresolved")
    with pytest.raises(ValueError, match="review"):
        cloud.deploy("paper")
    cloud.proof(calendar=False, receipts={})
    cloud.deploy("paper")
    assert cloud.objects[PERMIT][1]["revision"].startswith("paper-")


@pytest.mark.parametrize("bad", ["missing", "late", "unconfirmed", "early", "half", "primary", "exit"])
def test_incomplete_evidence_blocks_promotion(cloud, bad):
    cloud.deploy()
    cloud.proof()
    rows = {r: cloud.objects[f"{ROOT}/shadow/sim/{r}.json"][1] for r in deploy.ROLES}
    primary = rows["primary"]
    sample = primary["samples"]["1130+10"]
    if bad == "missing":
        rows["exit"]["samples"]["1130+10"] = primary["samples"].pop("1130+10")
    elif bad == "late":
        sample["at"] = NOW.replace(hour=11, minute=31, second=1).isoformat()
    elif bad == "unconfirmed":
        sample["through"] = NOW.replace(hour=11, minute=29).isoformat()
    elif bad == "early":
        sample["polled"] = NOW.replace(hour=11, minute=30, second=9).isoformat()
    elif bad == "half":
        primary["session_close"] = "13:00:00"
    else:
        rows[bad]["lost_supervision"] = True
    with pytest.raises((ValueError, KeyError)):
        cloud.deploy("paper", "b")
