from fastapi import APIRouter, WebSocket, WebSocketDisconnect, Query, Request, Body
from typing import Optional, Dict, Any
from backend.services.collaboration_service import collaboration_manager
import logging

logger = logging.getLogger("collaboration_routes")

router = APIRouter(tags=["collaboration"])


@router.websocket("/ws/collaboration/{document_id}")
async def collaboration_websocket(
    websocket: WebSocket,
    document_id: str,
    user_id: Optional[str] = Query(None),
    user_name: Optional[str] = Query(None),
    user_color: Optional[str] = Query(None),
    user_role: Optional[str] = Query(None),
):
    """Real-time WebSocket connection for multi-user CAD drawing collaboration."""
    user_info = {
        "user_id": user_id,
        "user_name": user_name or "Kỹ sư CAD",
        "user_color": user_color,
        "user_role": user_role or "Kỹ sư thiết kế",
    }
    await collaboration_manager.connect(document_id, websocket, user_info)
    try:
        while True:
            data = await websocket.receive_json()
            await collaboration_manager.handle_message(websocket, data)
    except WebSocketDisconnect:
        await collaboration_manager.disconnect(websocket)
    except Exception as e:
        logger.warning(f"Collaboration WebSocket error for {document_id}: {e}")
        await collaboration_manager.disconnect(websocket)


@router.get("/documents/{document_id}/collaborators")
async def get_active_collaborators(document_id: str):
    """Retrieve list of currently connected engineers on this CAD document."""
    collaborators = collaboration_manager.get_collaborators(document_id)
    return {
        "document_id": document_id,
        "collaborators": collaborators,
        "count": len(collaborators)
    }


@router.get("/documents/{document_id}/collaboration-history")
async def get_collaboration_history(document_id: str):
    """Retrieve recent collaboration messages and editing events."""
    history = collaboration_manager.activity_history.get(document_id, [])
    return {
        "document_id": document_id,
        "history": history[-50:]
    }


@router.post("/documents/{document_id}/collaboration-broadcast")
async def broadcast_event(document_id: str, payload: Dict[str, Any] = Body(...)):
    """Allow backend services or API clients to broadcast events to all connected engineers."""
    await collaboration_manager.broadcast(document_id, payload)
    return {"status": "broadcasted"}

