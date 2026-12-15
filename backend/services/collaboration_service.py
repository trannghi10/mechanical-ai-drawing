import time
import json
import logging
from typing import Dict, List, Set, Optional, Any
from fastapi import WebSocket

logger = logging.getLogger("collaboration_service")

# Vibrant, distinguishable colors for collaborative cursors and badges
COLLABORATOR_COLORS = [
    "#2563eb",  # Blue
    "#16a34a",  # Green
    "#dc2626",  # Red
    "#d97706",  # Amber
    "#7c3aed",  # Purple
    "#0891b2",  # Cyan
    "#db2777",  # Pink
    "#ea580c",  # Orange
]


class CollaborationManager:
    """Manages real-time multi-user collaboration for CAD drawings via WebSockets."""

    def __init__(self):
        # document_id -> set of active WebSockets
        self.active_rooms: Dict[str, Set[WebSocket]] = {}
        # websocket -> user metadata dict
        self.socket_users: Dict[WebSocket, Dict[str, Any]] = {}
        # document_id -> list of recent activity messages (chat + system events)
        self.activity_history: Dict[str, List[Dict[str, Any]]] = {}
        # Color index pointer
        self._color_counter = 0

    def next_color(self) -> str:
        color = COLLABORATOR_COLORS[self._color_counter % len(COLLABORATOR_COLORS)]
        self._color_counter += 1
        return color

    async def connect(self, document_id: str, websocket: WebSocket, user_info: Dict[str, Any]):
        await websocket.accept()
        if document_id not in self.active_rooms:
            self.active_rooms[document_id] = set()
            self.activity_history[document_id] = []

        self.active_rooms[document_id].add(websocket)
        self.socket_users[websocket] = {
            "document_id": document_id,
            "user_id": user_info.get("user_id", f"user_{int(time.time() * 1000) % 10000}"),
            "user_name": user_info.get("user_name", "Kỹ sư CAD"),
            "user_color": user_info.get("user_color") or self.next_color(),
            "user_role": user_info.get("user_role", "Kỹ sư thiết kế"),
            "active_sheet_id": user_info.get("active_sheet_id", ""),
            "active_sheet_title": user_info.get("active_sheet_title", ""),
            "cursor_x": -1.0,
            "cursor_y": -1.0,
            "connected_at": time.time(),
            "last_active": time.time(),
        }

        # Send initial welcome payload to the connecting user
        current_users = self.get_collaborators(document_id)
        history = self.activity_history.get(document_id, [])[-30:]
        await websocket.send_json({
            "type": "welcome",
            "self": self.socket_users[websocket],
            "collaborators": current_users,
            "history": history,
        })

        # Broadcast join notification to others
        join_event = {
            "type": "user_joined",
            "user": self.socket_users[websocket],
            "timestamp": time.time(),
        }
        await self.broadcast(document_id, join_event, exclude=websocket)
        await self.broadcast_presence(document_id)

        # Log system message
        sys_msg = {
            "id": f"evt_{int(time.time() * 1000)}",
            "type": "system",
            "content": f"Kỹ sư {self.socket_users[websocket]['user_name']} vừa tham gia cộng tác trên bản vẽ.",
            "timestamp": time.time(),
        }
        self.record_activity(document_id, sys_msg)

    async def disconnect(self, websocket: WebSocket):
        user_info = self.socket_users.pop(websocket, None)
        if not user_info:
            return

        doc_id = user_info.get("document_id")
        if doc_id and doc_id in self.active_rooms:
            self.active_rooms[doc_id].discard(websocket)
            if not self.active_rooms[doc_id]:
                del self.active_rooms[doc_id]

            # Broadcast departure
            leave_event = {
                "type": "user_left",
                "user_id": user_info["user_id"],
                "user_name": user_info["user_name"],
                "timestamp": time.time(),
            }
            await self.broadcast(doc_id, leave_event)
            await self.broadcast_presence(doc_id)

    def get_collaborators(self, document_id: str) -> List[Dict[str, Any]]:
        sockets = self.active_rooms.get(document_id, set())
        collaborators = []
        for ws in list(sockets):
            info = self.socket_users.get(ws)
            if info:
                collaborators.append({
                    "user_id": info["user_id"],
                    "user_name": info["user_name"],
                    "user_color": info["user_color"],
                    "user_role": info["user_role"],
                    "active_sheet_id": info.get("active_sheet_id", ""),
                    "active_sheet_title": info.get("active_sheet_title", ""),
                    "cursor_x": info.get("cursor_x", -1.0),
                    "cursor_y": info.get("cursor_y", -1.0),
                    "connected_at": info.get("connected_at", 0),
                })
        return collaborators

    async def broadcast(self, document_id: str, message: Dict[str, Any], exclude: Optional[WebSocket] = None):
        sockets = list(self.active_rooms.get(document_id, set()))
        dead_sockets = []
        for ws in sockets:
            if ws == exclude:
                continue
            try:
                await ws.send_json(message)
            except Exception:
                dead_sockets.append(ws)

        for ws in dead_sockets:
            await self.disconnect(ws)

    async def broadcast_presence(self, document_id: str):
        collaborators = self.get_collaborators(document_id)
        await self.broadcast(document_id, {
            "type": "presence_update",
            "collaborators": collaborators,
            "count": len(collaborators),
        })

    def record_activity(self, document_id: str, event: Dict[str, Any]):
        if document_id not in self.activity_history:
            self.activity_history[document_id] = []
        history = self.activity_history[document_id]
        history.append(event)
        if len(history) > 100:
            self.activity_history[document_id] = history[-100:]

    async def handle_message(self, websocket: WebSocket, data: Dict[str, Any]):
        user_info = self.socket_users.get(websocket)
        if not user_info:
            return
        doc_id = user_info["document_id"]
        msg_type = data.get("type")

        if msg_type == "update_profile":
            new_name = str(data.get("user_name", "")).strip()
            new_role = str(data.get("user_role", "")).strip()
            if new_name:
                user_info["user_name"] = new_name
            if new_role:
                user_info["user_role"] = new_role
            await self.broadcast_presence(doc_id)

        elif msg_type == "cursor_move":
            # Normalized percentage (0 - 100%) inside CAD viewport
            x = float(data.get("x", -1.0))
            y = float(data.get("y", -1.0))
            user_info["cursor_x"] = x
            user_info["cursor_y"] = y
            user_info["last_active"] = time.time()
            # Broadcast cursor to others in room
            await self.broadcast(doc_id, {
                "type": "cursor_update",
                "user_id": user_info["user_id"],
                "user_name": user_info["user_name"],
                "user_color": user_info["user_color"],
                "x": x,
                "y": y,
            }, exclude=websocket)

        elif msg_type == "sheet_focus":
            sheet_id = str(data.get("sheet_id", ""))
            sheet_title = str(data.get("sheet_title", ""))
            user_info["active_sheet_id"] = sheet_id
            user_info["active_sheet_title"] = sheet_title
            await self.broadcast(doc_id, {
                "type": "sheet_focused",
                "user_id": user_info["user_id"],
                "user_name": user_info["user_name"],
                "user_color": user_info["user_color"],
                "sheet_id": sheet_id,
                "sheet_title": sheet_title,
            }, exclude=websocket)

        elif msg_type == "edit_started":
            request_text = str(data.get("request", ""))
            event = {
                "id": f"evt_{int(time.time() * 1000)}",
                "type": "editing_in_progress",
                "user_id": user_info["user_id"],
                "user_name": user_info["user_name"],
                "user_color": user_info["user_color"],
                "request": request_text,
                "timestamp": time.time(),
            }
            self.record_activity(doc_id, event)
            await self.broadcast(doc_id, event, exclude=websocket)

        elif msg_type == "chat_message":
            text = str(data.get("content", "")).strip()
            if text:
                chat_evt = {
                    "id": f"msg_{int(time.time() * 1000)}",
                    "type": "chat",
                    "user_id": user_info["user_id"],
                    "user_name": user_info["user_name"],
                    "user_color": user_info["user_color"],
                    "user_role": user_info["user_role"],
                    "content": text,
                    "timestamp": time.time(),
                }
                self.record_activity(doc_id, chat_evt)
                # Send to everyone including sender
                await self.broadcast(doc_id, chat_evt)

        elif msg_type == "revision_created":
            rev_id = str(data.get("revision_id", ""))
            user_req = str(data.get("user_request", ""))
            dwg_url = data.get("download_url")
            event = {
                "id": f"rev_{int(time.time() * 1000)}",
                "type": "revision_created",
                "user_id": user_info["user_id"],
                "user_name": user_info["user_name"],
                "user_color": user_info["user_color"],
                "revision_id": rev_id,
                "user_request": user_req,
                "download_url": dwg_url,
                "timestamp": time.time(),
            }
            self.record_activity(doc_id, event)
            await self.broadcast(doc_id, event, exclude=websocket)

        elif msg_type == "ping":
            await websocket.send_json({"type": "pong", "timestamp": time.time()})


# Global singleton instance
collaboration_manager = CollaborationManager()

