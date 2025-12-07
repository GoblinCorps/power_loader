"""Power Loader MCP Server - exposes chat state to Claude"""

import logging
import threading
import time
from typing import Dict, List, Optional  # Optional and List used in MCP tool signatures
from fastmcp import FastMCP

logger = logging.getLogger(__name__)


class PowerLoaderMCPServer:
    """MCP server that exposes Power Loader state to Claude"""

    def __init__(self, loader):
        """Initialize MCP server

        Args:
            loader: Reference to main ClaudeCodePowerLoader instance
        """
        self.loader = loader
        self.mcp = FastMCP(name="PowerLoader")
        self._register_tools()
        self.server_thread = None

    def _register_tools(self):
        """Register all MCP tools"""

        @self.mcp.tool
        async def send_message(channel_id: str, content: str, attachments: Optional[List[str]] = None) -> Dict:
            """Send a message to any configured channel, optionally with file attachments.

            Args:
                channel_id: Target channel (e.g., "discord:1234567890" or alias like "dev-backend")
                content: Message text to send
                attachments: Optional list of file paths to attach (images, audio, documents).
                           Relative paths are resolved against the channel's working directory.

            Returns:
                Status and timestamp of sent message
            """
            try:
                # Resolve channel reference
                platform, resolved_channel_id = self.loader.alias_manager.resolve_channel_id(channel_id)

                # Get adapter for platform
                adapter = self.loader.get_adapter_for_platform(platform)
                if not adapter:
                    return {"error": f"No adapter for platform: {platform}", "sent": False}

                # Resolve relative attachment paths against channel's working directory
                resolved_attachments = None
                if attachments:
                    resolved_attachments = []
                    # Get channel's working directory
                    config_path = self.loader.alias_manager.get_config_path(platform, resolved_channel_id)
                    if config_path:
                        channel_config = self.loader.config_resolver.resolve_for_path(config_path)
                        working_dir = channel_config.working_dir
                    else:
                        working_dir = None

                    for file_path in attachments:
                        from pathlib import Path
                        path = Path(file_path)
                        if path.is_absolute():
                            resolved_attachments.append(str(path))
                        elif working_dir:
                            # Resolve relative path against channel's working directory
                            resolved_path = working_dir / path
                            resolved_attachments.append(str(resolved_path))
                            logger.debug(f"Resolved attachment {file_path} -> {resolved_path}")
                        else:
                            # No working directory, use as-is
                            resolved_attachments.append(file_path)

                # Send via adapter - need to run on main event loop since MCP server is in a thread
                from power_loader.adapters.base import ChatResponse
                import asyncio

                # Get the main event loop
                main_loop = self.loader.loop

                # Schedule the send operation on the main event loop
                future = asyncio.run_coroutine_threadsafe(
                    adapter.send(ChatResponse(
                        channel_id=resolved_channel_id,
                        content=content,
                        chunks=True,  # Enable auto-chunking
                        attachments=resolved_attachments
                    )),
                    main_loop
                )

                # Wait for completion (with timeout)
                future.result(timeout=30)

                attachment_info = f" with {len(resolved_attachments)} attachment(s)" if resolved_attachments else ""
                logger.info(f"MCP tool sent message to {channel_id}{attachment_info}")
                return {"sent": True, "timestamp": time.time(), "attachments": len(resolved_attachments) if resolved_attachments else 0}

            except Exception as e:
                logger.error(f"MCP send_message error: {e}")
                return {"error": str(e), "sent": False}

        @self.mcp.tool
        async def list_active_channels() -> List[Dict]:
            """Get all configured channels and their current state.

            Returns:
                List of channel info including recent activity
            """
            channels = []
            for full_id, config_path in self.loader.alias_manager.aliases.items():
                platform, channel_id = full_id.split(':', 1)

                # Get process state
                process_key = config_path
                process_state = "idle"
                if process_key in self.loader.process_pool.processes:
                    process_state = "active"

                channels.append({
                    "channel_id": full_id,
                    "alias": config_path,
                    "platform": platform,
                    "process_state": process_state
                })

            return channels

        @self.mcp.tool
        async def get_channel_info(channel_id: str) -> Dict:
            """Get detailed information about a specific channel.

            Args:
                channel_id: Channel to query (alias or platform:id)

            Returns:
                Channel metadata and state
            """
            try:
                platform, resolved_channel_id = self.loader.alias_manager.resolve_channel_id(channel_id)

                # Get adapter info
                adapter = self.loader.get_adapter_for_platform(platform)
                if adapter:
                    adapter_info = await adapter.get_channel_info(resolved_channel_id)
                else:
                    adapter_info = {"error": "No adapter found"}

                # Get config path
                config_path = self.loader.alias_manager.aliases.get(f"{platform}:{resolved_channel_id}")

                return {
                    "channel_id": f"{platform}:{resolved_channel_id}",
                    "alias": config_path,
                    "platform": platform,
                    "adapter_info": adapter_info
                }

            except Exception as e:
                return {"error": str(e)}

        @self.mcp.tool
        async def get_process_health() -> Dict:
            """Check health of all Claude processes.

            Returns:
                Process pool statistics
            """
            total = len(self.loader.process_pool.processes)
            # Could add more metrics here: memory, CPU, etc.

            return {
                "total_processes": total,
                "active_channels": list(self.loader.process_pool.processes.keys())
            }

    def start(self, port: int = 3000):
        """Start MCP server in background thread

        Args:
            port: Port to listen on (default: 3000)
        """
        def run_server():
            logger.info(f"Starting Power Loader MCP server on port {port}")
            try:
                self.mcp.run(transport="sse", port=port, host="127.0.0.1")
            except Exception as e:
                logger.critical(f"MCP server crashed: {e}", exc_info=True)
                # Let it propagate to crash Power Loader
                raise

        self.server_thread = threading.Thread(target=run_server, daemon=True)
        self.server_thread.start()
        logger.info("MCP server thread started")

        # Give it a moment to bind
        time.sleep(0.5)
