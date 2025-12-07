"""Main ClaudeCodePowerLoader orchestrator"""

import asyncio
import logging
from pathlib import Path
from typing import List, Dict, Optional

from power_loader.adapters.base import ChatAdapter, ChatMessage
from power_loader.config import ChannelAliasManager, ConfigResolver
from power_loader.processes import ClaudeProcessPool
from power_loader.mcp_server import PowerLoaderMCPServer
from power_loader.hooks import HookEventWatcher

logger = logging.getLogger(__name__)


class ClaudeCodePowerLoader:
    """Main orchestrator for multi-platform Claude Code access"""

    def __init__(
        self,
        adapters: List[ChatAdapter],
        alias_manager: ChannelAliasManager,
        config_resolver: ConfigResolver,
        power_loader_root: Path,
        idle_timeout: int = 3600,
        tmux_prefix: str = "claude-",
        mcp_port: int = 3000,
        instance_name: str = "default"
    ):
        """Initialize Power Loader

        Args:
            adapters: List of chat platform adapters
            alias_manager: Channel alias manager
            config_resolver: Config resolver
            power_loader_root: Root directory of Power Loader
            idle_timeout: Process idle timeout in seconds
            tmux_prefix: Prefix for tmux session names (default: "claude-")
            mcp_port: Port for MCP server (default: 3000)
            instance_name: Name of this instance (for multi-instance deployments)
        """
        self.adapters = adapters
        self.alias_manager = alias_manager
        self.config_resolver = config_resolver
        self.power_loader_root = power_loader_root
        self.tmux_prefix = tmux_prefix
        self.mcp_port = mcp_port
        self.instance_name = instance_name

        # Initialize process pool
        self.process_pool = ClaudeProcessPool(
            config_resolver=config_resolver,
            power_loader_root=power_loader_root,
            idle_timeout=idle_timeout,
            tmux_prefix=tmux_prefix,
            instance_name=instance_name
        )

        # Initialize MCP server
        self.mcp_server = PowerLoaderMCPServer(loader=self)

        # Initialize hook watcher (instance-specific file)
        hook_events_file = Path.home() / ".power_loader" / f"hook_events_{instance_name}.jsonl"
        self.hook_watcher = HookEventWatcher(hook_events_file)

        # Track typing indicators per channel
        self._typing_channels: Dict[str, bool] = {}

    def get_adapter_for_platform(self, platform: str) -> Optional[ChatAdapter]:
        """Get adapter for a platform name

        Args:
            platform: Platform name (e.g., 'discord')

        Returns:
            ChatAdapter instance or None
        """
        for adapter in self.adapters:
            if adapter.platform_name == platform:
                return adapter
        return None

    async def _reset_existing_sessions(self):
        """Send /exit to all existing power_loader-managed tmux sessions

        This is needed because when power_loader restarts, the MCP server
        connection is broken, so existing Claude sessions can no longer
        communicate. Sending /exit forces them to terminate so fresh
        sessions can be started on next message.
        """
        import subprocess

        # List all tmux sessions starting with our configured prefix
        try:
            result = subprocess.run(
                ["tmux", "list-sessions", "-F", "#{session_name}"],
                capture_output=True,
                text=True
            )

            if result.returncode != 0:
                logger.debug("No tmux sessions found or tmux not running")
                return

            sessions = [s.strip() for s in result.stdout.strip().split('\n') if s.strip()]
            claude_sessions = [s for s in sessions if s.startswith(self.tmux_prefix)]

            if not claude_sessions:
                logger.debug("No existing claude sessions to reset")
                return

            logger.info(f"Resetting {len(claude_sessions)} existing Claude sessions...")

            for session_name in claude_sessions:
                try:
                    # Send /exit to terminate the Claude Code process
                    # Use the same pattern as message sending: literal text, delay, then Enter
                    subprocess.run(
                        ["tmux", "send-keys", "-t", session_name, "-l", "/exit"],
                        capture_output=True
                    )
                    # Delay to prevent paste detection (same as message sending)
                    await asyncio.sleep(0.5)
                    # Send Enter separately
                    subprocess.run(
                        ["tmux", "send-keys", "-t", session_name, "Enter"],
                        capture_output=True
                    )
                    logger.info(f"Sent /exit to session {session_name}")
                except Exception as e:
                    logger.warning(f"Failed to send /exit to {session_name}: {e}")

            # Give Claude sessions time to exit gracefully
            await asyncio.sleep(2)

            # Clear session files so they get recreated
            session_dir = Path.home() / ".power_loader" / "sessions"
            if session_dir.exists():
                for session_file in session_dir.glob("*.session"):
                    try:
                        session_file.unlink()
                        logger.debug(f"Removed session file: {session_file}")
                    except Exception as e:
                        logger.warning(f"Failed to remove session file {session_file}: {e}")

        except FileNotFoundError:
            logger.debug("tmux not installed or not in PATH")
        except Exception as e:
            logger.warning(f"Error resetting existing sessions: {e}")

    async def run(self):
        """Main event loop - run until fatal error"""
        try:
            # Store reference to main event loop for MCP server
            self.loop = asyncio.get_running_loop()

            # Reset any existing Claude sessions to restore MCP connectivity
            await self._reset_existing_sessions()

            # Start MCP server
            self.mcp_server.start(port=self.mcp_port)
            logger.info(f"MCP server started on port {self.mcp_port}")

            # Start all adapters
            for adapter in self.adapters:
                await adapter.initialize()
                asyncio.create_task(self._listen_adapter(adapter))
                logger.info(f"Started listening on {adapter.platform_name}")

            # Start hook event processor
            asyncio.create_task(self._process_hook_events())

            logger.info(f"🚀 Power Loader running with {len(self.adapters)} adapters")

            # Run forever (or until crash)
            await asyncio.Event().wait()

        except Exception as e:
            logger.critical(f"Fatal error in Power Loader: {e}", exc_info=True)
            # Cleanup: kill all Claude processes
            await self.process_pool.shutdown_all()
            raise  # Re-raise to exit with error code

    async def _listen_adapter(self, adapter: ChatAdapter):
        """Listen to messages from an adapter

        Args:
            adapter: ChatAdapter to listen to
        """
        try:
            async for message in adapter.listen():
                # Handle in background so we don't block other messages
                asyncio.create_task(self._handle_message(adapter, message))
        except Exception as e:
            logger.error(f"Error listening to {adapter.platform_name}: {e}", exc_info=True)
            raise

    async def _handle_message(self, adapter: ChatAdapter, message: ChatMessage):
        """Process incoming message from any platform

        Args:
            adapter: Source adapter
            message: Incoming message
        """
        try:
            # Parse platform and channel from message.channel_id (may contain "platform:channel_id")
            if ':' in message.channel_id:
                platform, channel_id = message.channel_id.split(':', 1)
            else:
                platform = adapter.platform_name
                channel_id = message.channel_id

            # Check whitelist
            config_path = self.alias_manager.get_config_path(
                platform,
                channel_id
            )

            if not config_path:
                # Silently drop (warning already logged by alias_manager)
                return

            logger.info(
                f"Received message from {message.user_name} in "
                f"{message.channel_id} ({config_path})"
            )

            # Get or create Claude process
            process = await self.process_pool.get_process(config_path)

            # Handle slash commands specially
            if message.command:
                if message.command == 'stop':
                    logger.info(f"Executing /stop for {config_path}")
                    await process.send_escape()
                elif message.command == 'clear':
                    logger.info(f"Executing /clear for {config_path}")
                    await process.send_raw_command("/clear")
                else:
                    logger.warning(f"Unknown command: {message.command}")
            else:
                # Send message to Claude's tmux session
                await process.send_message(message)

        except Exception as e:
            logger.error(
                f"Error handling message in {message.channel_id}: {e}",
                exc_info=True
            )
            # Remove failed process so it's recreated next time
            if config_path:
                await self.process_pool.remove(config_path)

    async def _process_hook_events(self):
        """Process hook events from all Claude instances"""
        try:
            async for event in self.hook_watcher.watch():
                asyncio.create_task(self._handle_hook_event(event))
        except Exception as e:
            logger.error(f"Error processing hook events: {e}", exc_info=True)
            raise

    async def _handle_hook_event(self, event: dict):
        """Handle a single hook event

        Args:
            event: Hook event dict
        """
        try:
            # Extract config path from event
            config_path = self._extract_config_path_from_event(event)

            # Claude Code uses 'hook_event_name' field
            hook_event_name = event.get('hook_event_name') or event.get('event_name')

            logger.debug(f"Hook event: {hook_event_name} | config_path: {config_path}")

            if not config_path:
                logger.debug(f"Could not extract config_path from hook event: {event}")
                return

            if hook_event_name == 'UserPromptSubmit':
                # Start typing indicator
                logger.info(f"Starting typing indicator for {config_path}")
                await self._start_typing(config_path)

            elif hook_event_name == 'Stop':
                # Stop typing indicator
                logger.info(f"Stopping typing indicator for {config_path}")
                await self._stop_typing(config_path)

            elif hook_event_name == 'Notification':
                # Claude sent a notification (e.g., tool output) - could also stop typing
                # as it means Claude is actively communicating
                pass

        except Exception as e:
            logger.error(f"Error handling hook event: {e}", exc_info=True)

    def _extract_config_path_from_event(self, event: dict) -> Optional[str]:
        """Extract config path from hook event

        Args:
            event: Hook event dict

        Returns:
            Config path string or None
        """
        # First try direct config_path (added by hook_event.py from env var)
        config_path = event.get('config_path')
        if config_path:
            return config_path

        # Fallback: try to derive from cwd (legacy)
        try:
            cwd = Path(event.get('cwd', ''))
            config_root = Path.home() / ".power_loader" / "config"
            relative_path = cwd.relative_to(config_root)
            return str(relative_path)
        except (ValueError, KeyError):
            return None

    async def _start_typing(self, config_path: str):
        """Start typing indicator for a channel

        Args:
            config_path: Config path (e.g., "discord/dev-backend")
        """
        try:
            # Find platform and channel_id from config_path
            for full_id, path in self.alias_manager.aliases.items():
                if path == config_path:
                    platform, channel_id = full_id.split(':', 1)
                    adapter = self.get_adapter_for_platform(platform)
                    if adapter:
                        await adapter.set_typing(channel_id, True)
                        self._typing_channels[config_path] = True
                        logger.debug(f"Started typing for {config_path}")
                    else:
                        logger.warning(f"No adapter found for platform: {platform}")
                    return

            logger.warning(f"No alias found for config_path: {config_path}")
        except Exception as e:
            logger.warning(f"Failed to start typing for {config_path}: {e}")

    async def _stop_typing(self, config_path: str):
        """Stop typing indicator for a channel

        Args:
            config_path: Config path
        """
        try:
            # Find and stop typing for this channel
            for full_id, path in self.alias_manager.aliases.items():
                if path == config_path:
                    platform, channel_id = full_id.split(':', 1)
                    adapter = self.get_adapter_for_platform(platform)
                    if adapter:
                        await adapter.set_typing(channel_id, False)
                        logger.debug(f"Stopped typing for {config_path}")
                    break

            # Clean up tracking dict
            if config_path in self._typing_channels:
                del self._typing_channels[config_path]

        except Exception as e:
            logger.warning(f"Failed to stop typing for {config_path}: {e}")
