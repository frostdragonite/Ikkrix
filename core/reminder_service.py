"""
Core Reminder Service
A reusable service for managing reminders with flexible time units (days, hours, minutes).
Can be used by any panel in the bot.
"""
import asyncio
import json
import os
from datetime import datetime, timedelta, timezone
from typing import Dict, Optional, List
import aiohttp
import discord
from discord.ext import tasks, commands


# ========================================================================
# Time helpers
# ========================================================================
def utc_now() -> datetime:
    """Current time as a timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)


def parse_reminder_time(value: str) -> datetime:
    """
    Parse a stored reminder time into an aware datetime.

    New reminders are stored with a UTC offset. Older ones were stored as naive
    local time of the machine that created them; those are read as this host's
    local time, which is exactly how they were interpreted before.
    """
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.astimezone()  # naive -> assume host local time (legacy behaviour)
    return dt

# ========================================================================
# Cooldown Configuration - Days, Hours, Minutes
# ========================================================================
class CooldownConfig:
    # --------------------------------------------------------------------
    """
    Create a flexible cooldown configuration that supports days, hours, and minutes.
    
    Parameters
    ------------
    days: Optional[:class:`int`]
        Number of days
    hours: Optional[:class:`int`]
        Number of hours
    minutes: Optional[:class:`int`]
        Number of minutes

    Parameters
    ------------
    1 hour, 30 minutes
        cooldown = `CooldownConfig(hours=1, minutes=30)`
    36 days
        cooldown = `CooldownConfig(days=36)`
    2 days, 5 hours, 15 minutes
        cooldown = `CooldownConfig(days=2, hours=5, minutes=15)`
    """
    # ====================================================================
    def __init__(self, days: int = 0, hours: int = 0, minutes: int = 0):
        self.days = days
        self.hours = hours
        self.minutes = minutes
    # ====================================================================
    

    # ====================================================================
    def to_timedelta(self) -> timedelta:
        # ----------------------------------------------------------------
        """Convert to Python timedelta object"""
        # ----------------------------------------------------------------
        return timedelta(days=self.days, hours=self.hours, minutes=self.minutes)
    # ====================================================================
    

    # ====================================================================
    def total_seconds(self) -> float:
        # ----------------------------------------------------------------
        """Get total cooldown in seconds"""
        # ----------------------------------------------------------------
        return self.to_timedelta().total_seconds()
    # ====================================================================
    

    # ====================================================================
    def to_dict(self) -> dict:
        # ----------------------------------------------------------------
        """Convert to dictionary for JSON storage"""
        # ----------------------------------------------------------------
        return {
            "days": self.days,
            "hours": self.hours,
            "minutes": self.minutes
        }
    # ====================================================================


    # ====================================================================
    @classmethod
    def from_dict(cls, data: dict) -> 'CooldownConfig':
        # ----------------------------------------------------------------
        """Create from dictionary"""
        # ----------------------------------------------------------------
        return cls(
            days=data.get("days", 0),
            hours=data.get("hours", 0),
            minutes=data.get("minutes", 0)
        )
    # ====================================================================
    

    # ====================================================================
    def __str__(self) -> str:
        # ----------------------------------------------------------------
        """Human-readable string representation"""
        # ----------------------------------------------------------------
        parts = []
        if self.days > 0:
            parts.append(f"{self.days} day{'s' if self.days != 1 else ''}")
        if self.hours > 0:
            parts.append(f"{self.hours} hour{'s' if self.hours != 1 else ''}")
        if self.minutes > 0:
            parts.append(f"{self.minutes} minute{'s' if self.minutes != 1 else ''}")
        
        if not parts:
            return "0 minutes"
        
        if len(parts) == 1:
            return parts[0]
        elif len(parts) == 2:
            return f"{parts[0]} and {parts[1]}"
        else:
            return f"{', '.join(parts[:-1])}, and {parts[-1]}"
    # ====================================================================


# ========================================================================
# Reminder Service
# ========================================================================
class ReminderService:
    # --------------------------------------------------------------------
    """
    Initialize reminder service for a panel.
    
    Args:
        panel_name: Name of the panel (for logging/debugging)
        use_centralized_config: If True, use centralized panel_config.json. If False, use separate file.
    """
    # ====================================================================
    def __init__(self, panel_name: str, use_centralized_config: bool = True):
        self.panel_name = panel_name
        self.use_centralized_config = use_centralized_config
        
        if not use_centralized_config:
            # Legacy mode: use separate file
            self.reminders_file = f"{panel_name.lower().replace(' ', '_')}_reminders.json"
    # ====================================================================
    

    # ====================================================================
    def load_reminders(self, panel_name_override: Optional[str] = None) -> Dict:
        # ----------------------------------------------------------------
        """Load reminders from storage. Use panel_name_override to read from another panel (e.g. Favorite → mob_bosses)."""
        # ----------------------------------------------------------------
        panel = panel_name_override if panel_name_override is not None else self.panel_name
        if self.use_centralized_config:
            from core.config_service import get_reminders
            return get_reminders(panel)
        else:
            # Legacy mode: load from separate file (override not used)
            if os.path.exists(self.reminders_file):
                try:
                    with open(self.reminders_file, 'r') as f:
                        return json.load(f)
                except (json.JSONDecodeError, IOError) as e:
                    print(f"Error loading reminders for {self.panel_name}: {e}")
                    return {}
            return {}
    # ====================================================================


    # ====================================================================
    def save_reminders(self, reminders: Dict, panel_name_override: Optional[str] = None):
        # ----------------------------------------------------------------
        """Save reminders to storage. Use panel_name_override to write to another panel (e.g. Favorite → mob_bosses)."""
        # ----------------------------------------------------------------
        panel = panel_name_override if panel_name_override is not None else self.panel_name
        if self.use_centralized_config:
            from core.config_service import save_reminders
            save_reminders(panel, reminders)
        else:
            # Legacy mode: save to separate file (override not used)
            try:
                with open(self.reminders_file, 'w') as f:
                    json.dump(reminders, f, indent=2)
            except IOError as e:
                print(f"Error saving reminders for {self.panel_name}: {e}")
    # ====================================================================

    
    # ====================================================================
    def create_reminder(
        self,
        user_id: int,
        item_key: str,
        item_emoji: str,
        reminder_item_name: str,
        cooldown: CooldownConfig,
        channel_id: int,
        username: str = None,
        cooldown_reduction_percent: int = 0,
        storage_panel_override: Optional[str] = None
    ) -> datetime:
        # ----------------------------------------------------------------
        """
        Create a new reminder.
        
        Parameters
        ------------
        user_id: :class:`int`
            Discord user ID
        item_key: :class:`str`
            Key for the item
        item_emoji: :class:`str`
            Emoji of the item, (e.g., 🐞)
        reminder_item_name: :class:`str`
            Name of the item (e.g., "Plastic", "Candy")
        cooldown: :class:`.CooldownConfig`
            CooldownConfig object
        channel_id: :class:`int`
            Channel ID where reminder should be sent
        username: Optional[:class:`str`]
            Optional username for logging
        cooldown_reduction_percent: Optional[:class:`int`]
            Cooldown reduction percentage (0-50). Defaults to 0.
            
        Returns
        ------------
        :class:`datetime`
            When the reminder will trigger
        """
        # ----------------------------------------------------------------
        reminders = self.load_reminders(panel_name_override=storage_panel_override)
        reminder_key = f"{user_id}:{item_key}"
        
        # Apply cooldown reduction if provided
        total_seconds = cooldown.to_timedelta().total_seconds()
        reduced_seconds = total_seconds * (1 - cooldown_reduction_percent / 100)
        reduced_timedelta = timedelta(seconds=reduced_seconds)
        
        reminder_time = utc_now() + reduced_timedelta

        reminders[reminder_key] = {
            "user_id": str(user_id),
            "username": username or str(user_id),
            "item_emoji": item_emoji,
            "reminder_item_name": reminder_item_name,
            "reminder_time": reminder_time.isoformat(),
            "channel_id": str(channel_id),
            "created_at": utc_now().isoformat(),
            "cooldown": cooldown.to_dict(),
            "cooldown_reduction_percent": cooldown_reduction_percent
        }
        
        self.save_reminders(reminders, panel_name_override=storage_panel_override)
        return reminder_time
    # ====================================================================
    
    
    # ====================================================================
    def _round_up_to_minute(self, dt: datetime) -> datetime:
        # ----------------------------------------------------------------
        """Round up datetime to the next minute"""
        # ----------------------------------------------------------------
        if dt.second > 0 or dt.microsecond > 0:
            # Round up to next minute
            return (dt + timedelta(minutes=1)).replace(second=0, microsecond=0)
        else:
            # Already at the top of a minute
            return dt
    # ====================================================================

    # ====================================================================
    def format_reminder_unix_time(self, reminder_time: datetime, type: str) -> str:
        # ----------------------------------------------------------------
        """Format reminder time for display as Discord timestamp"""
        # ----------------------------------------------------------------
        rounded_time = self._round_up_to_minute(reminder_time)
        unix_timestamp = int(rounded_time.timestamp())
        return f"<t:{unix_timestamp}:{type}>"
    # ====================================================================
    

    # ====================================================================
    def format_reminder_human_time(self, reminder_time: datetime) -> str:
        # ----------------------------------------------------------------
        """Format reminder time for display"""
        # ----------------------------------------------------------------
        rounded_time = self._round_up_to_minute(reminder_time).astimezone()  # host local time for logs
        return rounded_time.strftime("%B %d, %Y at %I:%M %p")
    # ====================================================================
    

    # ====================================================================
    def get_reminder_info(self, user_id: int, item_key: str, panel_name_override: Optional[str] = None) -> Optional[Dict]:
        # ----------------------------------------------------------------
        """Get existing reminder info if it exists. Use panel_name_override to check another panel (e.g. Favorite → mob_bosses)."""
        # ----------------------------------------------------------------
        reminders = self.load_reminders(panel_name_override=panel_name_override)
        reminder_key = f"{user_id}:{item_key}"
        return reminders.get(reminder_key)
    # ====================================================================


# ========================================================================
# Helper function to get role emoji
# ========================================================================
async def get_user_role_emoji(user: discord.User, guild: Optional[discord.Guild] = None) -> Optional[str]:
    """
    Get emoji based on user's highest role icon (if available).
    
    Args:
        user: Discord user
        guild: Guild to check roles in
    
    Returns:
        Role icon emoji string (custom emoji format) or None if no role icon found
    """
    # If user is a Member, we can check roles directly
    if isinstance(user, discord.Member) and user.guild:
        roles = [role for role in user.roles if role.name != "@everyone"]
        if roles:
            roles.sort(key=lambda r: r.position, reverse=True)
            for role in roles:
                # Check for Unicode emoji first (simplest)
                if role.unicode_emoji:
                    return role.unicode_emoji
                # Check for custom emoji icon
                if role.icon:
                    try:
                        # If it's a custom emoji, format it
                        if hasattr(role.icon, 'name') and hasattr(role.icon, 'id'):
                            return f"<:{role.icon.name}:{role.icon.id}>"
                    except Exception:
                        pass
    
    # If user is not a Member but we have guild, try to fetch member
    if guild and isinstance(user, discord.User):
        try:
            member = await guild.fetch_member(user.id)
            if member:
                return await get_user_role_emoji(member, guild)
        except Exception:
            pass
    
    return None
# ========================================================================


# ========================================================================
# Reminder Checker Background Task
# ========================================================================
class ReminderChecker(commands.Cog):
    # --------------------------------------------------------------------
    """Background task manager for checking and sending reminders"""
    # ====================================================================
    def __init__(self, bot: commands.Bot, check_interval: float = 1.0):
        self.bot = bot
        self.reminder_services: Dict[str, ReminderService] = {}
        self.reminder_check.change_interval(minutes=check_interval)
        self.reminder_check.start()
        # Track last minute processed for timer pings to avoid duplicates
        self._last_timer_minute: Optional[int] = None
    # ====================================================================
    

    # ====================================================================
    def register_service(self, panel_name: str, service: ReminderService):
        # ----------------------------------------------------------------
        """Register a reminder service to check"""
        # ----------------------------------------------------------------
        self.reminder_services[panel_name] = service
        print(f"Registered reminder service for {panel_name}")
    # ====================================================================
    
    
    # ====================================================================
    def cog_unload(self):
        # ----------------------------------------------------------------
        """Stop the reminder check task when cog is unloaded"""
        # ----------------------------------------------------------------
        self.reminder_check.cancel()
    # ====================================================================
    

    # ====================================================================
    @tasks.loop()
    async def reminder_check(self):
        # ----------------------------------------------------------------
        """Check for expired reminders and ping users"""
        # ----------------------------------------------------------------
        if not self.bot.is_ready():
            return

        # ------------------------ Timer pings (global) ------------------------
        try:
            from core.config_service import get_users_with_timer_flag, get_destination_channel_id

            current_time = datetime.now()
            minute = current_time.minute

            # Only process timers once per minute
            if self._last_timer_minute != minute:
                self._last_timer_minute = minute

                destination_id = get_destination_channel_id()
                if destination_id:
                    channel = self.bot.get_channel(destination_id)
                    if channel:
                        # Timer metadata
                        timers = {
                            "mondo_timer": {"emoji": "🐣", "name": "Mondo Timer"},
                            "puffshroom_timer": {"emoji": "<:sticker_puffshroom:1468791392816988293>", "name": "Puffshroom Timer"}
                        }
                        early_2_user_ids = set(get_users_with_timer_flag("remind_2min_early"))
                        early_1_user_ids = set(get_users_with_timer_flag("remind_1min_early")) - early_2_user_ids

                        # Mondo: :00 normal, :59 for "remind 1 min early", :58 for "remind 2 min early"
                        if minute == 0:
                            mondo_users = [
                                u for u in get_users_with_timer_flag("mondo_timer")
                                if u not in early_1_user_ids and u not in early_2_user_ids
                            ]
                            if mondo_users:
                                timer_info = timers["mondo_timer"]
                                mentions = " ".join([f"<@{user_id}>" for user_id in mondo_users])
                                unix_timestamp = int(current_time.timestamp())
                                await channel.send(
                                    f"🔔 <t:{unix_timestamp}:t> - {timer_info['emoji']} **{timer_info['name']}** timer is ready!\n"
                                    f"{mentions}"
                                )
                        if minute == 59:
                            mondo_users = [u for u in get_users_with_timer_flag("mondo_timer") if u in early_1_user_ids]
                            if mondo_users:
                                timer_info = timers["mondo_timer"]
                                mentions = " ".join([f"<@{user_id}>" for user_id in mondo_users])
                                unix_timestamp = int(current_time.timestamp())
                                await channel.send(
                                    f"🔔 <t:{unix_timestamp}:t> - {timer_info['emoji']} **{timer_info['name']}** (1 min early) timer is ready!\n"
                                    f"{mentions}"
                                )
                        if minute == 58:
                            mondo_users = [u for u in get_users_with_timer_flag("mondo_timer") if u in early_2_user_ids]
                            if mondo_users:
                                timer_info = timers["mondo_timer"]
                                mentions = " ".join([f"<@{user_id}>" for user_id in mondo_users])
                                unix_timestamp = int(current_time.timestamp())
                                await channel.send(
                                    f"🔔 <t:{unix_timestamp}:t> - {timer_info['emoji']} **{timer_info['name']}** (2 min early) timer is ready!\n"
                                    f"{mentions}"
                                )

                        # Puffshroom: :15/:45 normal, :14/:44 for "remind 1 min early", :13/:43 for "remind 2 min early"
                        if minute in (15, 45):
                            puff_users = [
                                u for u in get_users_with_timer_flag("puffshroom_timer")
                                if u not in early_1_user_ids and u not in early_2_user_ids
                            ]
                            if puff_users:
                                timer_info = timers["puffshroom_timer"]
                                mentions = " ".join([f"<@{user_id}>" for user_id in puff_users])
                                unix_timestamp = int(current_time.timestamp())
                                await channel.send(
                                    f"🔔 <t:{unix_timestamp}:t> - {timer_info['emoji']} **{timer_info['name']}** timer is ready!\n"
                                    f"{mentions}"
                                )
                        if minute in (14, 44):
                            puff_users = [u for u in get_users_with_timer_flag("puffshroom_timer") if u in early_1_user_ids]
                            if puff_users:
                                timer_info = timers["puffshroom_timer"]
                                mentions = " ".join([f"<@{user_id}>" for user_id in puff_users])
                                unix_timestamp = int(current_time.timestamp())
                                await channel.send(
                                    f"🔔 <t:{unix_timestamp}:t> - {timer_info['emoji']} **{timer_info['name']}** (1 min early) timer is ready!\n"
                                    f"{mentions}"
                                )
                        if minute in (13, 43):
                            puff_users = [u for u in get_users_with_timer_flag("puffshroom_timer") if u in early_2_user_ids]
                            if puff_users:
                                timer_info = timers["puffshroom_timer"]
                                mentions = " ".join([f"<@{user_id}>" for user_id in puff_users])
                                unix_timestamp = int(current_time.timestamp())
                                await channel.send(
                                    f"🔔 <t:{unix_timestamp}:t> - {timer_info['emoji']} **{timer_info['name']}** (2 min early) timer is ready!\n"
                                    f"{mentions}"
                                )

        except Exception as e:
            print(f"Error during timer check: {e}")

        for panel_name, service in self.reminder_services.items():
            try:
                await self._process_due_reminders(
                    panel_name,
                    load=service.load_reminders,
                    save=service.save_reminders,
                )
            except Exception as e:
                print(f"[{panel_name}] Error in reminder_check: {e}")

        # Legacy: process reminders still stored under favorite_panel (pre-fix, before we
        # started saving to the actual panel). Ensures old reminders still announce.
        await self._process_legacy_favorite_panel_reminders()
    # ====================================================================


    # ====================================================================
    async def _process_due_reminders(self, panel_label: str, load, save):
        # ----------------------------------------------------------------
        """
        Send every due reminder for one panel, then remove the ones that are done.

        Removal re-loads the panel's reminders after sending and only deletes entries
        that are unchanged, so reminders created/reset/cancelled by users while we were
        awaiting Discord are never overwritten.
        """
        # ----------------------------------------------------------------
        reminders = load()
        if not isinstance(reminders, dict):
            return

        current_time = utc_now()
        due = []
        for reminder_key, reminder_data in list(reminders.items()):
            if not isinstance(reminder_data, dict):
                continue
            try:
                reminder_time = parse_reminder_time(reminder_data["reminder_time"])
            except (KeyError, ValueError, TypeError):
                print(f"[{panel_label}] Dropping reminder {reminder_key} with invalid time")
                due.append((reminder_key, reminder_data, False))
                continue
            if current_time >= reminder_time:
                due.append((reminder_key, reminder_data, True))

        done = {}
        for reminder_key, reminder_data, valid in due:
            if not valid or await self._send_reminder(panel_label, reminder_key, reminder_data):
                done[reminder_key] = reminder_data

        if done:
            fresh = load()
            changed = False
            for reminder_key, original in done.items():
                if fresh.get(reminder_key) == original:
                    del fresh[reminder_key]
                    changed = True
            if changed:
                save(fresh)
    # ====================================================================


    # ====================================================================
    async def _send_reminder(self, panel_label: str, reminder_key: str, reminder_data: dict) -> bool:
        # ----------------------------------------------------------------
        """Send one reminder. Returns True if it is finished (sent, or can never be
        sent) and should be removed; False to keep it and retry next run."""
        # ----------------------------------------------------------------
        try:
            user_id = int(reminder_data["user_id"])
            channel_id = int(reminder_data["channel_id"])
        except (KeyError, ValueError, TypeError):
            print(f"[{panel_label}] Dropping malformed reminder {reminder_key}")
            return True
        item_emoji = reminder_data.get("item_emoji", "")
        item_name = reminder_data.get("reminder_item_name", "?")

        try:
            channel = self.bot.get_channel(channel_id)
            if channel is None:
                try:
                    channel = await self.bot.fetch_channel(channel_id)
                except Exception:
                    channel = None
            if channel is None:
                print(f"[{panel_label}] Could not get channel {channel_id} for reminder {reminder_key}; will retry next run")
                return False

            # Get role emoji if available
            role_emoji = None
            guild = getattr(channel, "guild", None)
            if guild:
                try:
                    member = guild.get_member(user_id) or await guild.fetch_member(user_id)
                    if member:
                        role_emoji = await get_user_role_emoji(member, guild)
                except Exception:
                    pass
            role_prefix = f"{role_emoji} " if role_emoji else ""

            await channel.send(
                f"🔔 {role_prefix}<@{user_id}> - {item_emoji} **{item_name}** cooldown is ready!\n"
                f"You can now use it again."
            )
            print(f"[{panel_label}] Reminder sent: {reminder_data.get('username', user_id)} - {item_name} ready")
            return True

        except (discord.Forbidden, discord.NotFound) as e:
            # Permanent: bot can't post there / channel gone. Retrying won't help.
            print(f"[{panel_label}] Dropping reminder {reminder_key}, cannot send: {e}")
            return True
        except (discord.HTTPException, aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
            # Transient: Discord outage, rate limit, network blip. Keep and retry.
            print(f"[{panel_label}] Temporary error sending reminder {reminder_key}, will retry: {e}")
            return False
        except Exception as e:
            print(f"[{panel_label}] Error sending reminder for {reminder_key}: {e}")
            return True
    # ====================================================================


    # ====================================================================
    async def _process_legacy_favorite_panel_reminders(self):
        # ----------------------------------------------------------------
        """
        Process reminders still stored under favorite_panel (legacy, from before
        the fix that saves to the actual panel). Ensures old reminders still fire.
        """
        # ----------------------------------------------------------------
        LEGACY_PANEL = "favorite_panel"
        # Skip if already processed by the registered service
        if LEGACY_PANEL in self.reminder_services:
            return

        try:
            from core.config_service import get_reminders, save_reminders
            await self._process_due_reminders(
                LEGACY_PANEL,
                load=lambda: get_reminders(LEGACY_PANEL),
                save=lambda reminders: save_reminders(LEGACY_PANEL, reminders),
            )
        except Exception as e:
            print(f"[{LEGACY_PANEL}] Error in legacy reminder check: {e}")

    # ====================================================================
    @reminder_check.before_loop
    async def before_reminder_check(self):
        # ----------------------------------------------------------------
        """Wait until bot is ready, then run once immediately for already-expired reminders"""
        # ----------------------------------------------------------------
        await self.bot.wait_until_ready()
        await self.reminder_check()
    # ====================================================================


# ========================================================================
def get_reminder_checker(bot: commands.Bot) -> ReminderChecker:
    # --------------------------------------------------------------------
    """Get or create the global reminder checker instance"""
    # --------------------------------------------------------------------
    global reminder_checker
    if reminder_checker is None:
        reminder_checker = ReminderChecker(bot)
    return reminder_checker
# ========================================================================


# Global reminder checker instance (will be initialized in bot.py)
reminder_checker: Optional[ReminderChecker] = None