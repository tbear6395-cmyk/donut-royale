"""Integration tests for private support conversations and the read-only bot log.

Run from this directory with: python -m unittest test_support_console.py
No external services or packages are required.
"""
from concurrent.futures import ThreadPoolExecutor
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import server


class SupportConsoleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.original_db, cls.original_pg = server.DB, server.USE_POSTGRES
        cls.original_key = os.environ.get("BOT_API_KEY")
        cls.original_owner_name = os.environ.get("OWNER_USERNAME")
        cls.original_owner_password = os.environ.get("OWNER_PASSWORD")
        server.DB = Path(cls.temp.name) / "test.sqlite3"
        server.USE_POSTGRES = False
        os.environ["BOT_API_KEY"] = "integration-test-bot-key"
        os.environ.pop("OWNER_USERNAME", None)
        os.environ.pop("OWNER_PASSWORD", None)
        server.setup()
        cls.cookies = {}
        with server.db_open() as db:
            for name, role in (("TicketPlayer", "player"), ("AnotherPlayer", "player"),
                               ("TicketAdmin", "admin"), ("TicketOwner", "owner")):
                salt = "00" * 16
                db.execute("INSERT INTO users(username,salt,pw,role,balance) VALUES(?,?,?,?,0)",
                           (name, salt, server.pw_hash("test-password", salt), role))
                uid = db.execute("SELECT id FROM users WHERE username=?", (name,)).fetchone()["id"]
                cls.cookies[name] = server.create_session(db, uid)
        cls.http = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.thread = threading.Thread(target=cls.http.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = "http://127.0.0.1:" + str(cls.http.server_address[1])

    @classmethod
    def tearDownClass(cls):
        cls.http.shutdown()
        cls.http.server_close()
        cls.thread.join(timeout=5)
        server.DB, server.USE_POSTGRES = cls.original_db, cls.original_pg
        for name, previous in (("BOT_API_KEY",cls.original_key),
                               ("OWNER_USERNAME",cls.original_owner_name),
                               ("OWNER_PASSWORD",cls.original_owner_password)):
            if previous is None: os.environ.pop(name, None)
            else: os.environ[name] = previous
        cls.temp.cleanup()

    @classmethod
    def request(cls, method, path, person=None, body=None, bot_key=None):
        headers = {}
        if person:
            headers["Cookie"] = "session=" + cls.cookies[person]
        if bot_key:
            headers["X-Bot-Api-Key"] = bot_key
        payload = None
        if body is not None:
            payload = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        req = Request(cls.url + path, data=payload, headers=headers, method=method)
        try:
            response = urlopen(req, timeout=5)
        except HTTPError as error:
            response = error
        with response:
            return response.status, json.loads(response.read().decode())

    def test_one_time_signup_invite(self):
        server.setup()  # Backfill players created before invites were available.
        def profile():
            return self.request("GET", "/api/me", "TicketPlayer")[1]["user"]

        before = profile()
        code = before["invite_code"]
        self.assertRegex(code, r"^(?=.*[A-Z])(?=.*[0-9])[A-Z0-9]{8}$")
        def register(name):
            return self.request("POST", "/api/register", body={
                "username": name, "password": "test-password", "invite_code": code
            })[0]

        self.assertEqual(register("TicketPlayer"), 409)
        with ThreadPoolExecutor(max_workers=2) as pool:
            statuses = list(pool.map(register, ["InviteOne", "InviteTwo"]))
        self.assertCountEqual(statuses, [200, 400])
        self.assertEqual(profile()["balance"], before["balance"] + 500_000)
        self.assertTrue(profile()["invite_used"])
        with server.db_open() as db:
            players = db.execute("""SELECT balance,code FROM users JOIN invites ON owner_id=id
                                    WHERE username IN ('InviteOne','InviteTwo')""").fetchall()
        self.assertEqual(len(players), 1)
        self.assertEqual(players[0]["balance"], 100_000)
        self.assertNotEqual(players[0]["code"], code)

    def test_profile_redemption_and_legacy_code(self):
        server.setup()
        def code(person):
            return self.request("GET", "/api/me", person)[1]["user"]["invite_code"]
        def redeem(person, value):
            return self.request("POST", "/api/invites/redeem", person, {"invite_code": value})[0]
        with server.db_open() as db:
            db.execute("UPDATE invites SET code='00134567' WHERE owner_id=(SELECT id FROM users WHERE username='TicketAdmin')")
        server.setup()
        self.assertEqual(code("TicketAdmin"), "AAB34567")
        self.assertEqual(redeem("TicketAdmin", "00134567"), 400)
        self.assertEqual(redeem("AnotherPlayer", "aab34567"), 200)
        self.assertEqual(redeem("TicketOwner", "00134567"), 400)
        self.assertEqual(redeem("AnotherPlayer", code("TicketOwner")), 400)
        self.assertEqual(redeem("TicketAdmin", code("TicketOwner")), 200)

    def test_private_thread_and_anonymous_staff_replies(self):
        code, created = self.request("POST", "/api/tickets", "TicketPlayer",
                                     {"kind":"support","amount":0,
                                      "message":"[COMPLAINT] My game did not load correctly"})
        self.assertEqual(code, 200)
        ticket_id = created["ticket_id"]
        path = "/api/ticket/messages?id=" + str(ticket_id)
        self.assertEqual(self.request("GET", path, "AnotherPlayer")[0], 403)
        self.assertEqual(self.request("POST", "/api/ticket/message", "AnotherPlayer",
                                      {"id":ticket_id,"message":"Intrusion"})[0],403)
        self.assertEqual(self.request("POST", "/api/ticket/message", "TicketAdmin",
                                      {"id":ticket_id,"message":"We are checking"})[0],200)
        self.assertEqual(self.request("POST", "/api/ticket/message", "TicketOwner",
                                      {"id":ticket_id,"message":"Please send the round number"})[0],200)
        self.assertEqual(self.request("POST", "/api/ticket/message", "TicketPlayer",
                                      {"id":ticket_id,"message":"Round 123"})[0],200)
        status, received = self.request("GET", path, "TicketPlayer")
        self.assertEqual(status,200)
        self.assertEqual([m["author"] for m in received["messages"]],
                         ["Admin","Admin","Player"])
        serialized=json.dumps(received)
        self.assertNotIn("TicketAdmin",serialized)
        self.assertNotIn("TicketOwner",serialized)
        self.assertNotIn("sender_id",serialized)
        self.assertNotIn("owner",serialized.lower())
        status,list_response=self.request("GET","/api/tickets","TicketPlayer")
        self.assertEqual(status,200)
        self.assertNotIn("handled",list_response["tickets"][0])

    def test_bot_balance_is_fresh_and_staff_only(self):
        import time
        state = server.BOT_POLL_STATE.copy()
        try:
            server.BOT_POLL_STATE["last_seen"] = time.monotonic()
            path = "/api/bot/balance"
            payload = {"amount": "83247150"}
            self.assertEqual(self.request("POST", path, body=payload)[0], 401)
            self.assertEqual(self.request("POST", path, body=payload, bot_key=os.environ["BOT_API_KEY"])[0], 200)
            for person in (None, "TicketPlayer"):
                self.assertNotIn("bot_balance", self.request("GET", "/api/bot/status", person)[1])
            for person in ("TicketAdmin", "TicketOwner"):
                self.assertEqual(self.request("GET", "/api/bot/status", person)[1]["bot_balance"], "83247150")
            server.BOT_POLL_STATE["balance"] = (time.monotonic()-90, "83247150")
            self.assertIsNone(self.request("GET", "/api/bot/status", "TicketAdmin")[1]["bot_balance"])
        finally:
            server.BOT_POLL_STATE.clear()
            server.BOT_POLL_STATE.update(state)

    def test_cmd_is_read_only_and_role_restricted(self):
        path="/api/staff/console"
        self.assertEqual(self.request("GET",path,"TicketPlayer")[0],403)
        self.assertEqual(self.request("GET",path,"TicketAdmin")[0],200)
        self.assertEqual(self.request("GET",path,"TicketOwner")[0],200)
        self.assertEqual(self.request("POST","/api/bot/console","TicketPlayer",
                                      {"lines":[{"text":"should not work"}]})[0],401)
        status,response=self.request("POST","/api/bot/console",None,
            {"lines":[{"level":"info","text":"DONUT ROYALE BOT ONLINE"},
                      {"level":"warn","text":"BOT_API_KEY=do-not-expose"}]},
            bot_key="integration-test-bot-key")
        self.assertEqual(status,200)
        self.assertEqual(response["stored"],1)
        _,logs=self.request("GET",path,"TicketAdmin")
        self.assertTrue(any("BOT ONLINE" in row["line"] for row in logs["lines"]))
        self.assertFalse(any("do-not-expose" in row["line"] for row in logs["lines"]))


if __name__ == "__main__":
    unittest.main()
