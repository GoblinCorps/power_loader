"""Base classes for chat platform adapters"""

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Optional, List, AsyncIterator


@dataclass
class ChatMessage:
    """Universal message format from any chat platform"""
    channel_id: str
    user_id: str
    user_name: str
    content: str
    timestamp: float
    attachments: Optional[List[str]] = None
    reply_to: Optional[str] = None
    recent_conversation: Optional[List[dict]] = None  # [{user_name, content, timestamp}]
    # Processed attachments: [{type, transcription?, local_path?, error?}]
    processed_attachments: Optional[List[dict]] = None
    # Slash command (e.g., "stop", "clear") - if set, content is ignored
    command: Optional[str] = None
    # Overheard message metadata (for trio bot loop prevention)
    is_overheard: bool = False  # True when receiving bot wasn't mentioned
    sequential_goblin_count: int = 0  # Number of consecutive goblin messages


@dataclass
class ChatResponse:
    """Response to send to chat platform"""
    channel_id: str
    content: str
    reply_to: Optional[str] = None
    chunks: bool = False  # Auto-chunk long messages for platform limits
    attachments: Optional[List[str]] = None  # List of file paths to attach


class ChatAdapter(ABC):
    """Abstract base class for chat platform adapters"""

    @abstractmethod
    async def initialize(self) -> None:
        """Connect to chat platform and prepare for listening"""
        pass

    @abstractmethod
    async def listen(self) -> AsyncIterator[ChatMessage]:
        """Stream incoming messages from the platform

        Yields:
            ChatMessage objects as they arrive
        """
        pass

    @abstractmethod
    async def send(self, response: ChatResponse) -> None:
        """Send response to channel

        Args:
            response: Message to send
        """
        pass

    @abstractmethod
    async def set_typing(self, channel_id: str, typing: bool) -> None:
        """Show/hide typing indicator

        Args:
            channel_id: Channel to set typing in
            typing: True to show, False to hide
        """
        pass

    @abstractmethod
    async def get_channel_info(self, channel_id: str) -> dict:
        """Get metadata about a channel

        Args:
            channel_id: Channel to query

        Returns:
            Dict with channel metadata
        """
        pass

    @property
    @abstractmethod
    def platform_name(self) -> str:
        """Platform identifier (e.g., 'discord', 'matrix', 'irc')"""
        pass
