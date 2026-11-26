"""Independent, bounded access to the Bing route used by DSH Desktop."""

import asyncio
import json

import httpx


BING_URL = "https://edge.microsoft.com/translate/translatetext"
SERVICE_NAME = "Bing 翻译（Microsoft Edge）"
MAX_TEXT_UNITS = 2000
MAX_PARTS = 32
MAX_RESPONSE_BYTES = 64 * 1024
MAX_CONCURRENT = 8


class TranslationError(Exception):
    """A service failure safe to display without the original text."""


def validate_parts(texts: list[str]) -> bool:
    try:
        return (
            0 < len(texts) <= MAX_PARTS
            and all(text.strip() for text in texts)
            and sum(len(text.encode("utf-16-le")) // 2 for text in texts) <= MAX_TEXT_UNITS
        )
    except UnicodeEncodeError:
        return False


class BingTranslator:
    async def __call__(self, texts: list[str]) -> list[str]:
        try:
            async with asyncio.timeout(10), httpx.AsyncClient(follow_redirects=False) as client:
                async with client.stream(
                    "POST", BING_URL,
                    params={"to": "zh-Hans", "isEnterpriseClient": "false"},
                    json=texts,
                ) as response:
                    response.raise_for_status()
                    body = bytearray()
                    async for chunk in response.aiter_bytes(chunk_size=8192):
                        body.extend(chunk)
                        if len(body) > MAX_RESPONSE_BYTES:
                            raise TranslationError("翻译响应过长，请重试。")
                rows = json.loads(body)
            if not isinstance(rows, list) or len(rows) != len(texts):
                raise ValueError("unexpected translation count")
            result = []
            for row in rows:
                translated = row["translations"][0]
                if (
                    translated.get("to") != "zh-Hans"
                    or not isinstance(translated["text"], str)
                    or not translated["text"].strip()
                ):
                    raise ValueError("unexpected translation result")
                result.append(translated["text"])
            return result
        except (httpx.TimeoutException, TimeoutError):
            raise TranslationError("Bing 翻译超时，请重试。") from None
        except (httpx.HTTPError, ValueError, TypeError, IndexError, KeyError, AttributeError):
            raise TranslationError("Bing 翻译暂时不可用，请重试。") from None
