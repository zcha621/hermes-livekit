"""Read-only Hermes capability preflight, before MiRA changes an installation.

Version numbers alone do not establish profile isolation. Import the installed
interfaces and check the methods used by MiRA; report only API names and exception
types, never runtime configuration, credentials or exception messages.
"""
from __future__ import annotations

import argparse
import importlib
import inspect
import json
import os
from tempfile import TemporaryDirectory
from pathlib import Path
import sys

REQUIRED = {
    "hermes_constants": ("get_hermes_home", "get_process_hermes_home", "set_hermes_home_override",
                         "reset_hermes_home_override"),
    "agent.secret_scope": ("get_secret", "set_secret_scope", "reset_secret_scope", "set_multiplex_active",
                           "build_profile_secret_scope"),
    "gateway.platforms._shared": ("get_scoped_secret",),
    "cron.jobs": ("create_job", "list_jobs", "update_job"),
}


def check(runtime_root):
    root = Path(runtime_root).resolve()
    sys.path.insert(0, str(root))
    failures = []
    for name, attributes in REQUIRED.items():
        try:
            module = importlib.import_module(name)
            origin = Path(module.__file__).resolve()
            if not origin.is_relative_to(root):
                failures.append({"module": name, "error": "imported_from_another_runtime"})
                continue
            missing = [attribute for attribute in attributes if not callable(getattr(module, attribute, None))]
            if missing:
                failures.append({"module": name, "missing": missing})
        except Exception as exc:
            failures.append({"module": name, "error": type(exc).__name__})
    if not failures:
        from cron.jobs import create_job
        parameters = inspect.signature(create_job).parameters
        missing = sorted({"prompt", "schedule", "deliver", "script", "enabled_toolsets"} - parameters.keys())
        if missing:
            failures.append({"module": "cron.jobs.create_job", "missing_parameters": missing})
    return {"compatible": not failures, "failures": failures}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime-root", type=Path, required=True)
    args = parser.parse_args()
    previous = os.environ.get("HERMES_HOME")
    try:
        with TemporaryDirectory(prefix="mira-runtime-preflight-") as home:
            os.environ["HERMES_HOME"] = home
            result = check(args.runtime_root)
    finally:
        if previous is None:
            os.environ.pop("HERMES_HOME", None)
        else:
            os.environ["HERMES_HOME"] = previous
    print(json.dumps(result))
    if not result["compatible"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
