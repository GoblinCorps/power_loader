"""Hook event watching and processing"""

import asyncio
import json
import logging
from pathlib import Path
from typing import AsyncIterator

try:
    import inotify.adapters
    import inotify.constants
    INOTIFY_AVAILABLE = True
except ImportError:
    INOTIFY_AVAILABLE = False
    logging.warning("inotify not available, hook events may be delayed")

logger = logging.getLogger(__name__)


class HookEventWatcher:
    """Watches hook events file using inotify"""

    def __init__(self, events_file: Path):
        """Initialize hook event watcher

        Args:
            events_file: Path to hook_events.jsonl file
        """
        self.events_file = events_file
        self.events_file.parent.mkdir(parents=True, exist_ok=True)
        self.events_file.touch(exist_ok=True)
        # Start at end of file to skip old events from previous sessions
        self.file_position = self.events_file.stat().st_size

    async def watch(self) -> AsyncIterator[dict]:
        """Watch hook events file - yields events as they arrive"""
        if not INOTIFY_AVAILABLE:
            # Fallback to polling
            async for event in self._watch_polling():
                yield event
            return

        # Use inotify for instant notification
        i = inotify.adapters.Inotify()
        i.add_watch(
            str(self.events_file.parent),
            mask=inotify.constants.IN_MODIFY | inotify.constants.IN_CLOSE_WRITE
        )

        logger.info(f"Watching hook events at {self.events_file}")

        # Watch for new events (we skip existing events on startup)
        loop = asyncio.get_event_loop()
        logger.debug(f"Starting inotify watch loop for {self.events_file}")
        while True:
            # Run blocking inotify in executor
            events = await loop.run_in_executor(
                None,
                lambda: list(i.event_gen(timeout_s=1))
            )

            for event_tuple in events:
                if event_tuple is not None:
                    (_, type_names, path, filename) = event_tuple
                    if filename == self.events_file.name:
                        # File was modified, read new lines
                        async for event in self._read_new_events():
                            yield event

    async def _watch_polling(self) -> AsyncIterator[dict]:
        """Fallback polling method when inotify unavailable"""
        logger.warning("Using polling for hook events (inotify not available)")

        while True:
            async for event in self._read_new_events():
                yield event
            await asyncio.sleep(0.1)  # Poll every 100ms

    async def _read_new_events(self) -> AsyncIterator[dict]:
        """Read new lines from current file position"""
        if not self.events_file.exists():
            return

        with open(self.events_file) as f:
            f.seek(self.file_position)
            for line in f:
                line = line.strip()
                if line:
                    try:
                        event = json.loads(line)
                        logger.debug(f"Read hook event: {event.get('hook_event_name')} for {event.get('config_path')}")
                        yield event
                    except json.JSONDecodeError as e:
                        logger.error(f"Failed to parse hook event: {e}")
            self.file_position = f.tell()
