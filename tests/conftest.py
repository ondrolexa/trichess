import os

# Must be set before webapp is ever imported (here, or by any test module —
# conftest.py always loads first). webapp.main's module-level
# `db = SQLAlchemy(app)` reads SQLALCHEMY_DATABASE_URI once at import time
# and permanently caches the resulting engine on the app object; setting it
# later via flask_app.config.update() (as the `app` fixture below still also
# does, for clarity/defense-in-depth) has NO effect on which engine is
# actually used — flask-sqlalchemy's own docs: "changes to application
# config after this call will not be reflected." Without this env var, every
# test run against the `app`/`client` fixtures was silently creating and
# dropping tables against the real instance/trichess.db.
# TEST_DATABASE_URL opts the whole suite into a real (throwaway) PostgreSQL
# database instead — CI runs it both ways. Its name must contain "test".
TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "sqlite:///:memory:")
os.environ["SQLALCHEMY_DATABASE_URI"] = TEST_DATABASE_URL
# Rate-limit counters in memory, never in a real Redis; reset per test below.
os.environ["RATELIMIT_STORAGE_URI"] = "memory://"
# webapp.configuration refuses to start without signing keys outside debug.
os.environ.setdefault("FLASK_SECRET_KEY", "test-secret-key-not-for-production-use")
os.environ.setdefault("JWT_SECRET_KEY", "test-jwt-secret-key-not-for-production-use")

import fakeredis
import pytest
import werkzeug.security
from rq import Queue

from engine import Board, GameAPI, Player

# Tests only: scrypt is deliberately slow and every app fixture hashes several
# passwords. Changing the default (not the name) also reaches modules that
# imported the function directly; check_password_hash reads the method from
# the stored hash.
werkzeug.security.generate_password_hash.__defaults__ = ("pbkdf2:sha256:1", 16)


def pytest_xdist_auto_num_workers(config):
    """Run in one process on PostgreSQL: parallel workers would share the test
    database and drop each other's tables (so don't pass -n there either).
    Each worker's SQLite :memory: database is its own."""
    return 0 if os.environ.get("TEST_DATABASE_URL") else None


@pytest.fixture(autouse=True)
def fake_rq_queues(monkeypatch):
    """Swap every RQ queue for a fakeredis-backed one for every test, so
    view/api tests that go through maybe_trigger_bot()/post_notification()/
    send_email() never need a real Redis server. Tests that exercise the
    bot's actual move/vote should call botplayer.run_bot_move() directly
    rather than relying on a worker to drain the queue.

    notification_queue is imported ("from webapp.notifications import
    notification_queue") into both webapp.main and webapp.email, each
    binding its own copy of the reference — patching
    webapp.notifications.notification_queue alone wouldn't reach either of
    them, since post_notification()/send_email() look the name up in their
    own defining module's globals, not notifications.py's.

    webapp.events._redis is patched too (a plain Redis client used for
    pub/sub, not an RQ Queue) so GameBoard.post()'s publish_board_move()
    call never dials a real Redis during tests. Unlike the queues above,
    only one patch site is needed here — webapp.api imports the
    publish_board_move *function*, which reads _redis from its own
    (events.py) module globals at call time, not a copied reference.
    """
    from webapp import botplayer, email, events, main, notifications

    fake_bot_queue = Queue("bot", connection=fakeredis.FakeStrictRedis())
    monkeypatch.setattr(botplayer, "bot_queue", fake_bot_queue)

    fake_notification_queue = Queue(
        "notifications", connection=fakeredis.FakeStrictRedis()
    )
    monkeypatch.setattr(notifications, "notification_queue", fake_notification_queue)
    monkeypatch.setattr(main, "notification_queue", fake_notification_queue)
    monkeypatch.setattr(email, "notification_queue", fake_notification_queue)

    monkeypatch.setattr(
        events, "_redis", fakeredis.FakeStrictRedis(decode_responses=True)
    )


@pytest.fixture
def app():
    """Flask app configured for testing, with a fresh in-memory DB per test."""
    from webapp import app as flask_app
    from webapp import db

    flask_app.config.update(
        TESTING=True,
        DEBUG=True,
        SQLALCHEMY_DATABASE_URI=TEST_DATABASE_URL,
        WTF_CSRF_ENABLED=False,
        # Config picks https outside DEBUG (read from env at import, so CI
        # without .env gets it). The test client then sends https requests,
        # and Flask-WTF's SSL-strict check rejects them for lacking a Referer.
        PREFERRED_URL_SCHEME="http",
        # Never let tests touch the real SMTP/notification services configured in .env.
        MAIL_SERVER="",
    )
    flask_app.debug = True
    with flask_app.app_context():
        # Defense-in-depth: refuse to run against anything but an in-memory
        # db or an explicitly opted-in *test* database, so a future
        # regression here fails loudly instead of silently wiping the real
        # database again (see the os.environ note above).
        url = db.engine.url
        assert url.database == ":memory:" or (
            url.render_as_string(hide_password=False) == TEST_DATABASE_URL
            and "test" in (url.database or "")
        ), (
            "Test fixture is NOT bound to an in-memory or *test* database "
            f"(got {url!r}) — refusing to run create_all()/drop_all() "
            "to avoid wiping real data."
        )
        db.create_all()
        from webapp.main import limiter

        limiter.reset()
        yield flask_app
        db.session.remove()
        db.drop_all()


@pytest.fixture
def client(app):
    return app.test_client()


@pytest.fixture
def game() -> GameAPI:
    return GameAPI(view_pid=0)


@pytest.fixture
def game_with_one_move() -> GameAPI:
    ga = GameAPI(view_pid=0)
    ga.make_move(152, 142)
    return ga


@pytest.fixture
def slog1():
    return "BNDLGCICNILICOFMCGCIOCLDGNILCFEGLIKJGOKGBGDINFMFKGCKDIHGOGIJDNEMDEIJNBLBBOCMIJKIODNFFOGLKIGIOHKLINJMGIGDOBKDEODNGBIDNEJGCNELIDOANFMECKALOAIDMEHODOCNBHBJHOMEDLEKBJALNALCCMDKAHCHMELEAODOHGLENDLEDKFJCIDINCMDCNAOFCGEKJJKDNDIAIBIKDHADIDFEDFCKLKHDFLBCHKHOFNDFMHJEGGHJGKHAOCNICJCKHGDDODEFCGDLDOCDEHAJCLB"


@pytest.fixture
def slog2():
    return "GNGLCGDGNBMBFNGMBHBINFLHDNDMGCHCNIMIBNBLDGEGMBLCGLGKBICILCKDGMGLCIDINDMEHNJLDFFFNAMABOFMAIBIOAAOGOEMBGAINCMCCNCLsXAXsXXAsDXX"


@pytest.fixture
def slog3():
    return "GNGLCGDGNBMBFNGMBHBINFLHDNDMGCHCNIMIBNBLDGEGMBLCGLGKBICILCKDGMGLCIDINDMEHNJLDFFFNAMABOFMAIBIOAAOGOEMBGAI"


@pytest.fixture
def slog4():
    return "FOEMFDHDNGLIDNDLGBEFNBMBINJMBHBJNHLHGOHMCGCHOFMIGNGMDFDGNDLFEOGNDGEGOCLEENGJEEGGMIJJHMEJFCDFNFMFGNFMCFFELFKGHNHMEDGBNALABOIAGBHAKGJHFMDKEFFGLHKIDKGNFGIAOGMHGNGOHDHEODKDGOMI"


@pytest.fixture
def board():
    return Board()


@pytest.fixture
def player0():
    return Player(0)


@pytest.fixture
def player1():
    return Player(1)


@pytest.fixture
def player2():
    return Player(2)
