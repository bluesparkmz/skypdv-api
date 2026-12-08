import asyncio
from collections import defaultdict
from fastapi import WebSocket


class TerminalRealtime:
    def __init__(self):
        self.connections: dict[int, set[WebSocket]] = defaultdict(set)
        self.lock = asyncio.Lock()

    async def connect(self, terminal_id: int, websocket: WebSocket):
        await websocket.accept()
        async with self.lock:
            self.connections[terminal_id].add(websocket)
        await websocket.send_json({"type": "connected", "terminal_id": terminal_id})

    async def disconnect(self, terminal_id: int, websocket: WebSocket):
        async with self.lock:
            self.connections[terminal_id].discard(websocket)
            if not self.connections[terminal_id]:
                self.connections.pop(terminal_id, None)

    async def changed(self, terminal_id: int, entity: str = "sync"):
        async with self.lock:
            clients = list(self.connections.get(terminal_id, ()))
        dead = []
        for client in clients:
            try:
                await client.send_json({"type": "changed", "entity": entity})
            except Exception:
                dead.append(client)
        for client in dead:
            await self.disconnect(terminal_id, client)


terminal_realtime = TerminalRealtime()
