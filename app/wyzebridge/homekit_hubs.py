"""Resolve the OS advertised by the actual HomeKit recording peer."""

import asyncio
import logging
import re

from zeroconf import ServiceStateChange
from zeroconf.asyncio import AsyncServiceBrowser, AsyncServiceInfo

logger = logging.getLogger("WyzeBridge")
AIRPLAY = "_airplay._tcp.local."


class HomeHubs:
    def __init__(self):
        self.browser = None
        self.services = {}
        self.pending = {}

    def start(self, zeroconf):
        self.browser = AsyncServiceBrowser(zeroconf, AIRPLAY, handlers=[self._changed])

    def _changed(self, zeroconf, service_type, name, state_change):
        if task := self.pending.pop(name, None):
            task.cancel()
        self.services.pop(name, None)
        if state_change != ServiceStateChange.Removed:
            self.pending[name] = asyncio.create_task(self._resolve(zeroconf, name))

    async def _resolve(self, zeroconf, name):
        try:
            info = AsyncServiceInfo(AIRPLAY, name)
            if not await info.async_request(zeroconf, 3000):
                return
            props = info.decoded_properties
            model = props.get("model") or ""
            version = props.get("osvers") or ""
            if (model.startswith(("AudioAccessory", "AppleTV"))
                    and re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{1,3}){0,3}", version)):
                self.services[name] = (set(info.parsed_addresses()), version)
                logger.info("[HomeKit] Discovered %s running %s", model, version)
        except (OSError, ValueError) as exc:
            logger.debug("[HomeKit] Hub discovery failed: %s", type(exc).__name__)
        finally:
            if self.pending.get(name) is asyncio.current_task():
                self.pending.pop(name)

    def version_for(self, address):
        versions = {version for ips, version in self.services.values() if address in ips}
        return versions.pop() if len(versions) == 1 else None

    async def stop(self):
        if self.browser:
            await self.browser.async_cancel()
        tasks = list(self.pending.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.pending.clear()
        self.services.clear()
