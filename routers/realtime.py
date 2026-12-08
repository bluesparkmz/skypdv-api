from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from sqlalchemy.orm import Session

from auth import introspect_central_token, sync_local_user_from_claims
from controllers import controller
from database import SessionLocal
from realtime import terminal_realtime

router = APIRouter(tags=["realtime"])


@router.websocket("/skypdv/realtime")
async def terminal_realtime_socket(websocket: WebSocket, token: str):
    db: Session = SessionLocal()
    terminal_id = None
    try:
        claims = introspect_central_token(token)
        user = sync_local_user_from_claims(db, claims)
        terminal = controller.get_terminal_required(db, user.id)
        terminal_id = terminal.id
        await terminal_realtime.connect(terminal_id, websocket)
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    except Exception:
        try:
            await websocket.close(code=1008)
        except Exception:
            pass
    finally:
        if terminal_id is not None:
            await terminal_realtime.disconnect(terminal_id, websocket)
        db.close()
