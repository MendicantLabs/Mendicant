"""Provider and theme configuration catalogs.

Legacy JSON credential, preference, and session stores were removed in
Milestone 0. Runtime API keys and model settings belong in SQLite
``llm_profiles`` (managed via SQL or environment profiles), never in JSON
side-stores read at startup.
"""

from .catalog import PROVIDER_BY_ID, PROVIDERS, THEMES, ProviderSpec

__all__ = [
    "PROVIDERS",
    "PROVIDER_BY_ID",
    "THEMES",
    "ProviderSpec",
]
