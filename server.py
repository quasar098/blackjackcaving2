import asyncio
import re
import ssl
from enum import IntEnum
import websockets
from websockets.asyncio.server import serve, ServerConnection
from dotenv import load_dotenv
import os
from json import dumps, loads
from time import time
from random import choice
from string import ascii_lowercase
from uuid import uuid4

load_dotenv()


class User:
    def __init__(self, userid: str, name: str):
        self.name = name
        self.userid = userid

    def __repr__(self) -> str:
        return f"User({self.name!a})"

    def serialize(self) -> dict:
        return {"username": self.name, "userid": self.userid}


class RoomStage(IntEnum):
    LOBBY = 0
    IN_GAME = 1


class Room:
    def __init__(self, name: str):
        self.name = name
        self.last_ping_time = time()
        self.users: dict[str, User] = {}
        self.user_to_group: dict[str, str] = {}  # userid --> groupid
        self.groups: dict[str, list[str]] = {}  # groupid --> [userid, ...]
        self.stage = RoomStage.LOBBY

        # actual real game info
        self.game_end_time = 0
        self.game_length = 0
        self.game_seed = "seed goes here"
        self.game_groups_answers: dict[str, list[tuple[str, float]]] = {}  # groupid --> [(submittedword, timeRemaining), ...]

    def __repr__(self) -> str:
        return f"Room({self.name})"

    def add_person(self, userid: str, username: str):
        self.users[userid] = User(userid, username)
        group_id = str(uuid4())
        self.groups[group_id] = [userid]
        self.user_to_group[userid] = group_id

    def start_game(self, game_length: int = 120):
        if self.stage == RoomStage.LOBBY:
            self.stage = RoomStage.IN_GAME
            self.game_end_time = time() + game_length
            self.game_length = game_length
            self.game_seed = "".join(choice(ascii_lowercase) for _ in range(10))
            self.game_groups_answers = {k: [] for k in self.groups.keys()}

    def end_game(self):
        if self.stage == RoomStage.IN_GAME:
            self.stage = RoomStage.LOBBY

    def serialize(self):
        return {
            "stage": int(self.stage),
            "groups": {group_id: [self.users[group_member].serialize() for group_member in group_members] for group_id, group_members in self.groups.items()},
            "game": {
                "end_time": self.game_end_time,
                "seed": self.game_seed,
                "group_answers": self.game_groups_answers,
                "length": self.game_length
            },
            "name": self.name,
        }


rooms: dict[str, Room] = {}
user_rooms: dict[str, str] = {}  # userid --> roomid
user_websockets: dict[str, ServerConnection] = {}
last_user_purge_time = time()

USER_PURGE_TIME = 180
BANNED_USERNAMES = {"constructor", "prototype", "__proto__"}


def list_rooms_response_json():
    return dumps({
        "type": "list_rooms_response",
        "rooms": {k: {"roomname": room.name, "num_people": len(room.users)} for k, room in rooms.items()}
    })


def room_info_response_json(room_id: str):
    return dumps({
        "type": "room_info_response",
        "roomid": room_id,
        "users": {user_id: user.serialize() for user_id, user in rooms[room_id].users.items()},
        "groups": rooms[room_id].groups,
        "name": rooms[room_id].name,
    })


async def connection(websocket):
    global last_user_purge_time
    global rooms

    my_user_id = ""
    first_message = True

    try:
        async for message in websocket:
            try:
                data = loads(message)
            except:    # type: ignore[broad-exception]
                print("invalid json")
                break

            if not isinstance(data, dict):
                print("data not dict")
                break
            if "type" not in data.keys():
                print("message has no type")
                break
            if not isinstance(data["type"], str):
                print("message type is not string")
                break
            if "userid" not in data.keys():
                print("message has no userid")
                break
            if not isinstance(data["userid"], str):
                print("message userid is not string")
                break
            my_user_id = data["userid"]
            user_websockets[data["userid"]] = websocket
            if first_message and my_user_id in user_rooms:
                await websocket.send(dumps({
                    "type": "join_room_response",
                    "roomid": user_rooms[my_user_id],
                    "roomname": rooms[user_rooms[my_user_id]].name,
                }))
                await websocket.send(room_info_response_json(user_rooms[my_user_id]))
            first_message = False

            if data["type"] == "ping":
                await websocket.send(dumps({"type": "pong"}))
            elif data["type"] == "list_rooms":
                await websocket.send(list_rooms_response_json())
            elif data["type"] == "create_room":
                if ("roomname" not in data) or (not isinstance(data["roomname"], str)):
                    await websocket.send(dumps({"type": "error", "message": "invalid room name"}))
                    break
                room_name = data["roomname"]
                if room_name == "":
                    room_name = "Unnamed Room"
                if not re.fullmatch(r"[a-zA-Z0-9][-a-zA-Z0-9\s]+", room_name):
                    await websocket.send(dumps({"type": "error", "message": r"name must match /[a-zA-Z0-9][-a-zA-Z0-9\s]+/"}))
                    continue
                if ("username" not in data) or (not isinstance(data["username"], str)):
                    await websocket.send(dumps({"type": "error", "message": "invalid username"}))
                    break
                if data["username"] in BANNED_USERNAMES:
                    await websocket.send(dumps({"type": "error", "message": "invalid username"}))
                    break
                if len(data["username"]) > 22:
                    await websocket.send(dumps({"type": "error", "message": "too long username"}))
                    continue
                if my_user_id in user_rooms:
                    await websocket.send(dumps({"type": "error", "message": "you are already in a room"}))
                    continue
                new_room_id = str(uuid4())
                print(f"create room id={new_room_id} name={room_name}")
                rooms[new_room_id] = Room(room_name)
                rooms[new_room_id].add_person(my_user_id, data["username"])
                user_rooms[my_user_id] = new_room_id
                await websocket.send(dumps({
                    "type": "join_room_response",
                    "roomid": new_room_id,
                    "roomname": rooms[new_room_id].name,
                }))
                main_menu_websockets = [s for user_id, s in user_websockets.items() if user_id not in user_rooms]
                websockets.broadcast(main_menu_websockets, list_rooms_response_json())
            elif data["type"] == "join_room":
                if ("roomid" not in data) or (not isinstance(data["roomid"], str)):
                    await websocket.send(dumps({"type": "error", "message": "invalid roomid"}))
                    break
                if data["roomid"] not in rooms:
                    await websocket.send(dumps({"type": "error", "message": "roomid not found"}))
                    continue
                room_id = data["roomid"]
                if ("username" not in data) or (not isinstance(data["username"], str)):
                    await websocket.send(dumps({"type": "error", "message": "invalid username"}))
                    break
                if data["username"] in BANNED_USERNAMES:
                    await websocket.send(dumps({"type": "error", "message": "invalid username"}))
                    break
                if len(data["username"]) > 22:
                    await websocket.send(dumps({"type": "error", "message": "too long username"}))
                    continue
                if my_user_id in user_rooms:
                    await websocket.send(dumps({"type": "error", "message": "you are already in a room"}))
                    continue
                if rooms[room_id].stage != RoomStage.LOBBY:
                    await websocket.send(dumps({"type": "error", "message": "TODO add room spectating"}))
                    continue
                rooms[room_id].add_person(my_user_id, data["username"])
                user_rooms[my_user_id] = room_id
                await websocket.send(dumps({"type": "join_room_response", "roomid": room_id}))
                main_menu_websockets = [s for user_id, s in user_websockets.items() if user_id not in user_rooms]
                websockets.broadcast(main_menu_websockets, list_rooms_response_json())
                room_websockets = [s for user_id2, s in user_websockets.items() if user_id2 in user_rooms and user_rooms[user_id2] == user_rooms[my_user_id]]
                websockets.broadcast(room_websockets, room_info_response_json(room_id))
            elif data["type"] == "leave_room":
                if my_user_id not in user_rooms:
                    await websocket.send(dumps({"type": "error", "message": "you are not in a room"}))
                    continue
                room_id = user_rooms[my_user_id]
                group_id = rooms[room_id].user_to_group[my_user_id]
                rooms[room_id].groups[group_id].remove(my_user_id)
                if len(rooms[room_id].groups[group_id]) == 0:
                    rooms[room_id].groups.pop(group_id)
                rooms[room_id].users.pop(my_user_id)
                room_websockets = [s for user_id2, s in user_websockets.items() if user_id2 in user_rooms and user_rooms[user_id2] == user_rooms[my_user_id]]
                websockets.broadcast(room_websockets, room_info_response_json(room_id))
                if len(rooms[room_id].users) == 0:
                    rooms.pop(room_id)
                    main_menu_websockets = [s for user_id, s in user_websockets.items() if user_id not in user_rooms]
                    websockets.broadcast(main_menu_websockets, list_rooms_response_json())
                user_rooms.pop(my_user_id)
                await websocket.send(dumps({
                    "type": "leave_room_response"
                }))
            elif data["type"] == "room_info":
                if my_user_id not in user_rooms:
                    await websocket.send(dumps({"type": "error", "message": "you are not in a room"}))
                    continue
                await websocket.send(room_info_response_json(user_rooms[my_user_id]))
            elif data["type"] == "join_group":
                if my_user_id not in user_rooms:
                    await websocket.send(dumps({"type": "error", "message": "you are not in a room"}))
                    continue
                if ("groupid" not in data) or (not isinstance(data["groupid"], str)):
                    await websocket.send(dumps({"type": "error", "message": "invalid groupid"}))
                    break
                if data["groupid"] not in rooms[user_rooms[my_user_id]].groups:
                    await websocket.send(dumps({"type": "error", "message": "groupid not found"}))
                    continue
                room_id = user_rooms[my_user_id]
                if rooms[room_id].stage != RoomStage.LOBBY:
                    await websocket.send(dumps({"type": "error", "message": "room is not in lobby stage"}))
                    continue
                cur_group_id = rooms[room_id].user_to_group[my_user_id]
                rooms[room_id].groups[cur_group_id].remove(my_user_id)
                rooms[room_id].groups[data["groupid"]].append(my_user_id)
                if len(rooms[room_id].groups[cur_group_id]) == 0:
                    rooms[room_id].groups.pop(cur_group_id)
                rooms[room_id].user_to_group[my_user_id] = data["groupid"]
                room_websockets = [s for user_id2, s in user_websockets.items() if user_id2 in user_rooms and user_rooms[user_id2] == user_rooms[my_user_id]]
                websockets.broadcast(room_websockets, room_info_response_json(room_id))
            elif data["type"] == "create_group":
                if my_user_id not in user_rooms:
                    await websocket.send(dumps({"type": "error", "message": "you are not in a room"}))
                    continue
                new_group_id = str(uuid4())
                room_id = user_rooms[my_user_id]
                cur_group_id = rooms[room_id].user_to_group[my_user_id]
                rooms[room_id].groups[cur_group_id].remove(my_user_id)
                if len(rooms[room_id].groups[cur_group_id]) == 0:
                    rooms[room_id].groups.pop(cur_group_id)
                rooms[room_id].groups[new_group_id] = [my_user_id]
                rooms[room_id].user_to_group[my_user_id] = new_group_id
                room_websockets = [s for user_id2, s in user_websockets.items() if user_id2 in user_rooms and user_rooms[user_id2] == user_rooms[my_user_id]]
                websockets.broadcast(room_websockets, room_info_response_json(room_id))
            elif data["type"] == "start_game":
                if my_user_id not in user_rooms:
                    await websocket.send(dumps({"type": "error", "message": "you are not in a room"}))
                    continue
                room_id = user_rooms[my_user_id]
                room = rooms[room_id]
                if room.stage != RoomStage.LOBBY:
                    await websocket.send(dumps({"type": "error", "message": "room is not in lobby stage"}))
                    continue
                print(f"start game roomid={room_id}")
                room.start_game()
                room_websockets = [s for user_id2, s in user_websockets.items() if user_id2 in user_rooms and user_rooms[user_id2] == user_rooms[my_user_id]]
                websockets.broadcast(room_websockets, dumps({"type": "start_game_response", "room": room.serialize()}))
            elif data["type"] == "submit_word":
                if ("word" not in data) or (not isinstance(data["word"], str)):
                    await websocket.send(dumps({"type": "error", "message": "invalid word"}))
                    break
                if ("time_remaining" not in data) or (not isinstance(data["time_remaining"], (int, float))):
                    await websocket.send(dumps({"type": "error", "message": "invalid time_remaining"}))
                    break
                submitted_word = data["word"]
                if my_user_id not in user_rooms:
                    await websocket.send(dumps({"type": "error", "message": "you are not in a room"}))
                    continue
                room_id = user_rooms[my_user_id]
                room = rooms[room_id]
                if room.stage == RoomStage.LOBBY:
                    await websocket.send(dumps({"type": "error", "message": "room is not in game stage"}))
                    continue
                if room.game_end_time+0.5 < time():  # give small grace period for ppl with high ping
                    await websocket.send(dumps({"type": "error", "message": "game end time has passed"}))
                room.game_groups_answers[room.user_to_group[my_user_id]].append((submitted_word, data["time_remaining"]))
                room_websockets = [s for user_id2, s in user_websockets.items() if user_id2 in user_rooms
                                   and user_rooms[user_id2] == user_rooms[my_user_id]
                                   and user_id2 != my_user_id]
                websockets.broadcast(room_websockets, dumps({"type": "game_update", "room": room.serialize()}))
            elif data["type"] == "game_end_check":
                if my_user_id not in user_rooms:
                    await websocket.send(dumps({"type": "error", "message": "you are not in a room"}))
                    continue
                room_id = user_rooms[my_user_id]
                room = rooms[room_id]
                if room.stage != RoomStage.IN_GAME:
                    continue
                if room.game_end_time < time():
                    room.end_game()
                    room_websockets = [s for user_id2, s in user_websockets.items() if
                                       user_id2 in user_rooms and user_rooms[user_id2] == user_rooms[my_user_id]]
                    websockets.broadcast(room_websockets, dumps({"type": "game_update", "room": room.serialize()}))
                room.stage = RoomStage.LOBBY
            else:
                print("invalid message type", data["type"])
                break
    except websockets.exceptions.ConnectionClosedError:
        pass
    if my_user_id in user_rooms:
        room_id = user_rooms[my_user_id]
        group_id = rooms[room_id].user_to_group[my_user_id]
        rooms[room_id].groups[group_id].remove(my_user_id)
        if len(rooms[room_id].groups[group_id]) == 0:
            rooms[room_id].groups.pop(group_id)
        room_websockets = [s for user_id2, s in user_websockets.items() if
                           user_id2 in user_rooms and user_rooms[user_id2] == user_rooms[my_user_id]]
        websockets.broadcast(room_websockets, room_info_response_json(room_id))
        rooms[room_id].users.pop(my_user_id)
        if len(rooms[room_id].users) == 0:
            rooms.pop(room_id)
            main_menu_websockets = [s for user_id, s in user_websockets.items() if user_id not in user_rooms]
            websockets.broadcast(main_menu_websockets, list_rooms_response_json())
        user_rooms.pop(my_user_id)
        user_websockets.pop(my_user_id)


async def main():
    cert_path = os.getenv("BJC_CERTIFICATE_PATH", None)
    key_path = os.getenv("BJC_PRIVATE_KEY_PATH", None)
    using_ssl = (cert_path is not None) and (key_path is not None)
    print(f"{using_ssl = }")

    if using_ssl:
        ssl_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        cert_path: str
        key_path: str
        ssl_context.load_cert_chain(
            certfile=cert_path,  # certificate.pem
            keyfile=key_path
        )

        async with serve(
                connection,
                "0.0.0.0",
                9030,
                ssl=ssl_context,
                origins=[os.getenv("BJC_ORIGIN", "http://localhost:63342")],  # type: ignore[bad-argument-type]
                max_size=1024 * 1024
        ) as server:
            print("Secure WebSocket server running on wss://0.0.0.0:9030")
            await server.serve_forever()
    else:
        async with serve(
                connection,
                "0.0.0.0",
                9030,
                origins=[os.getenv("BJC_ORIGIN", "http://localhost:63342")],  # type: ignore[bad-argument-type]
                max_size=1024 * 1024
        ) as server:
            print("Insecure WebSocket server running on ws://0.0.0.0:9030")
            await server.serve_forever()

if __name__ == "__main__":
    asyncio.run(main())