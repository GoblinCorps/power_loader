"""Configuration management for Power Loader"""

import json
import yaml
import logging
from pathlib import Path
from typing import Dict, Optional
from dataclasses import dataclass

logger = logging.getLogger(__name__)


class ChannelNotFoundError(Exception):
    """Raised when a channel is not in the whitelist"""
    pass


@dataclass
class ChannelConfig:
    """Resolved configuration for a specific channel"""
    working_dir: Path
    mcp_config_path: Optional[Path]
    settings: Dict


class ChannelAliasManager:
    """Manages channel whitelist and alias resolution"""

    def __init__(self, aliases_file: Path):
        """Initialize alias manager

        Args:
            aliases_file: Path to channel_aliases.yaml
        """
        self.aliases_file = aliases_file
        self.aliases = self._load_aliases()
        self.warned_channels = set()

    def _load_aliases(self) -> Dict[str, str]:
        """Load channel → config path mappings"""
        if not self.aliases_file.exists():
            logger.warning(f"Channel aliases file not found: {self.aliases_file}")
            return {}

        try:
            data = yaml.safe_load(self.aliases_file.read_text())
            return data.get('channels', {})
        except Exception as e:
            logger.error(f"Failed to load channel aliases: {e}")
            return {}

    def get_config_path(self, platform: str, channel_id: str) -> Optional[str]:
        """Get config path for channel, or None if not allowed

        Args:
            platform: Platform name (e.g., 'discord')
            channel_id: Channel ID

        Returns:
            Config path string (e.g., 'discord/dev-backend') or None if not whitelisted
        """
        key = f"{platform}:{channel_id}"

        if key not in self.aliases:
            # Not in whitelist
            if key not in self.warned_channels:
                logger.warning(
                    f"Received message from unconfigured channel: {key}. "
                    f"Add to channel_aliases.yaml to enable. "
                    f"(This warning will only be shown once)"
                )
                self.warned_channels.add(key)
            return None

        # Return the aliased path
        return self.aliases[key]

    def is_channel_allowed(self, platform: str, channel_id: str) -> bool:
        """Check if channel is in whitelist"""
        return f"{platform}:{channel_id}" in self.aliases

    def resolve_channel_id(self, channel_ref: str) -> tuple[str, str]:
        """Resolve alias or platform:id to (platform, channel_id)

        Args:
            channel_ref: Either alias like "dev-backend" or "discord:1234567890"

        Returns:
            (platform, channel_id) tuple

        Raises:
            ChannelNotFoundError if not configured
        """
        # Check if it's an alias (matches any config path)
        for full_id, alias_path in self.aliases.items():
            if alias_path.endswith(channel_ref) or alias_path == channel_ref:
                platform, channel_id = full_id.split(':', 1)
                return platform, channel_id

        # Try as platform:id
        if ':' in channel_ref:
            platform, channel_id = channel_ref.split(':', 1)
            if f"{platform}:{channel_id}" in self.aliases:
                return platform, channel_id

        raise ChannelNotFoundError(f"Unknown channel: {channel_ref}")


class ConfigResolver:
    """Resolves hierarchical configuration for channels"""

    def __init__(self, config_root: Path):
        """Initialize config resolver

        Args:
            config_root: Root config directory (e.g., ~/.power_loader/config)
        """
        self.config_root = config_root
        self.config_root.mkdir(parents=True, exist_ok=True)

    def resolve_for_path(self, config_path: str) -> ChannelConfig:
        """Resolve configuration for a config path

        Args:
            config_path: Config path like "discord/dev-backend"

        Returns:
            ChannelConfig with merged settings and specific MCP config
        """
        # Split path into components
        parts = Path(config_path).parts

        # Build hierarchy: config/ → config/discord/ → config/discord/dev-backend/
        paths = [self.config_root]
        for i in range(len(parts)):
            paths.append(self.config_root / Path(*parts[:i+1]))

        # Settings: Deep merge from global → platform → channel
        settings = {}
        for path in paths:
            settings_file = path / "settings.json"
            if settings_file.exists():
                try:
                    layer = json.loads(settings_file.read_text())
                    settings.update(layer)  # dict.update() semantics
                    logger.debug(f"Merged settings from {settings_file}")
                except Exception as e:
                    logger.error(f"Failed to load settings from {settings_file}: {e}")

        # MCP Config: Most specific wins, no merging
        mcp_config_path = None
        for path in reversed(paths):  # Check most specific first
            mcp_file = path / "mcp_config.json"
            if mcp_file.exists():
                mcp_config_path = mcp_file
                logger.debug(f"Using MCP config: {mcp_file}")
                break

        # Working directory: Most specific config path
        working_dir = paths[-1]
        working_dir.mkdir(parents=True, exist_ok=True)

        # Load system_prompt_files and concatenate to system_prompt
        prompt_files = settings.get('system_prompt_files', [])
        if prompt_files:
            prompt_parts = []

            # Start with existing system_prompt if present
            if 'system_prompt' in settings:
                prompt_parts.append(settings['system_prompt'])

            # Load and append each file
            for file_path in prompt_files:
                # Resolve relative to config_root
                full_path = self.config_root / file_path
                if full_path.exists():
                    try:
                        content = full_path.read_text().strip()
                        prompt_parts.append(content)
                        logger.debug(f"Loaded system prompt file: {full_path}")
                    except Exception as e:
                        logger.error(f"Failed to load system prompt file {full_path}: {e}")
                else:
                    logger.warning(f"System prompt file not found: {full_path}")

            # Join with double newlines
            if prompt_parts:
                settings['system_prompt'] = '\n\n'.join(prompt_parts)

        return ChannelConfig(
            working_dir=working_dir,
            mcp_config_path=mcp_config_path,
            settings=settings
        )
