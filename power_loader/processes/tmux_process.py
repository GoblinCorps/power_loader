"""Claude Code process management using tmux sessions"""

import asyncio
import json
import logging
import os
import shlex
import time
from pathlib import Path
from power_loader.adapters.base import ChatMessage

logger = logging.getLogger(__name__)


def format_message_for_claude(message: ChatMessage) -> str:
    """Format chat message as XML for Claude's stdin

    Args:
        message: ChatMessage to format

    Returns:
        XML string with proper escaping
    """
    # Escape body content for bash/newline handling
    body_escaped = message.content.replace('\\', '\\\\').replace('\n', '\\n')

    parts = [
        f"<incoming-message>",
        f"<channel>{message.channel_id}</channel>",
        f"<from>{message.user_name}</from>",
        f"<body>{body_escaped}</body>",
    ]

    # Add interjection guidelines for overheard messages (loop prevention)
    if message.is_overheard:
        if message.sequential_goblin_count >= 3:
            parts.append(f"<interjection_guidelines>LOOP RISK: {message.sequential_goblin_count} sequential goblin messages. Do not respond unless contributing task work.</interjection_guidelines>")
        else:
            parts.append("<interjection_guidelines>You are overhearing. Only interject per guidelines.</interjection_guidelines>")

    # Include recent conversation history if available
    if message.recent_conversation:
        parts.append("<recent_conversation>")
        for msg in message.recent_conversation:
            msg_content = msg['content'].replace('\\', '\\\\').replace('\n', '\\n')
            parts.append(f"<message><from>{msg['user_name']}</from><body>{msg_content}</body></message>")
        parts.append("</recent_conversation>")

    # Include processed attachments
    if message.processed_attachments:
        parts.append("<attachments>")
        for att in message.processed_attachments:
            att_type = att.get('type', 'other')
            filename = att.get('filename', 'unknown')

            if att_type == 'audio' and att.get('transcription'):
                # Include audio transcription
                transcription = att['transcription'].replace('\\', '\\\\').replace('\n', '\\n')
                parts.append(f"<audio_transcription filename=\"{filename}\">{transcription}</audio_transcription>")
            elif att_type == 'image' and att.get('local_path'):
                # Reference image file for Claude to read
                # Using @ prefix tells Claude Code to read the image
                parts.append(f"<image filename=\"{filename}\">@{att['local_path']}</image>")
            elif att_type == 'document' and att.get('local_path'):
                # Reference document file for Claude to read
                # Claude can read .txt, .md, .pdf natively
                parts.append(f"<document filename=\"{filename}\">@{att['local_path']}</document>")
            elif att.get('error'):
                parts.append(f"<attachment_error filename=\"{filename}\">{att['error']}</attachment_error>")
        parts.append("</attachments>")

    parts.append("</incoming-message>")

    return "".join(parts)


class TmuxClaudeProcess:
    """Manages a Claude Code instance in a tmux session"""

    def __init__(self, config_path: str, config, power_loader_root: Path, tmux_prefix: str = "claude-", instance_name: str = "default"):
        """Initialize tmux Claude process

        Args:
            config_path: Unique identifier for this channel (e.g., "discord/botdev-general")
            config: ChannelConfig with working_dir, mcp_config_path, settings
            power_loader_root: Path to Power Loader root directory
            tmux_prefix: Prefix for tmux session names (default: "claude-")
            instance_name: Name of this instance (for multi-instance deployments)
        """
        self.config_path = config_path
        self.config = config
        self.power_loader_root = power_loader_root
        self.tmux_prefix = tmux_prefix
        self.instance_name = instance_name
        self.session_id = None
        self.last_used = time.time()

        # Lock to prevent concurrent message sending to the same tmux session
        self._send_lock = asyncio.Lock()

        # Create tmux session name from config_path (sanitize)
        # Replace slashes with dashes, add configured prefix
        self.session_name = f"{tmux_prefix}{config_path.replace('/', '-')}"

        # Load existing session if available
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

    def _has_existing_transcripts(self) -> bool:
        """Check if there are existing Claude transcripts for this working directory

        Returns:
            True if transcripts exist (should use --continue)
        """
        # Claude stores transcripts at ~/.claude/projects/<encoded-path>/
        # The path is encoded by:
        # 1. Taking the absolute path
        # 2. Replacing '/' with '-'
        # 3. Replacing '_' with '-' (Claude normalizes underscores to hyphens)
        encoded_path = str(self.config.working_dir).replace('/', '-').replace('_', '-')
        projects_dir = Path.home() / ".claude" / "projects" / encoded_path

        if not projects_dir.exists():
            logger.debug(f"No projects dir found at {projects_dir}")
            return False

        # Check for any .jsonl transcript files (excluding empty and agent transcripts)
        transcripts = [
            t for t in projects_dir.glob("*.jsonl")
            if t.stat().st_size > 0 and not t.name.startswith("agent-")
        ]
        if transcripts:
            logger.info(f"Found {len(transcripts)} existing transcript(s) for {self.config_path}")
            return True
        return False

    async def start(self):
        """Start Claude in a tmux session"""
        logger.info(f"Starting Claude in tmux session: {self.session_name}")

        # Check if tmux session already exists
        check_result = await asyncio.create_subprocess_exec(
            "tmux", "has-session", "-t", self.session_name,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL
        )
        await check_result.wait()

        if check_result.returncode == 0:
            # Session exists - try to resume
            if self.session_id:
                logger.info(f"Tmux session {self.session_name} exists, using existing session {self.session_id}")
                return
            else:
                # Session exists but we don't have the session ID - kill and restart
                logger.warning(f"Tmux session {self.session_name} exists without session ID, restarting")
                await self._kill_tmux_session()

        # Start fresh tmux session
        await self._start_fresh()

    async def _start_fresh(self):
        """Start Claude process in tmux (fresh or resuming previous session)"""
        should_continue = self._has_existing_transcripts()
        logger.info(f"Starting Claude in tmux session: {self.session_name} (continue={should_continue})")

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

        # Build Claude command
        cmd_parts = [
            "claude",
            "--settings", json.dumps(hooks_config),
        ]

        # Resume previous session if transcripts exist
        if should_continue:
            cmd_parts.append("--continue")

        # Add MCP config if available
        if self.config.mcp_config_path:
            cmd_parts.extend(["--mcp-config", str(self.config.mcp_config_path)])

        # Add settings from config
        if "system_prompt" in self.config.settings:
            cmd_parts.extend(["--append-system-prompt", self.config.settings["system_prompt"]])

        if "allowed_tools" in self.config.settings:
            tools = ",".join(self.config.settings["allowed_tools"])
            cmd_parts.extend(["--allowedTools", tools])

        if "model" in self.config.settings:
            cmd_parts.extend(["--model", self.config.settings["model"]])

        # Build properly quoted shell command
        claude_cmd = " ".join(shlex.quote(str(part)) for part in cmd_parts)

        # Set up environment variables in the tmux session
        env_vars = [
            f"export POWER_LOADER_CONFIG_PATH={shlex.quote(self.config_path)}",
            f"export POWER_LOADER_INSTANCE={shlex.quote(self.instance_name)}"
        ]

        # Handle enable_thinking setting -> MAX_THINKING_TOKENS environment variable
        if "enable_thinking" in self.config.settings:
            if self.config.settings["enable_thinking"]:
                env_vars.append("export MAX_THINKING_TOKENS=10240")
            else:
                env_vars.append("export MAX_THINKING_TOKENS=0")
        # If enable_thinking is not set, don't set MAX_THINKING_TOKENS at all

        env_setup = " && ".join(env_vars)

        # Create tmux session with Claude
        # Use 'bash -c' to set environment and run Claude
        full_cmd = f"{env_setup} && cd {shlex.quote(str(self.config.working_dir))} && {claude_cmd}"

        logger.info(f"Executing tmux command: {full_cmd}")

        proc = await asyncio.create_subprocess_exec(
            "tmux", "new-session", "-d", "-s", self.session_name,
            "bash", "-c", full_cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE
        )
        stdout, stderr = await proc.communicate()

        if proc.returncode != 0:
            error_msg = stderr.decode() if stderr else "Unknown error"
            raise RuntimeError(f"Failed to create tmux session {self.session_name}: {error_msg}")

        logger.info(f"Created tmux session {self.session_name}")

        # Wait for SessionStart hook to write session ID
        await self._wait_for_session_id()

        # Give Claude time to fully initialize and be ready for input
        # This startup delay is unavoidable, but tmux lets us skip it for subsequent messages
        logger.info(f"Waiting for Claude to initialize in {self.session_name}...")
        await asyncio.sleep(2.5)

        logger.info(f"Claude started in tmux session {self.session_name} (session: {self.session_id})")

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

    async def send_message(self, message: ChatMessage):
        """Send message to Claude via tmux send-keys

        Args:
            message: ChatMessage to send to Claude
        """
        # Acquire lock to ensure sequential message sending
        async with self._send_lock:
            try:
                formatted = format_message_for_claude(message)

                # Send message to tmux session
                # Use literal mode to avoid interpretation of special characters
                proc = await asyncio.create_subprocess_exec(
                    "tmux", "send-keys", "-t", self.session_name, "-l", formatted,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE
                )
                stdout, stderr = await proc.communicate()

                if proc.returncode != 0:
                    error_msg = stderr.decode() if stderr else "Unknown error"
                    raise RuntimeError(f"Failed to send keys to tmux session {self.session_name}: {error_msg}")

                # Delay to prevent Claude from interpreting rapid input as pasted text
                await asyncio.sleep(0.5)

                # Send Enter key separately
                proc = await asyncio.create_subprocess_exec(
                    "tmux", "send-keys", "-t", self.session_name, "Enter",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE
                )
                await proc.communicate()

                self.last_used = time.time()
                logger.debug(f"Sent message to Claude tmux session {self.session_name}")

            except Exception as e:
                logger.error(f"Error sending message to Claude in tmux: {e}")
                raise

    async def _kill_tmux_session(self):
        """Kill the tmux session"""
        proc = await asyncio.create_subprocess_exec(
            "tmux", "kill-session", "-t", self.session_name,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL
        )
        await proc.wait()
        logger.info(f"Killed tmux session {self.session_name}")

    async def send_escape(self):
        """Send ESC key to interrupt Claude (for /stop command)"""
        async with self._send_lock:
            try:
                proc = await asyncio.create_subprocess_exec(
                    "tmux", "send-keys", "-t", self.session_name, "Escape",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE
                )
                stdout, stderr = await proc.communicate()

                if proc.returncode != 0:
                    error_msg = stderr.decode() if stderr else "Unknown error"
                    raise RuntimeError(f"Failed to send ESC to tmux session {self.session_name}: {error_msg}")

                self.last_used = time.time()
                logger.info(f"Sent ESC to Claude tmux session {self.session_name}")

            except Exception as e:
                logger.error(f"Error sending ESC to Claude in tmux: {e}")
                raise

    async def send_raw_command(self, command: str):
        """Send a raw command to Claude without XML wrapping (for /clear, etc.)

        Args:
            command: The command to send (e.g., "/clear")
        """
        async with self._send_lock:
            try:
                # Send command text (literal mode)
                proc = await asyncio.create_subprocess_exec(
                    "tmux", "send-keys", "-t", self.session_name, "-l", command,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE
                )
                stdout, stderr = await proc.communicate()

                if proc.returncode != 0:
                    error_msg = stderr.decode() if stderr else "Unknown error"
                    raise RuntimeError(f"Failed to send command to tmux session {self.session_name}: {error_msg}")

                # Delay to prevent paste detection
                await asyncio.sleep(0.5)

                # Send Enter key separately
                proc = await asyncio.create_subprocess_exec(
                    "tmux", "send-keys", "-t", self.session_name, "Enter",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE
                )
                await proc.communicate()

                self.last_used = time.time()
                logger.info(f"Sent raw command '{command}' to Claude tmux session {self.session_name}")

            except Exception as e:
                logger.error(f"Error sending raw command to Claude in tmux: {e}")
                raise

    async def kill(self):
        """Kill Claude process and clean up"""
        logger.info(f"Killing Claude in tmux session {self.session_name}")
        await self._kill_tmux_session()
