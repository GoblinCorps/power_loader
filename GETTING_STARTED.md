# Getting Started with Claude Code Power Loader

## Installation

```bash
# Install in development mode
pip install -e .

# Or install dependencies directly
pip install discord.py fastmcp pyyaml inotify
```

## Configuration

### 1. Copy example configs

```bash
cd config/
cp channel_aliases.yaml.example channel_aliases.yaml
cp power_loader.yaml.example power_loader.yaml
cp mcp_config.json.example mcp_config.json
cp settings.json.example settings.json
```

### 2. Set up Discord bot

1. Create a Discord bot at https://discord.com/developers/applications
2. Enable "Message Content Intent" in Bot settings
3. Save bot token to a file:
   ```bash
   echo "your_token_here" > ~/.secrets/discord-apikey
   chmod 600 ~/.secrets/discord-apikey
   ```
4. Update `config/power_loader.yaml`:
   ```yaml
   adapters:
     discord:
       enabled: true
       token_file: ~/.secrets/discord-apikey
   ```

### 3. Configure channels

Edit `config/channel_aliases.yaml`:

```yaml
channels:
  discord:YOUR_CHANNEL_ID: discord/my-channel
```

To get channel ID: Right-click channel in Discord → Copy ID (Developer Mode must be enabled)

### 4. Create channel config directory

```bash
mkdir -p config/discord/my-channel
```

Optional: Create channel-specific configs in `config/discord/my-channel/`

## Running

### Development

```bash
python -m power_loader.main
```

### Production (systemd)

```bash
# Copy and edit service file
sudo cp powerloader.service.example /etc/systemd/system/powerloader.service
sudo nano /etc/systemd/system/powerloader.service

# Update User and WorkingDirectory paths

# Enable and start
sudo systemctl enable powerloader
sudo systemctl start powerloader

# Check status
sudo systemctl status powerloader

# View logs
sudo journalctl -u powerloader -f
```

## Testing

Send a message in your configured Discord channel that mentions the bot:

```
@YourBot hello!
```

The bot should:
1. Receive the message
2. Start a Claude process (first time only, ~2.5s)
3. Send a response back

Subsequent messages will be instant (PTY already running)!

## Directory Structure

After first run:

```
~/.power_loader/
├── config/              # Your configs (symlinked or copied here)
├── sessions/            # Session ID tracking
│   └── discord/
│       └── my-channel.session
└── hook_events.jsonl    # Hook event log
```

## Troubleshooting

**Bot not responding:**
- Check logs: `journalctl -u powerloader -f` or stdout if running directly
- Verify channel is in `channel_aliases.yaml`
- Ensure Discord token is correct
- Check bot has permission to read/send messages in channel

**Process startup slow:**
- First message per channel starts Claude (~2.5s) - this is normal
- Subsequent messages should be instant

**Session expired errors:**
- Sessions expire after 30 days - Power Loader automatically creates new ones

## Configuration Hierarchy

Configs are merged from global → platform → channel:

```
config/
├── mcp_config.json         # Used if no more specific file
├── settings.json           # Merged with everything below
├── discord/
│   ├── mcp_config.json    # Used for all Discord (overrides global)
│   ├── settings.json      # Merged for all Discord
│   └── my-channel/
│       ├── mcp_config.json  # Used only for this channel (most specific wins)
│       └── settings.json    # Merged last (highest priority)
```

**MCP Config**: Most specific file wins (no merging)
**Settings**: Deep merge (dict.update semantics)
