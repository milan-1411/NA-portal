from channels.generic.websocket import AsyncJsonWebsocketConsumer

from .realtime import EVENT_GROUP, slot_group


class SlotConsumer(AsyncJsonWebsocketConsumer):
    """Staff screens subscribe to one slot and receive change notices."""

    async def connect(self):
        user = self.scope.get("user")
        if not user or not user.is_authenticated:
            await self.close()
            return
        self.groups_joined = [slot_group(self.scope["url_route"]["kwargs"]["slot_id"]), EVENT_GROUP]
        for g in self.groups_joined:
            await self.channel_layer.group_add(g, self.channel_name)
        await self.accept()

    async def disconnect(self, code):
        for g in getattr(self, "groups_joined", []):
            await self.channel_layer.group_discard(g, self.channel_name)

    async def arena_changed(self, event):
        await self.send_json({"type": "changed", "topics": event["topics"]})
