"""Offline physical-request counts for equivalent 100-mod Nexus workflows.

Run through docker/run.sh exec; no provider or archive connection leaves the process.
"""

import argparse
import hashlib
import io
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from collections import Counter
from contextlib import ExitStack, nullcontext
from pathlib import Path
from threading import Event, Lock
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

BASELINE = "145f08ddf90410c64ca359227215a4c5681e24c7"
PROFILES = ("empty", "requirements", "mixed", "history")
QUEUE_MODES = ("immediate", "paused", "slow", "sparse")
DOMAIN = "test_game"


def client_pacing_override(client_type, disabled):
    """Count offline HTTP work without changing transport retries or server cooldowns."""
    return (
        patch.object(client_type, "_apply_client_rate_limiting", lambda _self: None)
        if disabled
        else nullcontext()
    )


def source_digest(source: Path) -> str:
    """Identify the complete production source snapshot, including uncommitted edits."""
    digest = hashlib.sha256()
    for path in sorted(p for p in source.rglob("*") if p.is_file()):
        digest.update(path.relative_to(source).as_posix().encode())
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def metadata(mid, changed=False):
    return dict(
        name=f"Test Mod {mid}",
        version="2.0" if changed else "1.0",
        author="Test Author",
        description="Complete description & references",
        picture_url="",
        category_id=7,
        updated_timestamp=1700000020 if changed else 1700000000,
        contains_adult_content=False,
    )


def files(mid, history=False, changed=False):
    def row(fid, version, category=1):
        return dict(
            file_id=fid,
            uid=fid,
            name=f"Component {fid % 10}",
            version=version,
            category_id=category,
            category_name="MAIN" if category == 1 else "OLD_VERSION",
            size_kb=1,
            uploaded_timestamp=1700000020 if version == "2.0" else 1700000000,
            file_name=f"test-{mid}-{fid}-1-0-1700000000.zip",
        )

    rows = [row(mid * 10 + 1, "1.0", 4 if changed else 1)]
    edges = []
    if history:
        rows.append(row(mid * 10 + 3, "1.0"))
        rows.append(row(mid * 10, "0.5", 4))
        edges.append(
            dict(
                old_file_id=mid * 10,
                new_file_id=mid * 10 + 1,
                old_file_name="old.zip",
                new_file_name=rows[0]["file_name"],
                uploaded_timestamp=1700000000,
            )
        )
    if changed:
        rows.append(row(mid * 10 + 2, "2.0"))
        edges.append(
            dict(
                old_file_id=mid * 10 + 1,
                new_file_id=mid * 10 + 2,
                old_file_name=rows[0]["file_name"],
                new_file_name=rows[-1]["file_name"],
                uploaded_timestamp=1700000020,
            )
        )
    return dict(files=rows, file_updates=edges)


class Provider:
    """Instrument requests.Session.send, below production retries and coalescing."""

    def __init__(self, profile):
        self.profile = profile
        self.changed = 0
        self.counts = Counter()
        self.lock = Lock()
        self.archive_gate = Event()
        self.archive_gate.set()
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as archive:
            archive.writestr("content/test.txt", "synthetic payload")
        self.archive = data.getvalue()

    def kind(self, mid):
        if self.profile == "empty":
            return "empty"
        if self.profile == "requirements":
            return "requirements"
        return ("empty", "requirements", "fallback", "requirements")[mid % 4]

    def requirements(self, mid):
        nodes = []
        dlcs = []
        if self.kind(mid) == "requirements":
            nodes = [
                dict(
                    modId=900,
                    gameId=42,
                    modName="Dependency",
                    notes="Required",
                    url="",
                    externalRequirement=False,
                ),
                dict(
                    modId=None,
                    modName="External Tool",
                    notes="Required",
                    url="https://example.test/tool",
                    externalRequirement=True,
                ),
            ]
            dlcs = [dict(notes="Expansion", gameExpansion=dict(id="7", name="Test DLC"))]
        return dict(
            modId=mid,
            name=f"Test Mod {mid}",
            legacyModRequirementsEnabled=False,
            modRequirements=dict(
                nexusRequirements=dict(totalCount=len(nodes), nodes=nodes),
                dlcRequirements=dlcs,
                modsRequiringThisMod=dict(totalCount=0, nodes=[]),
            ),
        )

    def send(self, request, **kwargs):
        from urllib.parse import urlsplit

        import requests

        parsed = urlsplit(request.url)
        path = parsed.path
        body = json.loads(request.body) if request.body else {}
        category = None
        payload = None
        content = None
        if parsed.hostname == "files.nexusmods.com":
            if not self.archive_gate.wait(120):
                raise AssertionError("Archive publication gate was not released")
            category = "archive"
            content = self.archive
        elif parsed.hostname not in ("api.nexusmods.com", "api.nexusmods.com:443"):
            raise AssertionError(f"Unexpected network destination: {request.url}")
        elif "graphql" in path:
            query = body["query"]
            variables = body["variables"]
            has_requirements = "modRequirements" in query
            has_metadata = "updatedAt" in query
            category = (
                "graphql_combined"
                if has_requirements and has_metadata
                else "graphql_requirements"
                if has_requirements
                else "graphql_metadata"
            )
            result = {}
            for key, value in variables.items():
                if key.startswith("modId"):
                    mid = int(value)
                    alias = "mod_" + key[5:] if key[5:] else "mod"
                    result[alias] = self.requirements(mid) if has_requirements else {}
                    if has_metadata:
                        raw = metadata(mid, mid <= self.changed)
                        result[alias].update(
                            gameId=42,
                            modId=mid,
                            status="published",
                            name=raw["name"],
                            version=raw["version"],
                            author=raw["author"],
                            description=raw["description"],
                            pictureUrl="",
                            adultContent=False,
                            updatedAt="2023-11-14T22:13:40Z"
                            if mid <= self.changed
                            else "2023-11-14T22:13:20Z",
                            modCategory=dict(gameId=42, categoryId=7),
                        )
            payload = dict(data=result)
        elif path.endswith("/users/validate.json"):
            category = "account"
            payload = dict(name="Fixture User", is_premium=True, user_id=1)
        elif path.endswith("/mods/batch"):
            category = "status_batch"
            payload = dict(
                data=dict(mods=[dict(id=x, status="published") for x in body["mod_ids"]])
            )
        elif re.search(r"/games/[^/]+\.json$", path):
            category = "game_categories"
            payload = dict(id=42, categories=[dict(category_id=7, name="Test Category")])
        elif "/download_link.json" in path:
            category = "download_link"
            payload = [
                dict(URI="https://files.nexusmods.com/test.zip", name="Fixture", is_premium=True)
            ]
        elif match := re.search(r"/mods/(\d+)/files.json$", path):
            mid = int(match[1])
            category = "files_v1"
            payload = files(mid, self.profile == "history", mid <= self.changed)
        elif match := re.search(r"/games/[^/]+/mods/(\d+)\.json$", path):
            mid = int(match[1])
            category = "metadata_v1"
            payload = metadata(mid, mid <= self.changed)
        elif match := re.search(r"/mods/(\d+)/files$", path):
            mid = int(match[1]) & 0xFFFFFFFF
            category = "files_v3"
            count = 2 if self.profile == "history" else 1
            payload = dict(
                data=dict(
                    mod_files=[
                        dict(
                            id=mid * 10 + i,
                            is_active=True,
                            versions_count=2 if self.profile == "history" else 1,
                        )
                        for i in range(count)
                    ]
                )
            )
        elif match := re.search(r"/mod-files/(\d+)/versions$", path):
            category = "versions_v3"
            payload = dict(
                data=dict(
                    versions=[dict(id=int(match[1]), category="main", is_primary=True)]
                    + (
                        [dict(id=int(match[1]) + 100000, category="archived", is_primary=False)]
                        if self.profile == "history"
                        else []
                    )
                )
            )
        elif match := re.search(r"/mod-file-versions/(\d+)/dependencies$", path):
            category = "dependencies_v3"
            mid = int(match[1]) // 10
            definitions = []
            dlcs = []
            if self.kind(mid) == "fallback":
                definitions = [
                    dict(
                        id="d1",
                        ranges=[
                            dict(
                                target_mod_file=dict(
                                    name="Dependency",
                                    mod=dict(
                                        game_scoped_id=900,
                                        name="Dependency",
                                        game=dict(id=42, domain_name=DOMAIN),
                                    ),
                                )
                            )
                        ],
                    )
                ]
                dlcs = [dict(id="dlc1", targets=[dict(dlc=dict(id="7", name="Test DLC"))])]
            payload = dict(dependency_definitions=definitions, dlc_dependency_definitions=dlcs)
        else:
            raise AssertionError(f"Unexpected endpoint: {request.method} {path}")
        with self.lock:
            self.counts[category] += 1
        response = requests.Response()
        response.status_code = 200
        response.url = request.url
        response.request = request
        response._content = content if content is not None else json.dumps(payload).encode()
        response.raw = io.BytesIO(response._content)
        if category != "archive":
            response.headers["X-RL-Hourly-Remaining"] = "1000"
            response.headers["X-RL-Daily-Remaining"] = "20000"
        response.headers["Content-Length"] = str(len(response._content))
        response.headers["Content-Type"] = "application/zip" if content else "application/json"
        return response


def worker(source, profile, queue_mode="immediate", no_client_pacing=False):
    sys.path.insert(0, str(Path(source) / "src"))
    import requests

    provider = Provider(profile)
    with tempfile.TemporaryDirectory(prefix="nexus-usage-state-") as temp:
        for key in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME"):
            os.environ[key] = str(Path(temp) / key)
        os.environ["PYTHON_KEYRING_BACKEND"] = "keyring.backends.null.Keyring"
        os.environ["DMM_DEV_FAKE_API"] = "0"
        os.environ["DMM_DEV_FAKE_ARCHIVES"] = "0"
        with (
            patch.object(
                requests.Session,
                "send",
                lambda session, request, **kw: provider.send(request, **kw),
            ),
            ExitStack() as overrides,
        ):
            from dunamodmanager.core import api
            from dunamodmanager.core import downloader as dl_module
            from dunamodmanager.core.api.client import NexusAPIClient
            from dunamodmanager.core.config import config
            from dunamodmanager.core.db import DatabaseManager
            from dunamodmanager.core.manager import ModManager
            from dunamodmanager.core.models import (
                ModSourceType,
                ProviderModReference,
            )
            from dunamodmanager.core.models.enums import DownloadStatus
            from dunamodmanager.core.services.dependency.sync_service import RequirementsSyncService
            from dunamodmanager.core.services.nxm_service import NxmService
            from dunamodmanager.core.services.provider_identity_service import (
                ProviderIdentityService,
            )
            from dunamodmanager.gui.controllers.update_checker import UpdateCheckController

            overrides.enter_context(client_pacing_override(NexusAPIClient, no_client_pacing))
            api.get_api_key = lambda: "fixture-key"
            api.get_oauth_tokens = lambda: None
            config.smart_update_enabled = False
            config.smart_update_skip_unstaged = False
            config.auto_fetch_requirements_on_download = True
            config.nexus_download_fetch_queue_enabled = queue_mode != "immediate"
            config.nexus_download_fetch_start_paused = queue_mode != "immediate"
            config.nexus_download_fetch_window_seconds = 60
            db = DatabaseManager(config.db_path)
            client = NexusAPIClient()
            client.check_api_limits()
            # Stable UUIDs and hash seed make candidate group membership repeatable.
            from uuid import UUID

            import dunamodmanager.core.db.repositories.mod_identities_repo as identities_repo

            sequence = iter(range(1, 10000))
            identities_repo.uuid4 = lambda: UUID(int=next(sequence))
            identities = [
                db.identities.get_or_create(
                    ProviderModReference(DOMAIN, ModSourceType.NEXUS, str(mid))
                )
                for mid in range(1, 101)
            ]
            sync = RequirementsSyncService(db=db, api=client)
            results = []
            manager: Any = SimpleNamespace()
            manager.db, manager.config, manager.nexus_client = db, config, client
            manager.provider_identity_service = ProviderIdentityService(db)
            manager.fetch_and_store_mod_requirements = sync.fetch_and_store_mod_requirements
            owned_manager = None
            fetch_queue = None
            # Current source has a real lifecycle owner even with optimization
            # disabled; old revisions keep their original minimal harness owner.
            if hasattr(ModManager, "enable_nexus_fetch_queue"):
                owned_manager = ModManager(db=db)
                owned_manager.nexus_client = client
                manager = owned_manager
            if queue_mode != "immediate":
                fetch_queue = manager.enable_nexus_fetch_queue()
                assert fetch_queue is not None
                assert fetch_queue.snapshot().paused
            if queue_mode == "slow":
                provider.archive_gate.clear()
            config.get_game_download_dir(DOMAIN)
            dl = dl_module.DownloadManager(max_concurrent=100)
            original_downloader = dl_module.downloader
            dl_module.downloader = dl
            service = NxmService(db, api=client, manager=manager, downloader=dl)
            completed = Event()
            completed_count = [0]
            errors = []
            lock = Lock()

            def done(job):
                with lock:
                    completed_count[0] += 1
                    if completed_count[0] == 100:
                        completed.set()

            def fail(error):
                errors.append(str(error))
                completed.set()

            def record(name):
                counts = dict(sorted(provider.counts.items()))
                results.append(
                    dict(
                        workflow=name,
                        counts=counts,
                        api_requests=sum(v for k, v in counts.items() if k != "archive"),
                        archive_requests=counts.get("archive", 0),
                    )
                )
                provider.counts.clear()

            for mid in range(1, 101):
                service.handle_nxm_url(
                    f"nxm://{DOMAIN}/mods/{mid}/files/{mid * 10 + 1}",
                    on_complete=done,
                    on_error=fail,
                )
                if queue_mode == "sparse":
                    assert fetch_queue is not None
                    fetch_queue.fetch_now()
                    assert fetch_queue.wait_idle(timeout=120), "Sparse fetch did not finish"
                    assert fetch_queue.snapshot().pending == 0
                    assert fetch_queue.snapshot().failed == 0
            if fetch_queue is not None:
                fetch_queue.fetch_now()
                assert fetch_queue.wait_idle(timeout=120), "Collected fetch did not finish"
                fetched = fetch_queue.snapshot()
                assert fetched.pending == 0 and fetched.active == 0 and fetched.failed == 0, fetched
                assert fetched.paused, "Manual dispatch resumed the collection timer"
                if queue_mode == "slow":
                    assert completed_count[0] == 0, "An archive finished before its release"
                    assert all(
                        db.has_mod_requirements_synced(DOMAIN, identity.mod_uid)
                        for identity in identities
                    ), "Slow downloads gated requirement fetching"
                provider.archive_gate.set()
            assert completed.wait(120), "Downloads did not finish"
            assert not errors, errors
            # Drain every submitted requirements future before inspecting counters.
            service._requirements_executor.shutdown(wait=True)
            assert completed_count[0] == 100
            assert all(
                j.status == DownloadStatus.COMPLETED
                and j.file_path is not None
                and j.file_path.read_bytes() == provider.archive
                for j in dl.get_jobs()
            )
            for mid, identity in enumerate(identities, 1):
                metadata_row = db.get_mod_metadata(DOMAIN, identity.mod_uid)
                assert metadata_row is not None
                saved = dict(metadata_row)
                assert all(saved[key] == value for key, value in metadata(mid).items())
                assert len(db.get_mod_files_all(DOMAIN, identity.mod_uid)) == len(
                    files(mid, profile == "history")["files"]
                )
                reqs = db.get_mod_requirements(DOMAIN, identity.mod_uid)
                assert len(reqs) == (
                    2
                    if provider.kind(mid) == "requirements"
                    else 1
                    if provider.kind(mid) == "fallback"
                    else 0
                ), (mid, reqs)
                assert db.has_mod_requirements_synced(DOMAIN, identity.mod_uid)
                if provider.kind(mid) == "requirements":
                    assert {r["req_mod_name"] for r in reqs} == {"Dependency", "External Tool"}
                    assert any(
                        r["is_external"] and r["url"] == "https://example.test/tool" for r in reqs
                    )
                    assert any(r["provider_mod_id"] == "900" and not r["is_external"] for r in reqs)
                elif provider.kind(mid) == "fallback":
                    assert reqs[0]["provider_mod_id"] == "900"
                assert len(db.get_mod_dlc_requirements(DOMAIN, identity.mod_uid)) == (
                    0 if provider.kind(mid) == "empty" else 1
                )
            record("initial_downloads")
            # Persisted DLC identities and notes are part of the acceptance gate.
            for mid, identity in enumerate(identities, 1):
                for dlc in db.get_mod_dlc_requirements(DOMAIN, identity.mod_uid):
                    assert dlc["dlc_id"] == "7" and dlc["dlc_name"] == "Test DLC"
            # Same cached initial library for each changed fraction (DB snapshot).
            snapshot = Path(temp) / "snapshot.db"
            import sqlite3

            with sqlite3.connect(db.db_path) as connection, sqlite3.connect(snapshot) as backup:
                connection.backup(backup)
            context: Any = SimpleNamespace()
            context.manager = type(
                "ActivityContext",
                (),
                dict(
                    get_known_activity_keys=lambda *a: set(),
                    get_local_mods=lambda *a: [],
                    get_activity_feed=lambda *a: [],
                    get_activity_unread_count=lambda *a: 0,
                ),
            )()
            for changed in (0, 10, 100):
                with sqlite3.connect(snapshot) as backup, sqlite3.connect(db.db_path) as connection:
                    backup.backup(connection)
                provider.changed = changed
                outcomes, _, _, _ = UpdateCheckController._run_update_check(
                    context, DOMAIN, Event(), lambda *a: None
                )
                assert len(outcomes) == 100 and all(
                    str(v.value) == "checked" for v in outcomes.values()
                ), Counter(str(v) for v in outcomes.values())
                for mid, identity in enumerate(identities, 1):
                    actual = {
                        str(r["file_id"]) for r in db.get_mod_files_all(DOMAIN, identity.mod_uid)
                    }
                    assert actual == {
                        str(r["file_id"])
                        for r in files(mid, profile == "history", mid <= changed)["files"]
                    }
                    assert len(db.get_mod_file_updates(DOMAIN, identity.mod_uid)) == len(
                        files(mid, profile == "history", mid <= changed)["file_updates"]
                    )
                    updated_row = db.get_mod_metadata(DOMAIN, identity.mod_uid)
                    assert updated_row is not None
                    updated = dict(updated_row)
                    assert all(
                        updated[key] == value
                        for key, value in metadata(mid, mid <= changed).items()
                    )
                    if mid <= changed:
                        assert str(
                            db.get_latest_file_in_update_chain(
                                DOMAIN, identity.mod_uid, str(mid * 10 + 1)
                            )
                        ) == str(mid * 10 + 2)
                record(f"check_{changed}_changed")
            # Direct in-app update action: all 100 get the selected chain target.
            for mid, identity in enumerate(identities, 1):
                job = ModManager.download_mod(
                    manager,
                    DOMAIN,
                    identity.mod_uid,
                    file_id=str(mid * 10 + 2),
                    expected_filename=f"update-{mid}.zip",
                )
                assert job is not None
            # Wait deterministically on production workers using a completion condition.
            from time import monotonic

            deadline = monotonic() + 120
            while (
                any(
                    j.status not in (DownloadStatus.COMPLETED, DownloadStatus.ERROR)
                    for j in dl.get_jobs()
                )
                and monotonic() < deadline
            ):
                Event().wait(0.02)
            assert len(dl.get_jobs()) == 200
            assert all(
                j.status == DownloadStatus.COMPLETED
                and j.file_path is not None
                and j.file_path.read_bytes() == provider.archive
                for j in dl.get_jobs()
            ), [
                (j.status, j.error_msg)
                for j in dl.get_jobs()
                if j.status != DownloadStatus.COMPLETED
            ]
            if fetch_queue is not None:
                fetch_queue.fetch_now()
                assert fetch_queue.wait_idle(timeout=120), "Update information did not finish"
                fetched = fetch_queue.snapshot()
                assert fetched.pending == 0 and fetched.active == 0 and fetched.failed == 0, fetched
            record("download_100_updates_direct")
            service.close()
            if owned_manager is not None:
                owned_manager.close()
            dl.shutdown(5)
            client.close()
            db.close()
            original_downloader.shutdown(5)
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", default=BASELINE)
    parser.add_argument("--current", default="HEAD")
    parser.add_argument("--output", type=Path, default=Path("benchmarks/nexus-usage.json"))
    parser.add_argument("--trials", type=int, default=3)
    parser.add_argument("--source", type=Path)
    parser.add_argument("--profile", choices=PROFILES)
    parser.add_argument("--queue-mode", choices=QUEUE_MODES, default="immediate")
    parser.add_argument("--queue-modes", nargs="+", choices=QUEUE_MODES, default=["immediate"])
    parser.add_argument(
        "--no-client-pacing",
        action="store_true",
        help="Count offline HTTP attempts without client pacing; not a latency measurement",
    )
    args = parser.parse_args()
    if os.environ.get("DMM_DEV_CONTAINER") != "1":
        parser.error("Run in the isolated development container")
    if args.trials < 1:
        parser.error("--trials must be positive")
    if args.source and args.profile is None:
        parser.error("--source requires --profile")
    logging.basicConfig(level=logging.ERROR)
    if args.source:
        print(json.dumps(worker(args.source, args.profile, args.queue_mode, args.no_client_pacing)))
        return
    output: dict[str, Any] = dict(
        provider_fixture=True,
        python=sys.version,
        harness_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        baseline=subprocess.check_output(["git", "rev-parse", args.baseline], text=True).strip(),
        current=(
            "working-tree"
            if args.current == "working-tree"
            else subprocess.check_output(["git", "rev-parse", args.current], text=True).strip()
        ),
        trials=args.trials,
        count=100,
        queue_modes=args.queue_modes,
        client_pacing=not args.no_client_pacing,
        results=[],
    )
    with tempfile.TemporaryDirectory(prefix="nexus-usage-source-") as temp:
        for label in ("baseline", "current"):
            source = Path(temp) / label
            source.mkdir()
            if output[label] == "working-tree":
                shutil.copytree("src", source / "src", ignore=shutil.ignore_patterns("__pycache__"))
                output["working_tree_src_sha256"] = source_digest(source / "src")
            else:
                archive = subprocess.check_output(["git", "archive", output[label], "src"])
                with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
                    tar.extractall(source, filter="data")
            for profile in [args.profile] if args.profile else PROFILES:
                for trial, queue_mode in (
                    (trial, mode)
                    for mode in (args.queue_modes if label == "current" else ["immediate"])
                    for trial in range(args.trials)
                ):
                    env = dict(os.environ, PYTHONHASHSEED="0")
                    run = subprocess.run(
                        [
                            sys.executable,
                            __file__,
                            "--source",
                            str(source),
                            "--profile",
                            profile,
                            "--queue-mode",
                            queue_mode,
                            *(["--no-client-pacing"] if args.no_client_pacing else []),
                        ],
                        env=env,
                        text=True,
                        capture_output=True,
                        check=False,
                        timeout=600,
                    )
                    if run.returncode:
                        raise RuntimeError(run.stderr + run.stdout)
                    output["results"].append(
                        dict(
                            revision=label,
                            queue_mode=queue_mode,
                            profile=profile,
                            trial=trial + 1,
                            workflows=json.loads(run.stdout),
                            accepted=True,
                        )
                    )
                    print(f"{label} {profile} {queue_mode} trial {trial + 1}: complete", flush=True)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(output, indent=2) + "\n")


if __name__ == "__main__":
    main()
