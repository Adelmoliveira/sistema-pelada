"""Authoritative user-profile assignments and active-session selection."""

VALID_PROFILES = (
    "manager", "staff", "client", "infra", "maintenance", "display",
    "football_manager",
)


def assigned_profiles(db, user_id, *, active_user_only=True):
    active = " AND u.active=1" if active_user_only else ""
    rows = db.execute(
        """SELECT up.profile FROM user_profiles up
           JOIN users u ON u.id=up.user_id
           WHERE up.user_id=?""" + active + " ORDER BY up.profile",
        (user_id,),
    ).fetchall()
    return [row["profile"] for row in rows]


def replace_profiles(db, user_id, profiles):
    selected = tuple(dict.fromkeys(profiles))
    if not selected or any(profile not in VALID_PROFILES for profile in selected):
        raise ValueError("Selecione ao menos um perfil válido.")
    target = db.execute("SELECT id,role,active FROM users WHERE id=?", (user_id,)).fetchone()
    if not target:
        raise ValueError("Usuário não encontrado.")
    db.execute("DELETE FROM user_profiles WHERE user_id=?", (user_id,))
    for profile in selected:
        db.execute("INSERT INTO user_profiles(user_id,profile) VALUES(?,?) RETURNING user_id", (user_id, profile))
    # Keep the legacy column as a stable default and compatibility projection.
    legacy = target["role"] if target["role"] in selected else selected[0]
    db.execute("UPDATE users SET role=? WHERE id=?", (legacy, user_id))
    return legacy
