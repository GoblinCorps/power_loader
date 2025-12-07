"""PTY-based persistent Claude Code process"""

import asyncio
import json
import logging
import os
import pty
import time
from pathlib import Path
from subprocess import DEVNULL
from typing import Optional

from power_loader.adapters.base import ChatMessage
from power_loader.config import ChannelConfig

logger = logging.getLogger(__name__)


def format_message_for_claude(message: ChatMessage) -> str:
    """Format chat message as XML for Claude's stdin

    Args:
        message: ChatMessage to format

    Returns:
        XML string with proper escaping
    """
    # Escape body content for bash/newline handling
    body_escaped = message.content.replace('\\', '\\\\').replace('\n', '\\\n')

    return (
        f"<incoming-message>"
        f"<channel>{message.channel_id}</channel>"
        f"<from>{message.user_name}</from>"
        f"<body>{body_escaped}</body>"
        f"</incoming-message>\n"
    )


class PTYClaudeProcess:
    """Persistent Claude Code process using PTY for low-latency communication"""

    def __init__(self, config_path: str, config: ChannelConfig, power_loader_root: Path):
        """Initialize PTY process

        Args:
            config_path: Config path (e.g., "discord/dev-backend")
            config: Resolved configuration for this channel
            power_loader_root: Root directory of Power Loader installation
        """
        self.config_path = config_path
        self.config = config
        self.power_loader_root = power_loader_root
        self.session_id: Optional[str] = None
        self.master_fd: Optional[int] = None
        self.process: Optional[asyncio.subprocess.Process] = None
        self.last_used = time.time()

        # Try to load existing session
        self._load_session()

    def _load_session(self):
        """Load existing session ID from filesystem"""
        session_file = Path.home() / ".power_loader" / "sessions" / f"{self.config_path}.session"
        if session_file.exists():
            try:
                self.session_id = session_file.read_text().strip()
                logger.info(f"Loaded existing session for {self.config_path}: {self.session_id}")
            except Exception as e:
                logger.warning(f"Failed to load session for {self.config_path}: {e}")

    async def start(self):
        """Start Claude process with PTY"""
        logger.info(f"Starting Claude process for {self.config_path}")

        # Create PTY
        self.master_fd, slave_fd = pty.openpty()

        # Build hooks config (injected via --settings)
        hooks_config = {
            "hooks": {
                "SessionStart": [{
                    "hooks": [{
                        "type": "command",
                        "command": str(self.power_loader_root / "hooks" / "session_start.py")
                    }]
                }],
                "UserPromptSubmit": [{
                    "hooks": [{
                        "type": "command",
                        "command": str(self.power_loader_root / "hooks" / "hook_event.py")
                    }]
                }],
                "Stop": [{
                    "hooks": [{
                        "type": "command",
                        "command": str(self.power_loader_root / "hooks" / "hook_event.py")
                    }]
                }]
            }
        }

        # Build command
        cmd = [
            "claude",
            "--settings", json.dumps(hooks_config),
        ]

        # Try to resume if we have a session
        if self.session_id:
            cmd.extend(["--resume", self.session_id])

        # Add MCP config if available
        if self.config.mcp_config_path:
            cmd.extend(["--mcp-config", str(self.config.mcp_config_path)])

        # Add settings from config
        if "system_prompt" in self.config.settings:
            cmd.extend(["--append-system-prompt", self.config.settings["system_prompt"]])

        if "allowed_tools" in self.config.settings:
            tools = ",".join(self.config.settings["allowed_tools"])
            cmd.extend(["--allowedTools", tools])

        if "model" in self.config.settings:
            cmd.extend(["--model", self.config.settings["model"]])

        # Set up environment with config path for hooks
        env = os.environ.copy()
        env['POWER_LOADER_CONFIG_PATH'] = self.config_path

        # Start process
        self.process = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=slave_fd,
            stdout=DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(self.config.working_dir),
            env=env
        )

        # Close slave side (process has it)
        os.close(slave_fd)

        # If resuming, watch stderr for failure
        if self.session_id:
            try:
                stderr_line = await asyncio.wait_for(
                    self.process.stderr.readline(),
                    timeout=5.0
                )
                stderr_text = stderr_line.decode()

                if "session not found" in stderr_text or "expired" in stderr_text:
                    logger.info(f"Session {self.session_id} expired, restarting fresh")
                    self.process.kill()
                    await self.process.wait()
                    self.session_id = None
                    await self._start_fresh()
                    return

            except asyncio.TimeoutError:
                # No error = resume succeeded
                logger.info(f"Successfully resumed session {self.session_id}")

        # If fresh start, wait for SessionStart hook to write session ID
        if not self.session_id:
            await self._wait_for_session_id()

        # Start background task to read and log stderr
        asyncio.create_task(self._read_stderr())

        logger.info(f"Claude process started for {self.config_path} (session: {self.session_id})")

    async def _start_fresh(self):
        """Start fresh process without --resume"""
        logger.info(f"Starting fresh Claude process for {self.config_path}")

        # Same as start() but without --resume
        self.master_fd, slave_fd = pty.openpty()

        hooks_config = {
            "hooks": {
                "SessionStart": [{
                    "hooks": [{
                        "type": "command",
                        "command": str(self.power_loader_root / "hooks" / "session_start.py")
                    }]
                }],
                "UserPromptSubmit": [{
                    "hooks": [{
                        "type": "command",
                        "command": str(self.power_loader_root / "hooks" / "hook_event.py")
                    }]
                }],
                "Stop": [{
                    "hooks": [{
                        "type": "command",
                        "command": str(self.power_loader_root / "hooks" / "hook_event.py")
                    }]
                }]
            }
        }

        cmd = ["claude", "--settings", json.dumps(hooks_config)]

        if self.config.mcp_config_path:
            cmd.extend(["--mcp-config", str(self.config.mcp_config_path)])

        if "system_prompt" in self.config.settings:
            cmd.extend(["--append-system-prompt", self.config.settings["system_prompt"]])

        if "allowed_tools" in self.config.settings:
            tools = ",".join(self.config.settings["allowed_tools"])
            cmd.extend(["--allowedTools", tools])

        if "model" in self.config.settings:
            cmd.extend(["--model", self.config.settings["model"]])

        # Set up environment with config path for hooks
        env = os.environ.copy()
        env['POWER_LOADER_CONFIG_PATH'] = self.config_path

        self.process = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=slave_fd,
            stdout=DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(self.config.working_dir),
            env=env
        )

        os.close(slave_fd)

        # Wait for session ID
        await self._wait_for_session_id()

        # Start background task to read and log stderr
        asyncio.create_task(self._read_stderr())

    async def _wait_for_session_id(self):
        """Wait for SessionStart hook to write session file"""
        session_file = Path.home() / ".power_loader" / "sessions" / f"{self.config_path}.session"

        for _ in range(50):  # Wait up to 5 seconds
            await asyncio.sleep(0.1)
            if session_file.exists():
                self.session_id = session_file.read_text().strip()
                logger.info(f"Captured new session for {self.config_path}: {self.session_id}")
                return

        raise RuntimeError(f"Failed to capture session_id from SessionStart hook for {self.config_path}")

    async def _read_stderr(self):
        """Continuously read and log stderr from Claude process"""
        try:
            while True:
                line = await self.process.stderr.readline()
                if not line:
                    # EOF - process exited
                    logger.warning(f"Claude process stderr closed for {self.config_path}")
                    break

                line_str = line.decode().strip()
                if line_str:
                    logger.info(f"Claude stderr [{self.config_path}]: {line_str}")
        except Exception as e:
            logger.error(f"Error reading Claude stderr for {self.config_path}: {e}")

    async def send_message(self, message: ChatMessage):
        """Write message to Claude's PTY stdin

        Args:
            message: ChatMessage to send to Claude
        """
        try:
            formatted = format_message_for_claude(message)
            os.write(self.master_fd, formatted.encode())
            self.last_used = time.time()
            logger.debug(f"Sent message to Claude PTY for {self.config_path}")

        except Exception as e:
            logger.error(f"Failed to write to PTY for {self.config_path}: {e}")
            raise

    def kill(self):
        """Kill the Claude process"""
        if self.process:
            try:
                self.process.kill()
            except:
                pass

        if self.master_fd:
            try:
                os.close(self.master_fd)
            except:
                pass
