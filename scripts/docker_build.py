#!/usr/bin/env python3
"""Explicit, bounded image setup for Docker QA; never overwrite an existing tag."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

from qa import run_command, write_summary

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True)
    parser.add_argument("--uid-image", required=True)
    parser.add_argument("--log-dir", type=Path, required=True)
    parser.add_argument("--cache-from", action="append", default=[])
    parser.add_argument("--cache-to", action="append", default=[])
    parser.add_argument("--build-arg", action="append", default=[])
    args = parser.parse_args()
    images = (args.image, args.uid_image)
    if len(set(images)) != 2 or any(
        not re.fullmatch(r"[a-z0-9][a-z0-9._/-]*:[a-zA-Z0-9_][a-zA-Z0-9_.-]*", image)
        for image in images
    ):
        parser.error("Supply two distinct explicit image tags")
    args.log_dir.mkdir(parents=True, exist_ok=True)
    records = []

    def execute(label: str, command: list[str], timeout: float) -> int:
        started = time.monotonic()
        code, output = run_command(
            command,
            cwd=ROOT,
            env=os.environ.copy(),
            log_path=args.log_dir / f"{label}.log",
            timeout=timeout,
        )
        records.append(
            {
                "step": label,
                "command": command,
                "exit_code": code,
                "duration_s": time.monotonic() - started,
            }
        )
        if code:
            print(output, file=sys.stderr)
        return code

    code = 1
    try:
        if execute("daemon", ["docker", "info"], 30):
            return 1
        # docker image ls returns success even when absent, so daemon/inspect errors
        # cannot be mistaken for permission to replace a tag.
        for index, image in enumerate(images):
            label = f"existing-{index}"
            if execute(label, ["docker", "image", "ls", "--quiet", image], 30):
                return 1
            if (args.log_dir / f"{label}.log").read_text().strip():
                print(f"Refusing to overwrite existing image: {image}", file=sys.stderr)
                return 1
        if args.cache_from or args.cache_to:
            base_build_cmd = [
                "docker",
                "buildx",
                "build",
                "--load",
                "-f",
                "docker/Dockerfile",
                "-t",
                args.image,
            ]
            for cache_spec in args.cache_from:
                base_build_cmd.extend(["--cache-from", cache_spec])
            for cache_spec in args.cache_to:
                base_build_cmd.extend(["--cache-to", cache_spec])
        else:
            base_build_cmd = ["docker", "build", "-f", "docker/Dockerfile", "-t", args.image]
        for build_arg in args.build_arg:
            base_build_cmd.extend(["--build-arg", build_arg])
        base_build_cmd.append(".")
        if execute("base-build", base_build_cmd, 1200):
            return 1
        dockerfile = args.log_dir.resolve() / "Dockerfile.uid"
        dockerfile.write_text(
            f"FROM {args.image}\nUSER root\n"
            "RUN groupmod -g 2001 dev && usermod -u 2001 -g 2001 dev "
            "&& chown -R 2001:2001 /home/dev /opt/venv\nUSER dev\n"
        )
        if execute(
            "uid-build",
            [
                "docker",
                "build",
                "-f",
                str(dockerfile),
                "-t",
                args.uid_image,
                str(args.log_dir.resolve()),
            ],
            600,
        ):
            return 1
        code = execute("provenance", ["docker", "image", "inspect", *images], 30)
        return code
    finally:
        write_summary(
            args.log_dir / "build-summary.json",
            {"images": images, "exit_code": code, "steps": records},
        )
        print(json.dumps({"DMM_DOCKER_IMAGE": args.image, "DMM_DOCKER_UID_IMAGE": args.uid_image}))


if __name__ == "__main__":
    raise SystemExit(main())
