import tempfile
import unittest
from pathlib import Path

from werkzeug.security import generate_password_hash

from app import app
from src.db import get_db, initialize_sqlite_database


class MultipleUserProfilesTest(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        app.config.update(
            TESTING=True,
            WTF_CSRF_ENABLED=False,
            DATABASE_URL=None,
            DATABASE=str(Path(self.tempdir.name) / "profiles.db"),
            SECRET_KEY="profiles-test",
        )
        initialize_sqlite_database(app.config["DATABASE"])
        with app.app_context():
            db = get_db()
            player = db.execute(
                "INSERT INTO players(name,war_name,active) VALUES('Peladeiro','Peladeiro',1)"
            ).lastrowid
            self.user_id = db.execute(
                """INSERT INTO users(username,name,password_hash,role,player_id)
                   VALUES(?,?,?,'client',?)""",
                ("multiplo", "Usuário Múltiplo", generate_password_hash("senha-segura"), player),
            ).lastrowid
            db.execute("INSERT INTO user_profiles(user_id,profile) VALUES(?,'client')", (self.user_id,))
            db.execute("INSERT INTO user_profiles(user_id,profile) VALUES(?,'football_manager')", (self.user_id,))
            db.commit()
        self.client = app.test_client()

    def login_session(self, role="client"):
        with self.client.session_transaction() as session:
            session["user_id"] = self.user_id
            session["active_role"] = role

    def test_switches_only_to_assigned_profile_without_new_login(self):
        self.login_session()
        response = self.client.post("/perfil/alternar", data={"profile": "football_manager"})
        self.assertEqual(response.status_code, 303)
        self.assertIn("/futebol/sumulas", response.headers["Location"])
        with self.client.session_transaction() as session:
            self.assertEqual(session["active_role"], "football_manager")

        forbidden = self.client.post("/perfil/alternar", data={"profile": "manager"})
        self.assertEqual(forbidden.status_code, 403)

    def test_removed_profile_is_invalidated_on_next_request(self):
        self.login_session("football_manager")
        with app.app_context():
            db = get_db()
            db.execute(
                "DELETE FROM user_profiles WHERE user_id=? AND profile='football_manager'",
                (self.user_id,),
            )
            db.commit()
        response = self.client.get("/futebol/estatisticas")
        self.assertEqual(response.status_code, 302)
        with self.client.session_transaction() as session:
            self.assertEqual(session["active_role"], "client")

    def test_football_manager_gets_management_but_not_finance(self):
        self.login_session("football_manager")
        self.assertEqual(self.client.get("/futebol/estatisticas").status_code, 200)
        finance = self.client.get("/finance")
        self.assertEqual(finance.status_code, 302)

    def test_single_profile_has_no_switcher(self):
        with app.app_context():
            db = get_db()
            db.execute(
                "DELETE FROM user_profiles WHERE user_id=? AND profile='football_manager'",
                (self.user_id,),
            )
            db.commit()
        self.login_session("client")
        page = self.client.get("/minha-conta").get_data(as_text=True)
        self.assertNotIn('id="active-profile"', page)

    def test_manager_assigns_multiple_profiles_and_cannot_remove_all(self):
        with app.app_context():
            db = get_db()
            manager = db.execute(
                "INSERT INTO users(username,name,password_hash,role) VALUES('admin','Admin','hash','manager')"
            ).lastrowid
            db.execute("INSERT INTO user_profiles(user_id,profile) VALUES(?,'manager')", (manager,))
            db.commit()
        with self.client.session_transaction() as session:
            session["user_id"] = manager
            session["active_role"] = "manager"
        response = self.client.post(
            f"/users/{self.user_id}/edit",
            data={
                "name": "Usuário Múltiplo", "username": "multiplo",
                "profiles": ["client", "football_manager"],
            },
        )
        self.assertEqual(response.status_code, 302)
        with app.app_context():
            profiles = get_db().execute(
                "SELECT profile FROM user_profiles WHERE user_id=? ORDER BY profile", (self.user_id,)
            ).fetchall()
            self.assertEqual([row["profile"] for row in profiles], ["client", "football_manager"])

        self.client.post(
            f"/users/{self.user_id}/edit",
            data={"name": "Usuário Múltiplo", "username": "multiplo", "profiles_form": "1"},
        )
        with app.app_context():
            count = get_db().execute(
                "SELECT COUNT(*) FROM user_profiles WHERE user_id=?", (self.user_id,)
            ).fetchone()[0]
            self.assertEqual(count, 2)

    def test_sqlite_initialization_backfills_legacy_role(self):
        with app.app_context():
            db = get_db()
            db.execute("DELETE FROM user_profiles WHERE user_id=?", (self.user_id,))
            db.commit()
        initialize_sqlite_database(app.config["DATABASE"])
        with app.app_context():
            row = get_db().execute(
                "SELECT profile FROM user_profiles WHERE user_id=?", (self.user_id,)
            ).fetchone()
            self.assertEqual(row["profile"], "client")


if __name__ == "__main__":
    unittest.main()
