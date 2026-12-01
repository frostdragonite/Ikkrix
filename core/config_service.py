"""
Centralized Configuration Service
Manages all panel configurations in a single panel_config.json file.
On Railway/hosting: set DATA_DIR to a persistent volume path (e.g. /data)
so the config survives redeploys.
"""
import json
import os
import shutil
from datetime import datetime
from typing import Optional, Dict, Any

_CONFIG_DIR = os.environ.get("DATA_DIR", ".")
CONFIG_FILE = os.path.join(_CONFIG_DIR, "panel_config.json")


class ConfigLoadError(RuntimeError):
    """panel_config.json exists but can't be read. Raised instead of returning an
    empty config, so the next save can't overwrite (wipe) the real data."""


def load_config() -> Dict[str, Any]:
    """Load the entire configuration file"""
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, 'r') as f:
                config = json.load(f)
        except (json.JSONDecodeError, IOError) as e:
            backup = f"{CONFIG_FILE}.corrupt-{datetime.now():%Y%m%d-%H%M%S}"
            try:
                shutil.copy2(CONFIG_FILE, backup)
            except OSError:
                backup = "(backup failed)"
            print(f"Error loading config: {e}. Copy saved to {backup}")
            raise ConfigLoadError(
                f"panel_config.json is unreadable ({e}); fix or restore it. Copy saved to {backup}"
            ) from e
        if not isinstance(config, dict):
            raise ConfigLoadError("panel_config.json does not contain a JSON object")
        return config
    return {
        "destination_channel_id": None,
        "panels": {},
        "reminders": {}
    }

def save_config(config: Dict[str, Any]):
    """Save the entire configuration file atomically (write temp file, then replace),
    so a crash mid-write can never leave a half-written panel_config.json."""
    tmp_path = f"{CONFIG_FILE}.tmp"
    try:
        if _CONFIG_DIR != ".":
            os.makedirs(_CONFIG_DIR, exist_ok=True)
        with open(tmp_path, 'w') as f:
            json.dump(config, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, CONFIG_FILE)
    except OSError as e:
        print(f"Error saving config: {e}")

def get_destination_channel_id() -> Optional[int]:
    """Get the destination channel ID"""
    config = load_config()
    return config.get("destination_channel_id")

def set_destination_channel_id(channel_id: int):
    """Set the destination channel ID"""
    config = load_config()
    config["destination_channel_id"] = channel_id
    save_config(config)

# Order and delay for panel restore on startup (avoids Discord API rate limits)
RESTORE_DELAY_SECONDS = 0.7
RESTORE_ORDER = [
    "planter_caustic", "planter_swirled", "planter_special", "mob_bosses",
    "periodic_timer", "station_memory", "station_base", "station_beesmas", "favorite_panel",
]

def get_restore_delay(panel_name: str) -> float:
    """Return seconds to wait before restoring this panel (staggered to avoid rate limits)."""
    try:
        idx = RESTORE_ORDER.index(panel_name)
        return idx * RESTORE_DELAY_SECONDS
    except ValueError:
        return 0.0

def get_panel_message(panel_name: str) -> Optional[Dict[str, Any]]:
    """Get panel message info for a specific panel"""
    config = load_config()
    panels = config.get("panels", {})
    return panels.get(panel_name)

def save_panel_message(panel_name: str, channel_id: int, message_id: int):
    """Save panel message info for a specific panel"""
    config = load_config()
    if "panels" not in config:
        config["panels"] = {}
    
    config["panels"][panel_name] = {
        "channel_id": channel_id,
        "message_id": message_id
    }
    save_config(config)

def clear_panel_message(panel_name: str):
    """Remove saved panel message (e.g. when the message was deleted)."""
    config = load_config()
    if config.get("panels", {}).pop(panel_name, None) is not None:
        save_config(config)

def get_reminders(panel_name: str) -> Dict[str, Any]:
    """Get reminders for a specific panel"""
    config = load_config()
    reminders = config.get("reminders", {})
    return reminders.get(panel_name, {})

def save_reminders(panel_name: str, reminders: Dict[str, Any]):
    """Save reminders for a specific panel"""
    config = load_config()
    if "reminders" not in config:
        config["reminders"] = {}
    
    config["reminders"][panel_name] = reminders
    save_config(config)

def get_user_cooldown_reduction(user_id: int, panel_name: str = None) -> int:
    """Get cooldown reduction percentage for a user for a specific panel (0-50)"""
    config = load_config()
    user_settings = config.get("user_settings", {})
    user_data = user_settings.get(str(user_id), {})
    
    if panel_name:
        # Panel-specific cooldown reduction
        panel_reductions = user_data.get("panel_cooldown_reductions", {})
        return panel_reductions.get(panel_name, 0)
    else:
        # Global fallback (for backwards compatibility)
        return user_data.get("cooldown_reduction", 0)

def set_user_cooldown_reduction(user_id: int, percentage: int, panel_name: str = None):
    """Set cooldown reduction percentage for a user for a specific panel (0-50)"""
    if not 0 <= percentage <= 50:
        raise ValueError("Cooldown reduction must be between 0 and 50")
    
    config = load_config()
    if "user_settings" not in config:
        config["user_settings"] = {}
    
    if str(user_id) not in config["user_settings"]:
        config["user_settings"][str(user_id)] = {}
    
    if panel_name:
        # Panel-specific cooldown reduction
        if "panel_cooldown_reductions" not in config["user_settings"][str(user_id)]:
            config["user_settings"][str(user_id)]["panel_cooldown_reductions"] = {}
        config["user_settings"][str(user_id)]["panel_cooldown_reductions"][panel_name] = percentage
    else:
        # Global cooldown reduction
        config["user_settings"][str(user_id)]["cooldown_reduction"] = percentage
    
    save_config(config)


def get_user_timer_flags(user_id: int) -> Dict[str, bool]:
    """Get all timer flags for a user (returns dict of timer_name -> bool)"""
    config = load_config()
    user_settings = config.get("user_settings", {})
    user_data = user_settings.get(str(user_id), {})
    return user_data.get("timers", {})


def is_user_timer_enabled(user_id: int, timer_name: str) -> bool:
    """Return True if the specified timer is enabled for the user"""
    timers = get_user_timer_flags(user_id)
    return bool(timers.get(timer_name, False))


def toggle_user_timer_flag(user_id: int, timer_name: str) -> bool:
    """Toggle a user's timer flag and return the new state (True=enabled)"""
    config = load_config()
    if "user_settings" not in config:
        config["user_settings"] = {}

    if str(user_id) not in config["user_settings"]:
        config["user_settings"][str(user_id)] = {}

    if "timers" not in config["user_settings"][str(user_id)]:
        config["user_settings"][str(user_id)]["timers"] = {}

    current = config["user_settings"][str(user_id)]["timers"].get(timer_name, False)
    new_state = not bool(current)
    config["user_settings"][str(user_id)]["timers"][timer_name] = new_state
    save_config(config)
    return new_state


def get_users_with_timer_flag(timer_name: str) -> list:
    """Return list of user IDs (ints) who have the timer flag enabled"""
    config = load_config()
    user_settings = config.get("user_settings", {})
    result = []
    for user_id_str, data in user_settings.items():
        timers = data.get("timers", {})
        if timers.get(timer_name):
            try:
                result.append(int(user_id_str))
            except ValueError:
                continue
    return result