import asyncio
import re

from core import EventListener, chat_command, event, Server, Player, Status
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .commands import DCSATC


class DCSATCEventListener(EventListener["DCSATC"]):

    # registerDCSServer: the bot was restarted while a mission runs
    @event(name="registerDCSServer")
    async def registerDCSServer(self, server: Server, data: dict) -> None:
        if data.get('current_map'):
            asyncio.create_task(self.plugin.skyeye_map_loaded(server, data['current_map']))

    @event(name="onMissionLoadEnd")
    async def onMissionLoadEnd(self, server: Server, data: dict) -> None:
        theatre = data.get('current_map') or getattr(server.current_mission, 'map', None)
        asyncio.create_task(self.plugin.skyeye_map_loaded(server, theatre))

    @chat_command(name="realweather", help="real weather from an airport", roles=['DCS Admin'],
                  usage="<icao|airport> [real|HH:MM]")
    async def realweather(self, server: Server, player: Player, params: list[str]):
        from .commands import _parse_time
        if 'RealWeather' not in await server.list_extensions():
            await player.sendChatMessage("RealWeather is not enabled on this server.")
            return
        if not params:
            await player.sendChatMessage("Usage: -realweather <icao|airport> [real|HH:MM]")
            return
        time = "mission"
        if len(params) > 1 and (params[-1].lower() == 'real' or _parse_time(params[-1]) is not None):
            time = params[-1].lower()
            params = params[:-1]
        name = " ".join(params)
        airbase = next((a for a in server.current_mission.airbases
                        if a.get('code') and name.casefold() in a['name'].casefold()), None)
        icao = airbase['code'] if airbase else name.upper()
        if not re.match('^[A-Z0-9]{4}$', icao):
            await player.sendChatMessage(f"{name} is neither an airport here nor an ICAO code.")
            return
        await player.sendChatMessage(f"Changing the weather to {icao}, the mission reloads ...")
        status = server.status
        stopped = False
        try:
            if not server.locals.get('mission_rewrite', True):
                await server.stop()
                stopped = True
            parts = dict(wind=True, clouds=True, fog=True, dust=True, temperature=True, pressure=True)
            _, new_filename, _ = await self.plugin.change_weather(server, icao, parts, time, True)
            await self.plugin.reload_with(server, new_filename, status)
            await self.bot.audit("applied RealWeather", server=server, user=player.ucid)
        except Exception as ex:
            self.log.exception("realweather")
            await player.sendChatMessage(f"Couldn't change the weather: {ex}")
        finally:
            if stopped and server.status == Status.STOPPED:
                await server.start()
