# Claude Code Power Loader

*"I can drive that loader. I have a Class-2 rating."* - Ripley

Multi-platform chat bot framework that provides persistent, low-latency access to Claude Code across Discord, Matrix, IRC, Telegram, and other chat systems.

## Features

- **Persistent Processes**: PTY-based process management eliminates 2.5s startup overhead
- **Multi-Platform**: Pluggable adapter system for Discord, Matrix, IRC, Telegram, and more
- **Per-Channel Configuration**: Each channel gets its own working directory, MCP servers, tools, and persona
- **Internal MCP Server**: Exposes chat state to Claude for cross-channel awareness
- **Zero Installation**: Hooks injected via `--settings`, no global config modifications
- **Fail-Fast**: Crash and restart cleanly via systemd

## Quick Start

```bash
# Install dependencies
pip install -e .

# Copy example configs
cp config/channel_aliases.yaml.example config/channel_aliases.yaml
cp config/power_loader.yaml.example config/power_loader.yaml

# Edit configs with your credentials and channels
nano config/channel_aliases.yaml
nano config/power_loader.yaml

# Run
power-loader
```

## Configuration

### Channel Whitelist

```yaml
# config/channel_aliases.yaml
channels:
  discord:1234567890: discord/dev-backend
  discord:9876543210: discord/support
```

Only channels listed here will be processed.

### Config Hierarchy

```
config/
├── mcp_config.json              # Global: power-loader MCP server
├── settings.json                # Global defaults
├── discord/
│   ├── mcp_config.json         # Add servers for all Discord
│   ├── settings.json           # Discord persona
│   └── dev-backend/            # Channel-specific
│       ├── mcp_config.json     # Channel-specific MCP servers
│       └── settings.json       # Dev assistant prompt, tools
```

**MCP Config**: Most specific file wins (no merging)
**Settings**: Deep merge from global → platform → channel

### Example settings.json

```json
{
  "system_prompt": "You are a helpful assistant...",
  "allowed_tools": [
    "Read",
    "Write",
    "Edit",
    "Task",
    "mcp__power_loader__send_message",
    "mcp__power_loader__list_active_channels"
  ],
  "model": "sonnet"
}
```

## Architecture

```
Chat Platforms → Adapters → Power Loader Core
                              ↓
                    ┌─────────┴─────────┐
                    │                   │
              MCP Server          PTY Process Pool
              (port 3000)         (persistent Claude)
                    │                   │
                    └─────────┬─────────┘
                              ↓
                        Hook Events
                      (inotify watcher)
```

## Systemd Service

```bash
sudo cp powerloader.service.example /etc/systemd/system/powerloader.service
sudo systemctl enable powerloader
sudo systemctl start powerloader
```

## License

MIT
