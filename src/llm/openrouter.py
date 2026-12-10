"""OpenRouter LLM client."""

import logging
from typing import List, Dict, Any, Optional

from openai import OpenAI, APIStatusError, APIConnectionError, APITimeoutError

logger = logging.getLogger(__name__)


class OpenRouterClient:
    """OpenRouter LLM client using OpenAI SDK."""

    def __init__(
        self,
        api_key: str,
        model: str = "anthropic/claude-3.5-sonnet",
        base_url: str = "https://openrouter.ai/api/v1",
        site_url: str = "https://github.com/chainringlabs/slacklistener",
        site_name: str = "slacklistener",
        timeout: Optional[int] = None,
    ):
        """
        Initialize OpenRouter client.

        Args:
            api_key: OpenRouter API key
            model: Model identifier (e.g., "anthropic/claude-3.5-sonnet")
            base_url: OpenRouter API base URL
            site_url: App URL for OpenRouter attribution (shown in rankings)
            site_name: App name for OpenRouter attribution (shown in console)
            timeout: API request timeout in seconds
        """
        self.model = model
        self.site_url = site_url
        self.site_name = site_name
        client_kwargs = {
            "api_key": api_key,
            "base_url": base_url,
        }
        if timeout is not None:
            client_kwargs["timeout"] = timeout
        self.client = OpenAI(**client_kwargs)
        logger.info(
            f"Initialized OpenRouter client with model: {model}, "
            f"base_url: {base_url}, site: {site_name}"
        )

    def generate_response(
        self,
        messages: List[Dict[str, Any]],
        system_prompt: Optional[str] = None,
        max_tokens: int = 1024,
        temperature: float = 0.7,
    ) -> Optional[str]:
        """
        Generate a response from the LLM.

        Args:
            messages: List of message dicts with "role" and "content"
            system_prompt: Optional system prompt
            max_tokens: Maximum tokens to generate
            temperature: Sampling temperature (0-1)

        Returns:
            Generated text response or None on error
        """
        try:
            # Prepare messages
            api_messages = []

            # Add system prompt if provided
            if system_prompt:
                api_messages.append({"role": "system", "content": system_prompt})

            # Add conversation messages
            api_messages.extend(messages)

            logger.debug(
                f"Sending request to OpenRouter with {len(api_messages)} messages"
            )

            # Prepare attribution headers
            extra_headers = {
                "HTTP-Referer": self.site_url,
                "X-Title": self.site_name,
            }

            # Call OpenRouter API
            response = self.client.chat.completions.create(
                model=self.model,
                messages=api_messages,
                max_tokens=max_tokens,
                temperature=temperature,
                extra_headers=extra_headers,
            )

            # Extract response text
            if response.choices and len(response.choices) > 0:
                content = response.choices[0].message.content
                logger.debug(
                    f"Received response: {len(content) if content else 0} characters"
                )
                return content
            else:
                logger.warning("No response choices returned from OpenRouter")
                return None

        except APIStatusError as e:
            # Handle specific HTTP status errors from OpenRouter
            if e.status_code == 402:
                logger.error(
                    "OpenRouter API Error: Insufficient credits. "
                    "Please add credits at https://openrouter.ai/settings/credits"
                )
            elif e.status_code == 401:
                logger.error(
                    "OpenRouter API Error: Authentication failed. "
                    "Please check your API key in the .env file"
                )
            elif e.status_code == 429:
                logger.error(
                    "OpenRouter API Error: Rate limit exceeded. "
                    "Please wait before making more requests"
                )
            elif e.status_code == 503:
                logger.error(
                    "OpenRouter API Error: Service temporarily unavailable. "
                    "Please try again later"
                )
            else:
                logger.error(
                    f"OpenRouter API Error (HTTP {e.status_code}): {e.message}"
                )
            return None

        # Before APIConnectionError: a timeout is a kind of connection error, and
        # the first clause that matches is the one that runs.
        except APITimeoutError as e:
            logger.error(
                "OpenRouter API Error: Request timed out. "
                "Please try again or increase the timeout setting"
            )
            return None

        except APIConnectionError as e:
            logger.error(
                "OpenRouter API Error: Failed to connect to OpenRouter. "
                "Please check your internet connection"
            )
            return None

        except Exception as e:
            logger.error(f"Unexpected error calling OpenRouter API: {e}", exc_info=True)
            return None
