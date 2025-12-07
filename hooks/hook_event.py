#!/usr/bin/env python3
"""Generic hook that logs all events to JSONL"""

import json
import os
import sys
from pathlib import Path
from datetime import datetime


def main():
    try:
        hook_input = json.load(sys.stdin)

        # Add timestamp if not present
        if "timestamp" not in hook_input:
            hook_input["timestamp"] = datetime.now().isoformat()

        # Add config_path from environment variable (set by power_loader)
        config_path = os.environ.get('POWER_LOADER_CONFIG_PATH')
        if config_path:
            hook_input["config_path"] = config_path

        # Get instance name for instance-specific event file
        instance_name = os.environ.get('POWER_LOADER_INSTANCE', 'default')

        # Append to instance-specific hook events file
        events_file = Path.home() / ".power_loader" / f"hook_events_{instance_name}.jsonl"
        events_file.parent.mkdir(parents=True, exist_ok=True)

        with open(events_file, "a") as f:
            f.write(json.dumps(hook_input) + "\n")

    except Exception as e:
        # Log errors to a debug file instead of silently failing
        try:
            debug_file = Path.home() / ".power_loader" / "hook_errors.log"
            debug_file.parent.mkdir(parents=True, exist_ok=True)
            with open(debug_file, "a") as f:
                f.write(f"{datetime.now().isoformat()} - Error: {e}\n")
        except:
            pass

    sys.exit(0)


if __name__ == "__main__":
    main()
