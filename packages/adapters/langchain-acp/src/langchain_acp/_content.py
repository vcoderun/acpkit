from __future__ import annotations as _annotations

from typing import Any

from acp.schema import (
    AudioContentBlock,
    ContentToolCallContent,
    ImageContentBlock,
    TextContentBlock,
)


def project_media_content(value: Any) -> list[ContentToolCallContent] | None:
    """Preserve embedded LangChain media blocks without fetching external resources."""
    if not isinstance(value, list):
        return None
    content: list[ContentToolCallContent] = []
    has_media = False
    for block in value:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        text = block.get("text")
        if kind == "text" and isinstance(text, str):
            content.append(ContentToolCallContent(content=TextContentBlock(text=text)))
            continue
        data = block.get("base64")
        mime_type = block.get("mime_type")
        if kind == "image_url":
            image_url = block.get("image_url")
            url = image_url.get("url") if isinstance(image_url, dict) else image_url
            if isinstance(url, str) and url.startswith("data:"):
                header, separator, payload = url.partition(",")
                if separator and header.endswith(";base64"):
                    mime_type = header[5:-7]
                    data = payload
        if not isinstance(data, str) or not isinstance(mime_type, str):
            continue
        if kind in {"image", "image_url"} and mime_type.startswith("image/"):
            content.append(
                ContentToolCallContent(content=ImageContentBlock(data=data, mime_type=mime_type))
            )
            has_media = True
        elif kind == "audio" and mime_type.startswith("audio/"):
            content.append(
                ContentToolCallContent(content=AudioContentBlock(data=data, mime_type=mime_type))
            )
            has_media = True
    return content if has_media else None
