"""Runs migrations/0001_init.sql on a throw-away PostgreSQL (pip install pgserver psycopg2-binary pytest) with a
minimal stand-in for Supabase's auth/storage schemas, and checks Row Level Security and the plan protection."""
from __future__ import annotations

import pathlib
import tempfile
import uuid

import psycopg2
import pgserver
import pytest

SQL = (pathlib.Path(__file__).resolve().parents[1] / "migrations" / "0001_init.sql").read_text()

STUB = """
create role anon nologin; create role authenticated nologin; create role service_role nologin bypassrls;
create schema auth;
create table auth.users (id uuid primary key default gen_random_uuid(), email text);
create function auth.uid() returns uuid language sql stable as $$
  select nullif(current_setting('request.jwt.claim.sub', true), '')::uuid $$;
create schema storage;
create table storage.buckets (id text primary key, name text, public boolean);
grant usage on schema public, auth to anon, authenticated, service_role;
grant all on all tables in schema public to service_role;
"""


@pytest.fixture(scope="module")
def db():
    d = tempfile.mkdtemp()
    srv = pgserver.get_server(d, cleanup_mode="stop")
    conn = psycopg2.connect(srv.get_uri())
    conn.autocommit = True
    cur = conn.cursor()
    cur.execute(STUB)
    cur.execute(SQL)
    yield conn
    conn.close()
    srv.cleanup()


def as_user(conn, uid):
    cur = conn.cursor()
    cur.execute("reset role")
    if uid:
        cur.execute("set role authenticated")
        cur.execute("select set_config('request.jwt.claim.sub', %s, false)", (str(uid),))
    else:
        cur.execute("set role anon")
    return cur


def admin(conn):
    cur = conn.cursor()
    cur.execute("reset role")
    return cur


def new_user(conn, plan="free"):
    cur = admin(conn)
    uid = uuid.uuid4()
    cur.execute("insert into auth.users (id, email) values (%s, %s)", (str(uid), f"{uid}@x.test"))
    cur.execute("update public.profiles set plan = %s where user_id = %s", (plan, str(uid)))
    return uid


def test_profile_is_created_on_signup(db):
    uid = new_user(db)
    cur = as_user(db, uid)
    cur.execute("select plan from public.profiles")
    assert cur.fetchall() == [("free",)]


def test_browser_cannot_change_its_plan_or_see_others(db):
    a, b = new_user(db), new_user(db, "pro")
    cur = as_user(db, a)
    with pytest.raises(psycopg2.Error):
        cur.execute("update public.profiles set plan = 'pro' where user_id = %s", (str(a),))
    cur = as_user(db, a)
    cur.execute("update public.profiles set display_name = 'Ann' where user_id = %s", (str(a),))
    assert cur.rowcount == 1
    cur.execute("update public.profiles set display_name = 'Hacked' where user_id = %s", (str(b),))
    assert cur.rowcount == 0  # not visible to the policy
    cur.execute("select count(*) from public.profiles")
    assert cur.fetchone() == (1,)
    with pytest.raises(psycopg2.Error):
        as_user(db, a).execute("insert into public.profiles (user_id) values (gen_random_uuid())")
    with pytest.raises(psycopg2.Error):
        as_user(db, None).execute("select * from public.profiles")  # anonymous: no access


def test_replace_marks_is_gated_and_sanitised(db):
    free, basic = new_user(db), new_user(db, "basic")
    with pytest.raises(psycopg2.Error) as e:
        as_user(db, free).execute("select public.replace_marks('{}'::jsonb)")
    assert "Basic and Pro" in str(e.value)

    cur = as_user(db, basic)
    cur.execute("""select public.replace_marks(%s::jsonb)""", ("""{
      "pw_abc123": {"starred": true, "subscribed": true, "want_covers": ["B", "C"], "user_note": "  hi  ", "evil": 1},
      "pw_def456": {"starred": false},
      "../etc": {"starred": true}
    }""",))
    assert cur.fetchone()[0] == {"pw_abc123": {"starred": True, "subscribed": True, "want_covers": ["B", "C"], "user_note": "hi"}}
    cur.execute("select comic_id from public.marks")
    assert cur.fetchall() == [("pw_abc123",)]
    cur.execute("select public.replace_marks('{}'::jsonb)")
    cur.execute("select count(*) from public.marks")
    assert cur.fetchone() == (0,)
    with pytest.raises(psycopg2.Error):
        as_user(db, basic).execute("insert into public.marks (user_id, comic_id, data) values (auth.uid(), 'pw_abc123', '{}')")
    with pytest.raises(psycopg2.Error):
        as_user(db, None).execute("select public.replace_marks('{}'::jsonb)")


def test_marks_are_private(db):
    a, b = new_user(db, "basic"), new_user(db, "basic")
    as_user(db, a).execute("""select public.replace_marks('{"pw_aaaaaa": {"starred": true}}'::jsonb)""")
    cur = as_user(db, b)
    cur.execute("select count(*) from public.marks")
    assert cur.fetchone() == (0,)


def test_alerts_tables_are_read_only_for_the_browser_except_read_flag(db):
    a, b = new_user(db, "pro"), new_user(db, "pro")
    cur = admin(db)
    cur.execute("insert into public.alert_events (user_id, kind, comic_id, title, message) values (%s, 'hype', 'pw_1', 'T', 'M')", (str(a),))
    cur.execute("insert into public.favorites (user_id, type, name, name_fold) values (%s, 'creators', 'Tom King', 'tom king')", (str(a),))
    cur.execute("insert into public.alert_rules (user_id, kind, threshold) values (%s, 'hype', 8)", (str(a),))

    cur = as_user(db, a)
    cur.execute("update public.alert_events set read_at = now()")
    assert cur.rowcount == 1
    with pytest.raises(psycopg2.Error):
        as_user(db, a).execute("update public.alert_events set title = 'x'")
    for stmt in ("insert into public.favorites (user_id, type, name, name_fold) values (auth.uid(), 'creators', 'Xx', 'xx')",
                 "delete from public.favorites", "update public.alert_rules set threshold = 1",
                 "insert into public.alert_rules (user_id, kind, threshold) values (auth.uid(), 'art', 5)"):
        with pytest.raises(psycopg2.Error):
            as_user(db, a).execute(stmt)

    cur = as_user(db, b)
    for t in ("alert_events", "favorites", "alert_rules"):
        cur.execute(f"select count(*) from public.{t}")
        assert cur.fetchone() == (0,), t


def test_deleting_the_auth_user_removes_all_data(db):
    a = new_user(db, "pro")
    cur = admin(db)
    cur.execute("insert into public.favorites (user_id, type, name, name_fold) values (%s, 'creators', 'Tom King', 'tom king')", (str(a),))
    cur.execute("delete from auth.users where id = %s", (str(a),))
    cur.execute("select (select count(*) from public.profiles where user_id = %s), (select count(*) from public.favorites where user_id = %s)", (str(a), str(a)))
    assert cur.fetchone() == (0, 0)


def test_dataset_bucket_is_private(db):
    cur = admin(db)
    cur.execute("select public from storage.buckets where id = 'datasets'")
    assert cur.fetchone() == (False,)
