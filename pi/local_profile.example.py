"""Local-only Pi Test server profile (copy to `pi/local_profile.py`, which is gitignored).

Never put production Discord guild or channel IDs here.
"""

from pi.profiles import MacrionTarget, PakGuildProfile

# Local test PAK server(s)
PAK_TEST_GUILDS: tuple[PakGuildProfile, ...] = (
    PakGuildProfile(
        guild_id=123456789012345678,
        clan_tag="#2LCUU9YYU",
        clan_name="The Originals",
    ),
)

# Optional local test Macrion Jr destination(s) (leave empty to keep Macrion Jr disabled locally)
MACRION_TEST_TARGETS: tuple[MacrionTarget, ...] = ()
