"""Attachment processing for Discord messages - audio transcription and image handling"""

import asyncio
import aiohttp
import logging
import os
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, List
from datetime import datetime

logger = logging.getLogger(__name__)

# Audio file extensions supported by whisper
AUDIO_EXTENSIONS = {'.mp3', '.wav', '.ogg', '.m4a', '.flac', '.aac', '.webm', '.opus'}

# Image file extensions
IMAGE_EXTENSIONS = {'.png', '.jpg', '.jpeg', '.gif', '.webp', '.bmp'}

# Document file extensions (Claude can read these natively)
DOCUMENT_EXTENSIONS = {'.txt', '.md', '.pdf'}


@dataclass
class ProcessedAttachment:
    """Result of processing an attachment"""
    original_url: str
    filename: str
    attachment_type: str  # 'audio', 'image', 'document', 'other'
    # For audio: transcription text
    transcription: Optional[str] = None
    # For images/documents: local file path
    local_path: Optional[str] = None
    # Error message if processing failed
    error: Optional[str] = None


class AttachmentProcessor:
    """Processes Discord attachments - downloads and handles audio/images"""

    def __init__(self, attachments_dir: Optional[Path] = None):
        """Initialize attachment processor

        Args:
            attachments_dir: Directory to save attachments. Defaults to ~/.power_loader/attachments/
        """
        if attachments_dir is None:
            attachments_dir = Path.home() / ".power_loader" / "attachments"
        self.attachments_dir = attachments_dir
        self.attachments_dir.mkdir(parents=True, exist_ok=True)

    def _get_extension(self, filename: str) -> str:
        """Get lowercase file extension from filename"""
        return Path(filename).suffix.lower()

    def _get_attachment_type(self, filename: str) -> str:
        """Determine attachment type from filename"""
        ext = self._get_extension(filename)
        if ext in AUDIO_EXTENSIONS:
            return 'audio'
        elif ext in IMAGE_EXTENSIONS:
            return 'image'
        elif ext in DOCUMENT_EXTENSIONS:
            return 'document'
        return 'other'

    async def _download_file(self, url: str, dest_path: Path) -> bool:
        """Download a file from URL to local path

        Args:
            url: URL to download from
            dest_path: Local path to save to

        Returns:
            True if successful, False otherwise
        """
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(url) as response:
                    if response.status != 200:
                        logger.error(f"Failed to download {url}: HTTP {response.status}")
                        return False

                    content = await response.read()
                    dest_path.write_bytes(content)
                    logger.debug(f"Downloaded {url} to {dest_path}")
                    return True
        except Exception as e:
            logger.error(f"Error downloading {url}: {e}")
            return False

    async def _transcribe_audio(self, audio_path: Path) -> Optional[str]:
        """Transcribe audio file using openai-whisper

        Args:
            audio_path: Path to audio file

        Returns:
            Transcription text, or None if failed
        """
        try:
            # Run whisper CLI (openai-whisper)
            # Syntax: whisper <audio> --output_dir <dir> --output_format txt --language en
            # Specifying --language en skips language detection (~30% faster)
            logger.info(f"Transcribing audio: {audio_path}")
            result = await asyncio.create_subprocess_exec(
                "whisper",
                str(audio_path),
                "--output_dir", str(audio_path.parent),
                "--output_format", "txt",
                "--language", "en",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )
            stdout, stderr = await result.communicate()

            if result.returncode != 0:
                logger.error(f"Whisper transcription failed: {stderr.decode()}")
                return None

            # Whisper outputs to <filename_without_ext>.txt
            txt_path = audio_path.with_suffix('.txt')
            if txt_path.exists():
                transcription = txt_path.read_text().strip()
                # Clean up the txt file
                txt_path.unlink()
                logger.info(f"Transcribed audio: {len(transcription)} chars")
                return transcription
            else:
                logger.error(f"Transcription file not found: {txt_path}")
                return None

        except FileNotFoundError:
            logger.error("whisper not found. Install with: pip install openai-whisper")
            return None
        except Exception as e:
            logger.error(f"Error transcribing audio: {e}")
            return None

    async def process_attachment(self, url: str, filename: str) -> ProcessedAttachment:
        """Process a single attachment

        Args:
            url: URL of the attachment
            filename: Original filename

        Returns:
            ProcessedAttachment with results
        """
        attachment_type = self._get_attachment_type(filename)

        result = ProcessedAttachment(
            original_url=url,
            filename=filename,
            attachment_type=attachment_type
        )

        if attachment_type == 'other':
            # Don't process other file types
            return result

        # Generate unique filename with timestamp
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        safe_filename = f"{timestamp}_{filename}"
        local_path = self.attachments_dir / safe_filename

        # Download the file
        if not await self._download_file(url, local_path):
            result.error = "Failed to download attachment"
            return result

        if attachment_type == 'audio':
            # Transcribe audio
            transcription = await self._transcribe_audio(local_path)
            if transcription:
                result.transcription = transcription
            else:
                result.error = "Transcription failed"
            # Clean up audio file after transcription
            try:
                local_path.unlink()
            except:
                pass

        elif attachment_type == 'image':
            # Keep the image file and provide path
            result.local_path = str(local_path)
            logger.info(f"Saved image to {local_path}")

        elif attachment_type == 'document':
            # Keep the document file and provide path (Claude can read .txt, .md, .pdf natively)
            result.local_path = str(local_path)
            logger.info(f"Saved document to {local_path}")

        return result

    async def process_attachments(self, attachment_urls: List[str], filenames: List[str]) -> List[ProcessedAttachment]:
        """Process multiple attachments

        Args:
            attachment_urls: List of attachment URLs
            filenames: List of corresponding filenames

        Returns:
            List of ProcessedAttachment results
        """
        if not attachment_urls:
            return []

        tasks = [
            self.process_attachment(url, filename)
            for url, filename in zip(attachment_urls, filenames)
        ]

        return await asyncio.gather(*tasks)
