import argparse
import os
import random
import socket
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from common import (
    DEFAULT_PORT,
    MIN_BET,
    PALOS,
    STORE_PACKAGES,
    decode_message,
    encode_message,
    hash_password,
    nombre_carta,
    verify_password,
)


@dataclass(eq=False)
class ClientSession:
    sock: socket.socket
    addr: tuple
    server: "HorseRaceServer"
    send_lock: threading.Lock = field(default_factory=threading.Lock)
    user_id: int | None = None
    email: str | None = None
    room_id: str | None = None
    alive: bool = True

    def send(self, payload):
        if not self.alive:
            return
        data = encode_message(payload)
        with self.send_lock:
            try:
                self.sock.sendall(data)
            except OSError:
                self.alive = False

    def close(self):
        if not self.alive:
            return
        self.alive = False
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


@dataclass
class Room:
    room_id: str
    name: str
    owner_email: str
    players: dict = field(default_factory=dict)
    bets: dict = field(default_factory=dict)
    race_active: bool = False
    race_length: int = 7
    delay_ms: int = 700


class HorseRaceServer:
    def __init__(self, host="0.0.0.0", port=DEFAULT_PORT, db_path="caballos.db"):
        self.host = host
        self.port = port
        self.db_path = Path(db_path)
        self.db_lock = threading.Lock()
        self.state_lock = threading.RLock()
        self.rooms = {}
        self.clients = set()
        self.running = True
        self._init_db()

    def log(self, message):
        timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
        print(f"[{timestamp}] {message}", flush=True)

    def _connect_db(self):
        conn = sqlite3.connect(self.db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self):
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect_db() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    email TEXT NOT NULL UNIQUE,
                    password_hash TEXT NOT NULL,
                    points_earned INTEGER NOT NULL DEFAULT 1000,
                    points_purchased INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );

                CREATE TABLE IF NOT EXISTS purchases (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    package_id TEXT NOT NULL,
                    points INTEGER NOT NULL,
                    price_label TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY(user_id) REFERENCES users(id)
                );

                CREATE TABLE IF NOT EXISTS race_results (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    room_id TEXT NOT NULL,
                    winner_email TEXT,
                    winning_horse TEXT NOT NULL,
                    pot INTEGER NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                """
            )

    def fetch_user(self, user_id):
        with self.db_lock, self._connect_db() as conn:
            row = conn.execute(
                """
                SELECT id, email, points_earned, points_purchased,
                       points_earned + points_purchased AS balance
                FROM users
                WHERE id = ?
                """,
                (user_id,),
            ).fetchone()
        return dict(row) if row else None

    def fetch_user_by_email(self, email):
        with self.db_lock, self._connect_db() as conn:
            row = conn.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
        return dict(row) if row else None

    def leaderboard(self, limit=10):
        with self.db_lock, self._connect_db() as conn:
            rows = conn.execute(
                """
                SELECT email, points_earned, points_purchased,
                       points_earned + points_purchased AS total
                FROM users
                ORDER BY total DESC, points_earned DESC, email ASC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def register_user(self, email, password):
        email = (email or "").strip().lower()
        if "@" not in email or len(password or "") < 4:
            return None, "Correo invalido o clave demasiado corta."
        try:
            with self.db_lock, self._connect_db() as conn:
                cur = conn.execute(
                    """
                    INSERT INTO users(email, password_hash, points_earned, points_purchased)
                    VALUES (?, ?, 1000, 0)
                    """,
                    (email, hash_password(password)),
                )
                user_id = cur.lastrowid
        except sqlite3.IntegrityError:
            return None, "Ese correo ya esta registrado."
        return self.fetch_user(user_id), None

    def login_user(self, email, password):
        user = self.fetch_user_by_email((email or "").strip().lower())
        if not user or not verify_password(password or "", user["password_hash"]):
            return None, "Correo o clave incorrectos."
        return self.fetch_user(user["id"]), None

    def add_purchase(self, user_id, package_id):
        package = STORE_PACKAGES.get(package_id)
        if not package:
            return None, "Paquete invalido."
        with self.db_lock, self._connect_db() as conn:
            conn.execute(
                "UPDATE users SET points_purchased = points_purchased + ? WHERE id = ?",
                (package["points"], user_id),
            )
            conn.execute(
                """
                INSERT INTO purchases(user_id, package_id, points, price_label)
                VALUES (?, ?, ?, ?)
                """,
                (user_id, package_id, package["points"], package["price_label"]),
            )
        return self.fetch_user(user_id), None

    def deduct_points_for_bet(self, user_id, amount):
        with self.db_lock, self._connect_db() as conn:
            row = conn.execute(
                "SELECT points_earned, points_purchased FROM users WHERE id = ?",
                (user_id,),
            ).fetchone()
            if not row:
                return "Usuario no encontrado."
            earned = row["points_earned"]
            purchased = row["points_purchased"]
            if earned + purchased < amount:
                return "Saldo insuficiente."
            consume_purchased = min(purchased, amount)
            consume_earned = amount - consume_purchased
            conn.execute(
                """
                UPDATE users
                SET points_purchased = points_purchased - ?,
                    points_earned = points_earned - ?
                WHERE id = ?
                """,
                (consume_purchased, consume_earned, user_id),
            )
        return None

    def award_points(self, user_id, amount):
        with self.db_lock, self._connect_db() as conn:
            conn.execute(
                "UPDATE users SET points_earned = points_earned + ? WHERE id = ?",
                (amount, user_id),
            )

    def save_race_result(self, room_id, winner_email, winning_horse, pot):
        with self.db_lock, self._connect_db() as conn:
            conn.execute(
                """
                INSERT INTO race_results(room_id, winner_email, winning_horse, pot)
                VALUES (?, ?, ?, ?)
                """,
                (room_id, winner_email, winning_horse, pot),
            )

    def rooms_payload(self):
        with self.state_lock:
            return [
                {
                    "room_id": room.room_id,
                    "name": room.name,
                    "owner_email": room.owner_email,
                    "players": len(room.players),
                    "race_active": room.race_active,
                }
                for room in self.rooms.values()
            ]

    def room_payload(self, room):
        with self.state_lock:
            taken_horses = {
                bet["horse"]
                for bet in room.bets.values()
                if bet.get("horse")
            }
            players = []
            for email, session in room.players.items():
                bet = room.bets.get(email, {})
                user = self.fetch_user(session.user_id)
                players.append(
                    {
                        "email": email,
                        "horse": bet.get("horse"),
                        "bet_amount": bet.get("amount", 0),
                        "confirmed": bet.get("confirmed", False),
                        "balance": user["balance"] if user else 0,
                    }
                )
            return {
                "room_id": room.room_id,
                "name": room.name,
                "owner_email": room.owner_email,
                "race_active": room.race_active,
                "race_length": room.race_length,
                "delay_ms": room.delay_ms,
                "players": players,
                "taken_horses": sorted(taken_horses),
            }

    def broadcast_global_state(self):
        payload = {
            "type": "global_state",
            "rooms": self.rooms_payload(),
            "leaderboard": self.leaderboard(),
            "store_packages": STORE_PACKAGES,
            "min_bet": MIN_BET,
        }
        with self.state_lock:
            clients = list(self.clients)
        for session in clients:
            if session.user_id:
                user = self.fetch_user(session.user_id)
                enriched = dict(payload)
                enriched["user"] = user
                session.send(enriched)

    def broadcast_room(self, room):
        payload = {"type": "room_state", "room": self.room_payload(room)}
        for session in list(room.players.values()):
            session.send(payload)

    def send_error(self, session, message):
        session.send({"type": "error", "message": message})

    def send_info(self, session, message):
        session.send({"type": "info", "message": message})

    def email_already_online(self, email):
        with self.state_lock:
            for client in self.clients:
                if client.alive and client.email == email:
                    return True
        return False

    def handle_register(self, session, payload):
        user, error = self.register_user(payload.get("email"), payload.get("password"))
        if error:
            self.send_error(session, error)
            return
        if self.email_already_online(user["email"]):
            self.send_error(session, "Ese usuario ya tiene una sesion abierta.")
            return
        session.user_id = user["id"]
        session.email = user["email"]
        session.send(
            {
                "type": "auth_ok",
                "user": user,
                "leaderboard": self.leaderboard(),
                "rooms": self.rooms_payload(),
                "store_packages": STORE_PACKAGES,
                "min_bet": MIN_BET,
            }
        )
        self.broadcast_global_state()

    def handle_login(self, session, payload):
        user, error = self.login_user(payload.get("email"), payload.get("password"))
        if error:
            self.send_error(session, error)
            return
        if self.email_already_online(user["email"]):
            self.send_error(session, "Ese usuario ya tiene una sesion abierta.")
            return
        session.user_id = user["id"]
        session.email = user["email"]
        session.send(
            {
                "type": "auth_ok",
                "user": user,
                "leaderboard": self.leaderboard(),
                "rooms": self.rooms_payload(),
                "store_packages": STORE_PACKAGES,
                "min_bet": MIN_BET,
            }
        )

    def handle_buy_points(self, session, payload):
        if not session.user_id:
            self.send_error(session, "Debes iniciar sesion.")
            return
        user, error = self.add_purchase(session.user_id, payload.get("package_id"))
        if error:
            self.send_error(session, error)
            return
        session.send({"type": "balance_update", "user": user})
        self.broadcast_global_state()
        self.send_info(session, "Compra simulada aplicada correctamente.")

    def ensure_not_in_room(self, session):
        if session.room_id:
            self.leave_room(session)

    def handle_create_room(self, session, payload):
        if not session.user_id:
            self.send_error(session, "Debes iniciar sesion.")
            return
        room_name = (payload.get("name") or "").strip() or f"Sala de {session.email}"
        with self.state_lock:
            self.ensure_not_in_room(session)
            room_id = uuid.uuid4().hex[:8]
            room = Room(room_id=room_id, name=room_name, owner_email=session.email)
            room.players[session.email] = session
            room.bets[session.email] = {"horse": None, "amount": 0, "confirmed": False}
            self.rooms[room_id] = room
            session.room_id = room_id
        self.broadcast_global_state()
        self.broadcast_room(room)

    def handle_join_room(self, session, payload):
        if not session.user_id:
            self.send_error(session, "Debes iniciar sesion.")
            return
        room_id = payload.get("room_id")
        with self.state_lock:
            room = self.rooms.get(room_id)
            if not room:
                self.send_error(session, "La sala no existe.")
                return
            if room.race_active:
                self.send_error(session, "La carrera ya empezo.")
                return
            if len(room.players) >= 4 and session.email not in room.players:
                self.send_error(session, "La sala ya esta llena.")
                return
            self.ensure_not_in_room(session)
            room.players[session.email] = session
            room.bets.setdefault(session.email, {"horse": None, "amount": 0, "confirmed": False})
            session.room_id = room_id
        self.broadcast_global_state()
        self.broadcast_room(room)

    def leave_room(self, session):
        with self.state_lock:
            room = self.rooms.get(session.room_id)
            if not room:
                session.room_id = None
                session.send({"type": "room_state", "room": None})
                return
            room.players.pop(session.email, None)
            room.bets.pop(session.email, None)
            session.room_id = None
            if room.owner_email == session.email and room.players:
                room.owner_email = next(iter(room.players.keys()))
            if not room.players:
                self.rooms.pop(room.room_id, None)
                session.send({"type": "room_state", "room": None})
                self.broadcast_global_state()
                return
        session.send({"type": "room_state", "room": None})
        self.broadcast_global_state()
        self.broadcast_room(room)

    def handle_leave_room(self, session, _payload):
        if not session.room_id:
            return
        self.leave_room(session)

    def handle_set_bet(self, session, payload):
        if not session.room_id:
            self.send_error(session, "Debes entrar a una sala.")
            return
        horse = payload.get("horse")
        try:
            amount = int(payload.get("amount", 0))
        except (TypeError, ValueError):
            amount = 0
        if horse not in PALOS:
            self.send_error(session, "Caballo invalido.")
            return
        if amount < MIN_BET:
            self.send_error(session, f"La apuesta minima es {MIN_BET}.")
            return
        user = self.fetch_user(session.user_id)
        if not user or user["balance"] < amount:
            self.send_error(session, "No tienes saldo suficiente para esa apuesta.")
            return
        with self.state_lock:
            room = self.rooms.get(session.room_id)
            if not room or room.race_active:
                self.send_error(session, "La sala no esta disponible.")
                return
            for email, bet in room.bets.items():
                if email != session.email and bet.get("horse") == horse:
                    self.send_error(session, "Ese caballo ya fue tomado por otro jugador.")
                    return
            room.bets[session.email] = {"horse": horse, "amount": amount, "confirmed": False}
        self.broadcast_room(room)

    def handle_confirm_bet(self, session, _payload):
        if not session.room_id:
            self.send_error(session, "Debes entrar a una sala.")
            return
        with self.state_lock:
            room = self.rooms.get(session.room_id)
            if not room:
                self.send_error(session, "La sala no existe.")
                return
            bet = room.bets.get(session.email)
            if not bet or not bet.get("horse") or bet.get("amount", 0) < MIN_BET:
                self.send_error(session, "Primero define caballo y monto.")
                return
            user = self.fetch_user(session.user_id)
            if not user or user["balance"] < bet["amount"]:
                self.send_error(session, "Saldo insuficiente al confirmar la apuesta.")
                return
            bet["confirmed"] = True
        self.broadcast_room(room)

    def handle_start_race(self, session, _payload):
        if not session.room_id:
            self.send_error(session, "Debes entrar a una sala.")
            return
        with self.state_lock:
            room = self.rooms.get(session.room_id)
            if not room:
                self.send_error(session, "La sala no existe.")
                return
            if room.owner_email != session.email:
                self.send_error(session, "Solo el creador de la sala puede iniciar.")
                return
            if room.race_active:
                self.send_error(session, "La carrera ya esta en curso.")
                return
            if len(room.players) < 2:
                self.send_error(session, "Se necesitan al menos 2 jugadores.")
                return
            for email in room.players:
                bet = room.bets.get(email) or {}
                if not bet.get("confirmed"):
                    self.send_error(session, "Todos los jugadores deben confirmar su apuesta.")
                    return
            room.race_active = True

        error = self.charge_all_bets(room)
        if error:
            with self.state_lock:
                room.race_active = False
            self.broadcast_room(room)
            self.send_error(session, error)
            return

        self.broadcast_global_state()
        self.broadcast_room(room)
        threading.Thread(target=self.run_race, args=(room.room_id,), daemon=True).start()

    def charge_all_bets(self, room):
        for email, bet in room.bets.items():
            player = room.players.get(email)
            if not player:
                return "No se encontro un jugador de la sala."
            error = self.deduct_points_for_bet(player.user_id, bet["amount"])
            if error:
                return f"No se pudo descontar la apuesta de {email}: {error}"
        return None

    def run_race(self, room_id):
        with self.state_lock:
            room = self.rooms.get(room_id)
            if not room:
                return
            selected_horses = [bet["horse"] for bet in room.bets.values() if bet.get("horse")]
            positions = {horse: 0 for horse in PALOS}
            render_horses = selected_horses or PALOS[:]
            deck = selected_horses[:] * 10
            random.shuffle(deck)
            penalties = [random.choice(render_horses) for _ in range(room.race_length)]
            stage_opened = 0
            self.broadcast_room(room)

        self.broadcast_to_room(
            room_id,
            {
                "type": "race_started",
                "positions": positions,
                "race_length": room.race_length,
                "message": "La carrera ha comenzado.",
            },
        )
        time.sleep(0.5)

        winner_horse = None
        while not winner_horse and deck:
            horse = deck.pop()
            positions[horse] += 1
            stage = min(positions[h] for h in render_horses)
            penalty_horse = None
            if stage > stage_opened and stage <= len(penalties):
                stage_opened = stage
                penalty_horse = penalties[stage - 1]
                positions[penalty_horse] = max(0, positions[penalty_horse] - 1)
            for current_horse in render_horses:
                if positions[current_horse] >= room.race_length:
                    winner_horse = current_horse
                    break
            self.broadcast_to_room(
                room_id,
                {
                    "type": "race_tick",
                    "horse": horse,
                    "card": nombre_carta((1, horse)),
                    "positions": positions,
                    "penalty_horse": penalty_horse,
                    "message": f"Avanza {horse}",
                },
            )
            time.sleep(room.delay_ms / 1000)

        if not winner_horse:
            winner_horse = random.choice(render_horses)

        winner_email = None
        pot = 0
        with self.state_lock:
            room = self.rooms.get(room_id)
            if not room:
                return
            for email, bet in room.bets.items():
                pot += bet.get("amount", 0)
                if bet.get("horse") == winner_horse:
                    winner_email = email

        if winner_email:
            winner_session = room.players.get(winner_email)
            if winner_session:
                self.award_points(winner_session.user_id, pot)
        self.save_race_result(room_id, winner_email, winner_horse, pot)

        self.broadcast_to_room(
            room_id,
            {
                "type": "race_finished",
                "winner_horse": winner_horse,
                "winner_email": winner_email,
                "pot": pot,
            },
        )

        with self.state_lock:
            room = self.rooms.get(room_id)
            if not room:
                return
            room.race_active = False
            for email in list(room.bets.keys()):
                room.bets[email] = {"horse": None, "amount": 0, "confirmed": False}

        self.broadcast_global_state()
        self.broadcast_room(room)

    def broadcast_to_room(self, room_id, payload):
        with self.state_lock:
            room = self.rooms.get(room_id)
            if not room:
                return
            players = list(room.players.values())
        for session in players:
            user = self.fetch_user(session.user_id)
            enriched = dict(payload)
            if user:
                enriched["user"] = user
            session.send(enriched)

    def handle_client(self, sock, addr):
        session = ClientSession(sock=sock, addr=addr, server=self)
        with self.state_lock:
            self.clients.add(session)
        self.log(f"Conexion abierta desde {addr[0]}:{addr[1]}")
        session.send(
            {
                "type": "hello",
                "store_packages": STORE_PACKAGES,
                "min_bet": MIN_BET,
            }
        )

        try:
            fileobj = sock.makefile("rb")
            while session.alive:
                line = fileobj.readline()
                if not line:
                    self.log(f"Conexion cerrada por el cliente {addr[0]}:{addr[1]}")
                    break
                try:
                    payload = decode_message(line)
                except Exception:
                    self.log(f"Mensaje invalido desde {addr[0]}:{addr[1]}: {line!r}")
                    self.send_error(session, "Mensaje invalido.")
                    continue
                action = payload.get("action") or payload.get("type") or "unknown"
                self.log(f"Mensaje recibido de {addr[0]}:{addr[1]}: {action}")
                self.dispatch(session, payload)
        except Exception as exc:
            self.log(f"Error manejando cliente {addr[0]}:{addr[1]}: {exc!r}")
        finally:
            self.leave_room(session)
            with self.state_lock:
                self.clients.discard(session)
            session.close()
            self.log(f"Sesion finalizada para {addr[0]}:{addr[1]}")

    def dispatch(self, session, payload):
        action = payload.get("action")
        if action == "register":
            self.handle_register(session, payload)
        elif action == "login":
            self.handle_login(session, payload)
        elif action == "buy_points":
            self.handle_buy_points(session, payload)
        elif action == "create_room":
            self.handle_create_room(session, payload)
        elif action == "join_room":
            self.handle_join_room(session, payload)
        elif action == "leave_room":
            self.handle_leave_room(session, payload)
        elif action == "set_bet":
            self.handle_set_bet(session, payload)
        elif action == "confirm_bet":
            self.handle_confirm_bet(session, payload)
        elif action == "start_race":
            self.handle_start_race(session, payload)
        elif action == "refresh":
            if session.user_id:
                session.send(
                    {
                        "type": "global_state",
                        "rooms": self.rooms_payload(),
                        "leaderboard": self.leaderboard(),
                        "store_packages": STORE_PACKAGES,
                        "min_bet": MIN_BET,
                        "user": self.fetch_user(session.user_id),
                    }
                )
                if session.room_id and session.room_id in self.rooms:
                    session.send({"type": "room_state", "room": self.room_payload(self.rooms[session.room_id])})
        elif action == "ping":
            session.send({"type": "pong"})
        else:
            self.send_error(session, "Accion no soportada.")

    def serve_forever(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server_sock:
            server_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            server_sock.bind((self.host, self.port))
            server_sock.listen()
            self.log(f"Servidor escuchando en {self.host}:{self.port}")
            while self.running:
                sock, addr = server_sock.accept()
                threading.Thread(target=self.handle_client, args=(sock, addr), daemon=True).start()


def main():
    parser = argparse.ArgumentParser(description="Servidor de carrera de caballos")
    default_host = os.getenv("HOST", "0.0.0.0")
    default_port = int(os.getenv("PORT", str(DEFAULT_PORT)))
    volume_mount = os.getenv("RAILWAY_VOLUME_MOUNT_PATH")
    default_db = os.getenv("DB_PATH") or (
        str(Path(volume_mount) / "caballos.db") if volume_mount else "caballos.db"
    )
    parser.add_argument("--host", default=default_host)
    parser.add_argument("--port", type=int, default=default_port)
    parser.add_argument("--db", default=default_db)
    args = parser.parse_args()
    server = HorseRaceServer(host=args.host, port=args.port, db_path=args.db)
    server.serve_forever()


if __name__ == "__main__":
    main()
