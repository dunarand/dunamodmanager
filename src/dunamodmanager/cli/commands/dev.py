"""Invocation-scoped developer harness settings for desktop launches."""

import os
from argparse import Namespace


def configure(args: Namespace) -> None:
    from dunamodmanager.core.dev import dev_harness

    if getattr(args, "command", None) == "dev":
        mode = args.dev_command
        if mode == "nxm":
            if not getattr(args, "protocol_url", None):
                args.protocol_url = dev_harness.get_test_nxm_uri()
        elif mode == "ror2mm":
            if not getattr(args, "protocol_url", None):
                args.protocol_url = dev_harness.get_test_ror2mm_uri()
        elif mode == "conflicts":
            dev_harness.set_override("fake_conflicts", True)
        elif mode == "mock-proton":
            dev_harness.set_override("mock_proton", True)
        elif mode == "troubleshoot":
            dev_harness.set_override("fake_troubleshoot", True)
        elif mode == "stress":
            if getattr(args, "mods", None) is not None:
                dev_harness.set_override("stress_mods", args.mods)
        elif mode == "launch":
            if getattr(args, "memory", False):
                os.environ["DMM_DEBUG_MEMORY"] = "1"
            if getattr(args, "slow_io_ms", 0):
                dev_harness.set_override("slow_io_threshold_ms", args.slow_io_ms)

    if dev_harness.unmanaged_nxm and not getattr(args, "protocol_url", None):
        args.protocol_url = dev_harness.get_test_nxm_uri()
