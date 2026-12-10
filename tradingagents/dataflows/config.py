import tradingagents.default_config as default_config
from pathlib import Path
from typing import Dict, Optional

from tradingagents.config.paths import Paths, resolve_paths

# Use default config but allow it to be overridden
_config: Optional[Dict] = None


def initialize_config():
    """Initialize the configuration with default values."""
    global _config
    if _config is None:
        _config = default_config.DEFAULT_CONFIG.copy()


def set_config(config: Dict):
    """Update the configuration with custom values."""
    global _config
    if _config is None:
        _config = default_config.DEFAULT_CONFIG.copy()
    _config.update(config)


def get_config() -> Dict:
    """Get the current configuration."""
    if _config is None:
        initialize_config()
    return _config.copy()


def get_paths() -> Paths:
    """Every path the application owns, with current config/env overrides."""
    return resolve_paths(get_config())


def get_results_dir() -> Path:
    """Current results directory (respects config/env overrides)."""
    return get_paths().results


def get_data_cache_dir() -> Path:
    """Current checkpoint/cache directory (respects config/env overrides)."""
    return get_paths().cache


# Initialize with default config
initialize_config()
