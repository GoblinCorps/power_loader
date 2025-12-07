"""Discord chat adapter"""

import asyncio
import discord
import json
import logging
import re
import time
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import AsyncIterator, List, Dict, Optional, Tuple
from .base import ChatAdapter, ChatMessage, ChatResponse
from power_loader.attachments import AttachmentProcessor

logger = logging.getLogger(__name__)


@dataclass
class CachedMessage:
    """A cached message for conversation history"""
    user_name: str
    content: str
    timestamp: float
    message_id: str


class DiscordAdapter(ChatAdapter):
    """Discord platform adapter using discord.py"""

    def __init__(self, token_file: str, command_prefix: str = "@claude", trio_bot_ids: Dict[str, str] = None):
        """Initialize Discord adapter

        Args:
            token_file: Path to file containing Discord bot token
            command_prefix: Prefix to trigger bot (default: @claude, uses mentions)
            trio_bot_ids: Dict mapping bot user IDs to display names for the trio
                         (Frick, Frack, Contraption). Messages from these bots
                         bypass mention checks and always trigger processing.
        """
        self.token_file = Path(token_file)
        self.command_prefix = command_prefix
        self.trio_bot_ids = trio_bot_ids or {}
        self.client: Optional[discord.Client] = None
        self.message_queue: asyncio.Queue[ChatMessage] = asyncio.Queue()
        self._typing_tasks = {}  # Track typing indicator tasks
        # Message cache: channel_id -> list of CachedMessage (1hr rolling window)
        self._message_cache: Dict[str, List[CachedMessage]] = defaultdict(list)
        self._cache_max_age = 3600  # 1 hour in seconds
        # Attachment processor for audio transcription and image handling
        self._attachment_processor = AttachmentProcessor()
        # User directory: username -> user_id (for @username -> <@user_id> conversion)
        # Persisted to disk for cross-restart memory
        self._user_directory_file = Path.home() / ".power_loader" / "discord_users.json"
        self._user_directory: Dict[str, str] = self._load_user_directory()

    async def initialize(self) -> None:
        """Connect to Discord"""
        # Read token
        if not self.token_file.exists():
            raise FileNotFoundError(f"Discord token file not found: {self.token_file}")

        token = self.token_file.read_text().strip()

        # Setup intents
        intents = discord.Intents.default()
        intents.message_content = True
        intents.messages = True
        intents.guilds = True

        # Create client
        self.client = discord.Client(intents=intents)

        # Register event handlers
        @self.client.event
        async def on_ready():
            logger.info(f"Discord bot ready as {self.client.user}")

        @self.client.event
        async def on_message(message):
            channel_id = f"discord:{message.channel.id}"

            # Cache ALL messages (including own) for conversation history
            # This must happen before the early return so sequential goblin
            # counting includes our own messages
            self._cache_message(
                channel_id=channel_id,
                user_name=message.author.name,
                content=message.content,
                timestamp=message.created_at.timestamp(),
                message_id=str(message.id)
            )

            # Ignore bot's own messages (but we already cached it above)
            if message.author == self.client.user:
                return

            logger.debug(f"Received message: {message.content[:50]} from {message.author.name} in {message.channel}")

            # Register the message author in user directory
            self._register_user(message.author.name, str(message.author.id))

            # Also register any mentioned users
            for user in message.mentions:
                if user != self.client.user:
                    self._register_user(user.name, str(user.id))

            # Check if this is a DM channel (no mention required) or bot is mentioned
            is_dm = isinstance(message.channel, discord.DMChannel)
            is_mentioned = self.client.user in message.mentions

            # Trio bypass: messages from other trio bots always trigger processing
            # (they don't need to mention us - we always "listen" to each other)
            is_trio_message = str(message.author.id) in self.trio_bot_ids

            if not is_dm and not is_mentioned and not is_trio_message:
                logger.debug(f"Not mentioned in non-DM channel. Mentions: {message.mentions}")
                return

            if is_trio_message:
                logger.info(f"Trio message from {self.trio_bot_ids.get(str(message.author.id), message.author.name)}")
                # For trio messages, preserve ALL mentions (including self) as readable names
                # This lets bots distinguish "I'm being addressed" vs "I'm overhearing"
                content = self._transform_trio_mentions(message.content).strip()
            else:
                # For non-trio messages, remove self-mention then transform remaining trio mentions
                content = message.content.replace(f'<@{self.client.user.id}>', '').strip()
                content = self._transform_trio_mentions(content)

            # Detect slash commands (e.g., /stop, /clear)
            command = None
            known_commands = {'stop', 'clear'}
            if content.startswith('/'):
                cmd_parts = content[1:].split(maxsplit=1)
                if cmd_parts and cmd_parts[0].lower() in known_commands:
                    command = cmd_parts[0].lower()
                    logger.info(f"Detected slash command: /{command} from {message.author.name}")

            # Allow empty content if there are attachments, if it's a DM, or if it's a command
            has_attachments = bool(message.attachments)
            if not content and not has_attachments and not is_dm and not command:
                return

            if is_dm:
                logger.info(f"Processing DM from {message.author.name}")

            # Get recent conversation (excluding this message) and clear from cache
            recent_conversation = self._get_and_clear_recent_conversation(
                channel_id=channel_id,
                exclude_message_id=str(message.id)
            )

            # Collect attachments from this message and any replied-to message
            attachment_urls, attachment_filenames = await self._collect_attachments(message)

            # Process attachments (audio transcription, image download)
            processed_attachments = None
            if attachment_urls:
                processed = await self._attachment_processor.process_attachments(
                    attachment_urls, attachment_filenames
                )
                processed_attachments = [
                    {
                        "type": p.attachment_type,
                        "filename": p.filename,
                        "transcription": p.transcription,
                        "local_path": p.local_path,
                        "error": p.error
                    }
                    for p in processed
                ]

            # Compute overheard status for trio messages (loop prevention)
            is_overheard = False
            sequential_goblin_count = 0
            if is_trio_message:
                # Check if we (the receiving bot) were mentioned
                self_display_name = self.trio_bot_ids.get(str(self.client.user.id))
                if self_display_name and f'@{self_display_name}' not in content:
                    is_overheard = True

                # Count consecutive goblin messages from the end of recent_conversation
                trio_names = set(self.trio_bot_ids.values())
                if recent_conversation:
                    for msg in reversed(recent_conversation):
                        if msg['user_name'] in trio_names:
                            sequential_goblin_count += 1
                        else:
                            break
                # Add 1 for the current message (which is also from a goblin)
                sequential_goblin_count += 1

            # Create ChatMessage and queue it
            chat_msg = ChatMessage(
                channel_id=channel_id,
                user_id=str(message.author.id),
                user_name=message.author.name,
                content=content,
                timestamp=message.created_at.timestamp(),
                attachments=[att.url for att in message.attachments] if message.attachments else None,
                reply_to=str(message.id),
                recent_conversation=recent_conversation,
                processed_attachments=processed_attachments,
                command=command,
                is_overheard=is_overheard,
                sequential_goblin_count=sequential_goblin_count
            )

            await self.message_queue.put(chat_msg)
            logger.info(f"Queued message from {chat_msg.user_name} in channel {chat_msg.channel_id}")

        @self.client.event
        async def on_message_edit(before, after):
            """Handle message edits - check if mention was added"""
            # Skip if bot wasn't mentioned in the edit
            if self.client.user not in after.mentions:
                return

            # Skip if bot was already mentioned before the edit
            if self.client.user in before.mentions:
                return

            channel_id = f"discord:{after.channel.id}"
            logger.debug(f"Mention added via edit: {after.content[:50]} from {after.author.name}")

            # Remove self-mention from content
            content = after.content.replace(f'<@{self.client.user.id}>', '').strip()

            # Transform other trio bot mentions to readable names
            content = self._transform_trio_mentions(content)

            if not content:
                return

            # Get recent conversation (excluding this message) and clear from cache
            recent_conversation = self._get_and_clear_recent_conversation(
                channel_id=channel_id,
                exclude_message_id=str(after.id)
            )

            # Create ChatMessage and queue it
            chat_msg = ChatMessage(
                channel_id=channel_id,
                user_id=str(after.author.id),
                user_name=after.author.name,
                content=content,
                timestamp=after.edited_at.timestamp() if after.edited_at else after.created_at.timestamp(),
                attachments=[att.url for att in after.attachments] if after.attachments else None,
                reply_to=str(after.id),
                recent_conversation=recent_conversation
            )

            await self.message_queue.put(chat_msg)
            logger.info(f"Queued edited message from {chat_msg.user_name} in channel {chat_msg.channel_id}")

        # Start client in background
        asyncio.create_task(self.client.start(token))

        # Wait for ready
        await asyncio.sleep(2)
        logger.info("Discord adapter initialized")

    async def listen(self) -> AsyncIterator[ChatMessage]:
        """Stream incoming messages"""
        while True:
            message = await self.message_queue.get()
            yield message

    async def send(self, response: ChatResponse) -> None:
        """Send message to Discord channel"""
        try:
            channel = await self.client.fetch_channel(int(response.channel_id))

            # Convert @username mentions to <@user_id> format
            content = self._convert_mentions(response.content)

            # Prepare attachments if any
            files = []
            if response.attachments:
                for file_path in response.attachments:
                    path = Path(file_path)
                    if path.exists():
                        files.append(discord.File(path))
                        logger.debug(f"Attaching file: {path}")
                    else:
                        logger.warning(f"Attachment file not found: {file_path}")

            # Handle chunking for Discord's 2000 char limit
            if response.chunks and len(content) > 2000:
                chunks = [content[i:i+1900] for i in range(0, len(content), 1900)]
                for i, chunk in enumerate(chunks):
                    # Attach files only to the last chunk
                    if i == len(chunks) - 1 and files:
                        await channel.send(chunk, files=files)
                    else:
                        await channel.send(chunk)
            else:
                # Truncate if needed
                content = content[:2000] if len(content) > 2000 else content
                if files:
                    await channel.send(content, files=files)
                else:
                    await channel.send(content)

            logger.info(f"Sent message to Discord channel {response.channel_id}" +
                       (f" with {len(files)} attachment(s)" if files else ""))

        except Exception as e:
            logger.error(f"Failed to send message to Discord channel {response.channel_id}: {e}")
            raise

    async def set_typing(self, channel_id: str, typing: bool) -> None:
        """Show/hide typing indicator"""
        if typing:
            try:
                channel = await self.client.fetch_channel(int(channel_id))

                # Cancel any existing typing task
                if channel_id in self._typing_tasks:
                    self._typing_tasks[channel_id].cancel()

                # Start typing (Discord typing lasts ~10s, so refresh periodically)
                # Use the HTTP client directly to send typing indicator
                async def keep_typing():
                    try:
                        while True:
                            try:
                                # Send typing indicator via HTTP client
                                await self.client.http.send_typing(channel.id)
                                logger.debug(f"Triggered typing for channel {channel_id}")
                            except Exception as e:
                                logger.error(f"Error triggering typing for channel {channel_id}: {e}")
                                # Don't break the loop on transient errors
                            await asyncio.sleep(8)
                    except asyncio.CancelledError:
                        logger.debug(f"Typing task cancelled for channel {channel_id}")

                task = asyncio.create_task(keep_typing())
                self._typing_tasks[channel_id] = task
                logger.debug(f"Started typing task for channel {channel_id}")

            except Exception as e:
                logger.warning(f"Failed to start typing indicator in channel {channel_id}: {e}")
        else:
            # Stop typing - cancel the task
            if channel_id in self._typing_tasks:
                self._typing_tasks[channel_id].cancel()
                del self._typing_tasks[channel_id]
                logger.debug(f"Stopped typing for channel {channel_id}")

    async def get_channel_info(self, channel_id: str) -> dict:
        """Get Discord channel metadata"""
        try:
            channel = await self.client.fetch_channel(int(channel_id))
            return {
                "name": channel.name if hasattr(channel, 'name') else "DM",
                "type": str(channel.type),
                "guild": channel.guild.name if hasattr(channel, 'guild') and channel.guild else None
            }
        except Exception as e:
            logger.error(f"Failed to get info for channel {channel_id}: {e}")
            return {"error": str(e)}

    @property
    def platform_name(self) -> str:
        return "discord"

    def _cache_message(self, channel_id: str, user_name: str, content: str, timestamp: float, message_id: str):
        """Cache a message for conversation history

        Args:
            channel_id: Channel identifier (e.g., "discord:123456")
            user_name: Name of message author
            content: Message content
            timestamp: Unix timestamp
            message_id: Discord message ID
        """
        # Prune old messages first
        self._prune_cache(channel_id)

        # Add new message
        self._message_cache[channel_id].append(CachedMessage(
            user_name=user_name,
            content=content,
            timestamp=timestamp,
            message_id=message_id
        ))

    def _prune_cache(self, channel_id: str):
        """Remove messages older than max_age from cache"""
        now = time.time()
        cutoff = now - self._cache_max_age

        self._message_cache[channel_id] = [
            msg for msg in self._message_cache[channel_id]
            if msg.timestamp > cutoff
        ]

    def _get_and_clear_recent_conversation(self, channel_id: str, exclude_message_id: str) -> List[dict]:
        """Get recent conversation history and clear it from cache

        Args:
            channel_id: Channel to get conversation from
            exclude_message_id: Message ID to exclude (the current message)

        Returns:
            List of message dicts with user_name, content, timestamp
        """
        # Prune old messages first
        self._prune_cache(channel_id)

        # Get messages excluding the current one (the message with the mention)
        messages = [
            msg for msg in self._message_cache[channel_id]
            if msg.message_id != exclude_message_id
        ]

        # ALWAYS clear the cache - this prevents the mention message from
        # being included in subsequent flushes
        self._message_cache[channel_id] = []

        if not messages:
            return []

        # Convert to dict format for transmission
        result = [
            {
                "user_name": msg.user_name,
                "content": msg.content,
                "timestamp": msg.timestamp
            }
            for msg in messages
        ]

        logger.debug(f"Returning {len(result)} recent messages for {channel_id}")
        return result

    async def _collect_attachments(self, message) -> Tuple[List[str], List[str]]:
        """Collect attachments from message and any replied-to message

        Args:
            message: Discord message object

        Returns:
            Tuple of (attachment_urls, attachment_filenames)
        """
        urls = []
        filenames = []

        # Collect attachments from this message
        for att in message.attachments:
            urls.append(att.url)
            filenames.append(att.filename)

        # If this is a reply, check the referenced message for attachments
        if message.reference:
            try:
                referenced = await message.channel.fetch_message(message.reference.message_id)
                for att in referenced.attachments:
                    urls.append(att.url)
                    filenames.append(att.filename)
                    logger.debug(f"Found attachment in replied-to message: {att.filename}")
            except Exception as e:
                logger.warning(f"Failed to fetch referenced message: {e}")

        return urls, filenames

    def _register_user(self, username: str, user_id: str):
        """Register a user in the directory for @username -> <@user_id> conversion

        Args:
            username: Discord username (display name)
            user_id: Discord user ID
        """
        changed = False
        if username not in self._user_directory:
            self._user_directory[username] = user_id
            logger.debug(f"Registered user: @{username} -> {user_id}")
            changed = True
        elif self._user_directory[username] != user_id:
            # Username changed or collision - update to latest
            self._user_directory[username] = user_id
            logger.debug(f"Updated user: @{username} -> {user_id}")
            changed = True

        # Persist to disk if changed
        if changed:
            self._save_user_directory()

    def _load_user_directory(self) -> Dict[str, str]:
        """Load user directory from disk

        Returns:
            Dict mapping username -> user_id
        """
        if not self._user_directory_file.exists():
            logger.debug("No user directory file found, starting fresh")
            return {}

        try:
            data = json.loads(self._user_directory_file.read_text())
            logger.info(f"Loaded {len(data)} users from {self._user_directory_file}")
            return data
        except Exception as e:
            logger.warning(f"Failed to load user directory: {e}")
            return {}

    def _save_user_directory(self):
        """Save user directory to disk"""
        try:
            # Ensure directory exists
            self._user_directory_file.parent.mkdir(parents=True, exist_ok=True)

            # Write atomically via temp file
            temp_file = self._user_directory_file.with_suffix('.tmp')
            temp_file.write_text(json.dumps(self._user_directory, indent=2))
            temp_file.replace(self._user_directory_file)

            logger.debug(f"Saved {len(self._user_directory)} users to {self._user_directory_file}")
        except Exception as e:
            logger.warning(f"Failed to save user directory: {e}")

    def _convert_mentions(self, content: str) -> str:
        """Convert @username mentions to Discord <@user_id> format

        Args:
            content: Message content with potential @username mentions

        Returns:
            Content with @username converted to <@user_id>
        """
        # Match @username patterns (alphanumeric, underscores, periods)
        # Avoid matching existing Discord mentions like <@123456>
        pattern = r'(?<![<])@(\w+(?:\.\w+)*)'

        def replace_mention(match):
            username = match.group(1)
            if username in self._user_directory:
                user_id = self._user_directory[username]
                logger.debug(f"Converting @{username} to <@{user_id}>")
                return f"<@{user_id}>"
            # Unknown username - leave as-is
            return match.group(0)

        return re.sub(pattern, replace_mention, content)

    def _transform_trio_mentions(self, content: str) -> str:
        """Transform trio bot mentions from <@user_id> to @display_name format

        This preserves context about which trio member was mentioned, helping bots
        understand whether to respond directly or as an interjection.

        Args:
            content: Message content with potential <@user_id> mentions

        Returns:
            Content with trio bot mentions converted to @display_name format
        """
        for bot_id, display_name in self.trio_bot_ids.items():
            content = content.replace(f'<@{bot_id}>', f'@{display_name}')
        return content
