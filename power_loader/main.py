"""Main entry point for Power Loader"""

import asyncio
import logging
import sys
import yaml
from pathlib import Path

from power_loader.core import ClaudeCodePowerLoader
from power_loader.config import ChannelAliasManager, ConfigResolver
from power_loader.adapters.discord import DiscordAdapter

# Setup logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)


def load_config(config_file: Path) -> dict:
    """Load main configuration file"""
    if not config_file.exists():
        logger.error(f"Config file not found: {config_file}")
        logger.error("Please copy config/power_loader.yaml.example to config/power_loader.yaml")
        sys.exit(1)

    try:
        return yaml.safe_load(config_file.read_text())
    except Exception as e:
        logger.error(f"Failed to load config: {e}")
        sys.exit(1)


async def main():
    """Main entry point"""
    # Determine Power Loader root (project directory)
    power_loader_root = Path(__file__).parent.parent.resolve()
    logger.info(f"Power Loader root: {power_loader_root}")

    # Load configurations - check CWD first, then package root
    cwd_config = Path.cwd() / "config"
    if (cwd_config / "power_loader.yaml").exists():
        config_root = cwd_config
        logger.info(f"Using config from CWD: {config_root}")
    else:
        config_root = power_loader_root / "config"
        logger.info(f"Using config from package: {config_root}")

    config = load_config(config_root / "power_loader.yaml")

    # Initialize channel alias manager
    aliases_file = config_root / "channel_aliases.yaml"
    alias_manager = ChannelAliasManager(aliases_file)
    logger.info(f"Loaded {len(alias_manager.aliases)} channel aliases")

    if not alias_manager.aliases:
        logger.warning("No channels configured! Add channels to config/channel_aliases.yaml")

    # Initialize config resolver
    config_resolver = ConfigResolver(config_root)

    # Initialize adapters based on config
    adapters = []

    # Discord adapter
    if config.get('adapters', {}).get('discord', {}).get('enabled', False):
        discord_config = config['adapters']['discord']
        token_file = Path(discord_config['token_file']).expanduser()

        try:
            discord_adapter = DiscordAdapter(
                token_file=str(token_file),
                command_prefix=discord_config.get('command_prefix', '@claude'),
                trio_bot_ids=discord_config.get('trio_bot_ids', {})
            )
            adapters.append(discord_adapter)
            trio_count = len(discord_config.get('trio_bot_ids', {}))
            logger.info(f"Discord adapter enabled (trio_bot_ids: {trio_count})")
        except Exception as e:
            logger.error(f"Failed to initialize Discord adapter: {e}")

    if not adapters:
        logger.error("No adapters enabled! Check config/power_loader.yaml")
        sys.exit(1)

    # Get instance configuration (for multi-instance deployments)
    instance_config = config.get('instance', {})
    instance_name = instance_config.get('name', 'default')
    tmux_prefix = instance_config.get('tmux_prefix', 'claude-')
    mcp_port = instance_config.get('mcp_port', 3000)

    logger.info(f"Instance: {instance_name} (tmux_prefix={tmux_prefix}, mcp_port={mcp_port})")

    # Create Power Loader instance
    loader = ClaudeCodePowerLoader(
        adapters=adapters,
        alias_manager=alias_manager,
        config_resolver=config_resolver,
        power_loader_root=power_loader_root,
        idle_timeout=config.get('processes', {}).get('idle_timeout_seconds', 3600),
        tmux_prefix=tmux_prefix,
        mcp_port=mcp_port,
        instance_name=instance_name
    )

    # Run it!
    await loader.run()


def entry_point():
    """Console script entry point"""
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Shutting down...")
    except Exception as e:
        logger.critical(f"Fatal error: {e}", exc_info=True)
        sys.exit(1)


if __name__ == "__main__":
    entry_point()
