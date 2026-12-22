from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from typing import Any, Protocol

from pi.pak.coc_service import (
    CocConfigurationError,
    CocFetchError,
    CocPrivateWarLogError,
    LiveCurrentWar,
    LiveWarClan,
    LiveWarMember,
)
from pi.pak.fwastats import normalize_tag
from pi.profiles import PakClanProfile

from .mcp_server import PiMcpServer, ToolDefinition


class CurrentWarFetcher(Protocol):
    @property
    def configured(self) -> bool: ...

    async def fetch_current_war(self, clan_tag: str) -> LiveCurrentWar: ...


def _serialize_member(member: LiveWarMember) -> dict[str, Any]:
    return {
        "tag": member.tag,
        "name": member.name,
        "town_hall": member.town_hall,
        "map_position": member.map_position,
        "attacks_used": len(member.attacks),
        "attacks": [
            {
                "order": atk.order,
                "defender_tag": atk.defender_tag,
                "stars": atk.stars,
                "destruction_percentage": atk.destruction_percentage,
                "duration_seconds": atk.duration_seconds,
            }
            for atk in member.attacks
        ],
        "defense_count": member.defense_count,
        "best_opponent_stars": member.best_opponent_stars,
        "best_opponent_destruction": member.best_opponent_destruction,
    }


def _serialize_clan(clan: LiveWarClan | None, *, include_members: bool) -> dict[str, Any] | None:
    if clan is None:
        return None
    payload: dict[str, Any] = {
        "tag": clan.tag,
        "name": clan.name,
        "level": clan.level,
        "stars": clan.stars,
        "destruction_percentage": clan.destruction_percentage,
        "attacks_used": clan.attacks_used,
        "total_attacks": clan.total_attacks,
        "max_stars": clan.max_stars,
    }
    if include_members:
        payload["members"] = [_serialize_member(m) for m in clan.members]
    return payload


def serialize_current_war(war: LiveCurrentWar, *, include_members: bool = False) -> dict[str, Any]:
    return {
        "clan_tag": war.clan_tag,
        "state": war.state,
        "status": war.status,
        "team_size": war.team_size,
        "attacks_per_member": war.attacks_per_member,
        "preparation_start_time": war.preparation_start_time,
        "start_time": war.start_time,
        "end_time": war.end_time,
        "clan": _serialize_clan(war.clan, include_members=include_members),
        "opponent": _serialize_clan(war.opponent, include_members=include_members),
    }


def register_coc_tools(
    mcp_server: PiMcpServer,
    *,
    coc_service: CurrentWarFetcher | None,
    get_default_clans: Callable[[], Sequence[PakClanProfile]],
) -> None:
    """Register minimalist official Clash of Clans API tools on the Pi MCP server."""

    async def tool_get_current_war(args: dict[str, Any]) -> dict[str, Any]:
        include_members = args.get("include_members", False)
        if not isinstance(include_members, bool):
            raise ValueError("include_members must be a boolean.")

        raw_tag = args.get("clan_tag")
        if raw_tag is not None:
            if not isinstance(raw_tag, str):
                raise ValueError("clan_tag must be a string.")
            clan_tag = normalize_tag(raw_tag)
            if coc_service is None or not coc_service.configured:
                raise ValueError(
                    "Clash of Clans API is not configured. Set COC_EMAIL + COC_PASSWORD or COC_TOKENS."
                )
            try:
                war = await coc_service.fetch_current_war(clan_tag)
            except (CocPrivateWarLogError, CocConfigurationError, CocFetchError) as exc:
                raise ValueError(str(exc)) from exc
            return serialize_current_war(war, include_members=include_members)

        if coc_service is None or not coc_service.configured:
            raise ValueError(
                "Clash of Clans API is not configured. Set COC_EMAIL + COC_PASSWORD or COC_TOKENS."
            )

        clans = tuple(get_default_clans())
        if not clans:
            raise ValueError("No managed clans are configured; pass an explicit clan_tag.")

        async def _fetch_one(profile: PakClanProfile) -> dict[str, Any]:
            try:
                war = await coc_service.fetch_current_war(profile.clan_tag)
                return serialize_current_war(war, include_members=include_members)
            except CocPrivateWarLogError as exc:
                return {
                    "clan_tag": normalize_tag(profile.clan_tag),
                    "clan_name": profile.clan_name,
                    "error": "private_war_log",
                    "message": str(exc),
                }
            except (CocConfigurationError, CocFetchError) as exc:
                return {
                    "clan_tag": normalize_tag(profile.clan_tag),
                    "clan_name": profile.clan_name,
                    "error": "coc_error",
                    "message": str(exc),
                }

        wars = await asyncio.gather(*(_fetch_one(clan) for clan in clans))
        return {"wars": list(wars)}

    mcp_server.register_tool(
        ToolDefinition(
            name="coc_get_current_war",
            description=(
                "Fetch standard (non-CWL) current Clash of Clans war status from the official CoC API "
                "for a single clan_tag, or separately for all configured managed clans when clan_tag is omitted."
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "clan_tag": {
                        "type": "string",
                        "description": (
                            "Optional Clash of Clans clan tag (with or without leading '#', e.g. '#2LCUU9YYU'). "
                            "Omit to check each configured managed clan separately."
                        ),
                    },
                    "include_members": {
                        "type": "boolean",
                        "description": (
                            "If true, include per-member attack summaries for both sides. Defaults to false."
                        ),
                    },
                },
                "additionalProperties": False,
            },
            read_only=True,
        ),
        tool_get_current_war,
    )
