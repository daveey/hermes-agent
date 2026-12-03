"""A loopback WebSocket host for the production gateway handler (no serve lifecycle)."""
import json
import os
import socket

from fastapi import FastAPI, WebSocket
import uvicorn

from tui_gateway.ws import handle_ws


def main():
    app = FastAPI()

    @app.websocket('/api/ws')
    async def websocket(ws: WebSocket):
        await handle_ws(ws)

    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        listener.listen()
        os.write(1, (json.dumps({'port': listener.getsockname()[1]}) + '\n').encode())
        uvicorn.Server(uvicorn.Config(app, log_level='error', lifespan='off')).run(sockets=[listener])


if __name__ == '__main__':
    main()
