"""Hermes model provider profile for the local OpenCode free-model proxy."""
from providers import register_provider
from providers.base import ProviderProfile


class OpenCodeFreeProfile(ProviderProfile):
    """Local loopback OpenAI-compatible endpoint backed by opencode_free_proxy."""


opencode_free = OpenCodeFreeProfile(
    name="opencode-free",
    aliases=("ocfree", "opencode-free-local"),
    env_vars=("OPENCODE_FREE_API_KEY",),
    base_url="http://127.0.0.1:18789/v1",
    default_aux_model="deepseek-v4.1-flash-free",
    supports_streaming=True,
)

register_provider(opencode_free)
