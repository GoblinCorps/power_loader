#!/usr/bin/env python3
"""SessionStart hook - captures new session IDs"""

import json
import sys
from pathlib import Path


def main():
    try:
        hook_input = json.load(sys.stdin)

        # Get config path from environment variable
        import os
        config_path = os.environ.get('POWER_LOADER_CONFIG_PATH')
        if not config_path:
            # Can't determine channel without config path
            sys.exit(0)

        # Write session ID to file
        session_file = Path.home() / ".power_loader" / "sessions" / f"{config_path}.session"
        session_file.parent.mkdir(parents=True, exist_ok=True)
        session_file.write_text(hook_input['session_id'])

    except Exception:
        # Silently fail - don't break Claude
        pass

    sys.exit(0)


if __name__ == "__main__":
    main()
