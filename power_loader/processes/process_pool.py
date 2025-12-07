"""Process pool for managing multiple Claude tmux processes"""

import asyncio
import logging
import time
from pathlib import Path
from typing import Dict

from .tmux_process import TmuxClaudeProcess
from power_loader.config import ConfigResolver, ChannelConfig

logger = logging.getLogger(__name__)


class ClaudeProcessPool:
    """Manages pool of Claude tmux processes with lazy initialization"""

    def __init__(self, config_resolver: ConfigResolver, power_loader_root: Path, idle_timeout: int = 3600, tmux_prefix: str = "claude-", instance_name: str = "default"):
        """Initialize process pool

        Args:
            config_resolver: ConfigResolver for looking up channel configs
            power_loader_root: Root directory of Power Loader
            idle_timeout: Seconds before idle processes are cleaned up (default: 1 hour)
            tmux_prefix: Prefix for tmux session names (default: "claude-")
            instance_name: Name of this instance (for multi-instance deployments)
        """
        self.config_resolver = config_resolver
        self.power_loader_root = power_loader_root
        self.idle_timeout = idle_timeout
        self.tmux_prefix = tmux_prefix
        self.instance_name = instance_name
        self.processes: Dict[str, TmuxClaudeProcess] = {}

        # Start cleanup task
        asyncio.create_task(self._cleanup_idle_processes())

    async def get_process(self, config_path: str) -> TmuxClaudeProcess:
        """Get or create Claude process for a config path

        Args:
            config_path: Config path (e.g., "discord/dev-backend")

        Returns:
            TmuxClaudeProcess instance (will be started if new)
        """
        if config_path not in self.processes:
            logger.info(f"Creating new Claude process for {config_path}")

            # Resolve config
            config = self.config_resolver.resolve_for_path(config_path)

            # Create process
            process = TmuxClaudeProcess(
                config_path=config_path,
                config=config,
                power_loader_root=self.power_loader_root,
                tmux_prefix=self.tmux_prefix,
                instance_name=self.instance_name
            )

            # Start it
            await process.start()

            # Store it
            self.processes[config_path] = process

        # Update last used time
        self.processes[config_path].last_used = time.time()

        return self.processes[config_path]

    async def remove(self, config_path: str):
        """Remove a process from the pool (called when process fails)

        Args:
            config_path: Config path to remove
        """
        if config_path in self.processes:
            logger.info(f"Removing failed process for {config_path}")
            process = self.processes[config_path]
            await process.kill()
            del self.processes[config_path]

    async def _cleanup_idle_processes(self):
        """Periodically clean up idle processes"""
        while True:
            await asyncio.sleep(60)  # Check every minute

            now = time.time()
            to_remove = []

            for config_path, process in self.processes.items():
                idle_time = now - process.last_used
                if idle_time > self.idle_timeout:
                    logger.info(f"Cleaning up idle process for {config_path} (idle for {idle_time:.0f}s)")
                    await process.kill()
                    to_remove.append(config_path)

            for config_path in to_remove:
                del self.processes[config_path]

    async def shutdown_all(self):
        """Kill all Claude processes"""
        logger.info("Shutting down all Claude processes...")
        for process in self.processes.values():
            try:
                await process.kill()
            except:
                pass
        self.processes.clear()
