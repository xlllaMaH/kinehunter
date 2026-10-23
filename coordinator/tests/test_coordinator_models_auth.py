from coordinator.db.models import Base, Role, User, UserRole
from coordinator.domain.enums import RoleName
from sqlalchemy import Boolean, CheckConstraint, UniqueConstraint
from sqlalchemy.dialects import postgresql


def check_sql(model: type[User] | type[Role]) -> dict[str, str]:
    return {
        c.name: str(
            c.sqltext.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
        )
        for c in model.__table__.constraints
        if isinstance(c, CheckConstraint) and c.name
    }


def uniques(model: type[User] | type[Role] | type[UserRole]) -> list[tuple[str, list[str]]]:
    return [
        (c.name, [col.name for col in c.columns])
        for c in model.__table__.constraints
        if isinstance(c, UniqueConstraint)
    ]


def test_tables_are_registered() -> None:
    assert {"users", "roles", "user_roles"} <= set(Base.metadata.tables)


def test_user_columns_and_defaults() -> None:
    table = User.__table__
    for name in ("username", "password_hash", "is_active"):
        assert table.c[name].nullable is False, name
    assert table.c.last_login_at.nullable is True
    assert table.c.last_login_at.type.timezone is True
    assert isinstance(table.c.is_active.type, Boolean)
    assert table.c.is_active.default.arg is True


def test_user_has_no_plain_password_column() -> None:
    assert "password" not in User.__table__.c
    assert "password_hash" in User.__table__.c


def test_username_is_unique_lowercase_and_not_empty() -> None:
    assert uniques(User) == [("uq_users_username", ["username"])]
    sql = check_sql(User)
    assert sql["ck_users_username_lowercase"] == "username = lower(username)"
    assert sql["ck_users_username_not_empty"] == "length(username) > 0"


def test_role_names_are_restricted_to_known_roles() -> None:
    assert uniques(Role) == [("uq_roles_name", ["name"])]
    text = check_sql(Role)["ck_roles_role_name"]
    for role in RoleName:
        assert f"'{role.value}'" in text


def test_user_roles_pair_is_unique_and_cascades() -> None:
    assert uniques(UserRole) == [("uq_user_roles_user_id_role_id", ["user_id", "role_id"])]
    fks = {fk.parent.name: fk for fk in UserRole.__table__.foreign_keys}
    assert (fks["user_id"].target_fullname, fks["user_id"].ondelete) == ("users.id", "CASCADE")
    assert (fks["role_id"].target_fullname, fks["role_id"].ondelete) == ("roles.id", "CASCADE")
