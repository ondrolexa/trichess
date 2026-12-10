"""
When models change, update migrations
# DEVELOPMENT (against the dev PostgreSQL from docker-compose.dev.yml)
flask --app=webapp db migrate -m "Added user verification status"
flask --app=webapp db upgrade

# PRODUCTION
Rerun flask --app=webapp db upgrade with production database
(Revisions before the PostgreSQL switch are SQLite-era; databases are created
from the models or a dump and stamped at head, never replayed from base.)
"""

import functools
import logging
import secrets
from collections import defaultdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from flask import abort, flash, g, jsonify, redirect, request, url_for
from flask import render_template as real_render_template
from flask_jwt_extended import (
    create_access_token,
    create_refresh_token,
    get_current_user,
    get_jwt,
    jwt_required,
)
from flask_login import current_user, login_required, login_user, logout_user
from markupsafe import Markup
from werkzeug.exceptions import HTTPException
from werkzeug.security import check_password_hash, generate_password_hash

from engine import slog_summary
from webapp import ratings as rating_rules
from webapp.analytics import (
    PREF_PARAMS,
    board_context,
    ga_config,
    minutes_since,
    track_event,
)
from webapp.api import blueprint as api
from webapp.botplayer import maybe_trigger_bot
from webapp.email import (
    send_account_exists_email,
    send_contact_email,
    send_password_reset_email,
    send_verification_email,
)
from webapp.forms import (
    ContactForm,
    ForgotPasswordForm,
    LoginForm,
    NewGameForm,
    PasswordForm,
    ProfileForm,
    RegistrationForm,
    ResetPasswordForm,
)
from webapp.log import GAME
from webapp.main import __version__ as webapp_version
from webapp.main import app, csrf, db, jwt, limiter, lm, post_notification
from webapp.maintenance import is_maintenance, set_maintenance
from webapp.models import (
    GameStatus,
    Log,
    RatingHistory,
    Score,
    TriBoard,
    User,
    delete_board,
    score_outcome,
    utcnow_naive,
)
from webapp.ratings import (
    INACTIVE,
    RATED,
    UNRATED,
    get_user_rating_history,
    profile_rating_text,
    rated_game_rows,
    rating_display,
    rating_status,
    rating_statuses,
    rebuild_ratings,
)
from webapp.styles import load_style
from webapp.token import (
    password_fingerprint,
    verify_password_reset_token,
    verify_verification_token,
)

logger = logging.getLogger(__name__)


@app.template_filter("strftime")
def _jinja2_filter_datetime(date, fmt="%b %d, %Y %H:%M:%S"):
    utc = date.replace(tzinfo=ZoneInfo("UTC"))
    native = utc.astimezone(ZoneInfo("Europe/Prague"))
    return native.strftime(fmt)


@app.template_filter("deltatime")
def _jinja2_filter_timedelta(date):
    delta = datetime.now(tz=ZoneInfo("UTC")) - date.replace(tzinfo=ZoneInfo("UTC"))
    seconds = max(0, round(delta.total_seconds()))
    return f"{timedelta(seconds=seconds)} ago"


@app.template_filter("rating_label")
def _jinja2_filter_rating_label(user, statuses):
    """A player's rating for lists next to their name: the number ("?" while
    provisional), or "unrated". `statuses` is ratings.rating_statuses()."""
    if user.is_bot:
        return Markup('<span title="Bots play unrated games">bot</span>')
    text, title = rating_display(
        user.rating, statuses.get(user.id) or rating_status([])
    )
    return Markup('<span title="{}">{}</span>').format(title, text) if title else text


@app.template_filter("rating_suffix")
def _jinja2_filter_rating_suffix(user, statuses):
    """ " (541)" to append to a name, "" for an unrated player or a bot: the
    games list shows just the name for them."""
    if user.is_bot:
        return ""
    status = statuses.get(user.id) or rating_status([])
    if status.status == UNRATED:
        return ""
    text, title = rating_display(user.rating, status)
    if not title:
        return f" ({text})"
    return Markup(' (<span title="{}">{}</span>)').format(title, text)


def _seated_statuses(games):
    """Rating statuses of everyone seated in `games`, in one query."""
    ids = {pid for game in games for pid in game.player_ids if pid is not None}
    return rating_statuses(ids)


def render_template(*args, **kwargs):
    navailable = TriBoard.query.filter_by(status=GameStatus.WAITING).count()
    logged_in = g.user is not None and g.user.is_authenticated
    theme = load_style("themes", g.user.theme if logged_in else "default")
    if "board" not in kwargs:
        kwargs["board"] = False
    ga_game = kwargs.pop("ga_game", None)

    return real_render_template(
        *args,
        **kwargs,
        navailable=navailable,
        theme=theme,
        version=webapp_version,
        ga_config=ga_config(ga_game),
        maintenance=is_maintenance(),
        contact_enabled=contact_enabled(),
    )


@jwt.expired_token_loader
def expired_token_response(jwt_header, jwt_payload):
    return jsonify({"message": "Token has expired"}), 401


@jwt.user_lookup_loader
def jwt_user(jwt_header, jwt_payload):
    """The User a token's `sub` (the user id) names; None -> 401.

    Tokens from before ids were used (a username), and tokens of removed
    users, resolve to None. Bots are inactive accounts but play via tokens.
    """
    try:
        user = db.session.get(User, int(jwt_payload["sub"]))
    except KeyError, TypeError, ValueError:
        return None
    if user is None or not (user.active or user.is_bot):
        return None
    return user


@app.route("/", methods=["GET", "POST"])
def index():
    if request.method == "POST":
        if request.form.get("action") == "login":
            return redirect(url_for("login"))
        elif request.form.get("action") == "register":
            return redirect(url_for("register"))
        else:
            return redirect(url_for("index"))
    if g.user.is_authenticated and not g.user.is_admin:
        return redirect(url_for("active_games"))
    return render_template("index.html")


@app.route("/games", methods=["GET", "POST"])
@login_required
def active_games():
    if request.method == "POST":
        _delete_bot_game(request.form.get("delete", type=int))
        return redirect(url_for("active_games"))
    user_in = TriBoard.for_player(g.user.id)
    active = (
        TriBoard.query.filter_by(status=GameStatus.ACTIVE)
        .filter(user_in)
        .order_by(TriBoard.modified_at.desc())
        .all()
    )
    # add onmove and voting attributes
    for game in active:
        summary = slog_summary(game.slog or "")
        game.onmove = summary.on_move
        game.voting = summary.voting_active
    return render_template(
        "games.html",
        games=active,
        uid=g.user.id,
        board=g.user.board,
        statuses=_seated_statuses(active),
    )


def _delete_bot_game(board_id):
    """The owner deletes an active game they play alone against 2 bots."""
    board = db.session.get(TriBoard, board_id) if board_id is not None else None
    if board is None or not board.deletable_by(g.user.id):
        flash("Game not found or can't be deleted", "error")
        return
    move_number = slog_summary(board.slog or "").move_number
    duration_minutes = minutes_since(board.started_at)
    delete_game(board)
    db.session.commit()
    flash(f"Game {board_id} deleted", "success")
    track_event(
        "bot_game_deleted",
        total_turns=move_number,
        duration_minutes=duration_minutes,
    )


GAMES_PER_PAGE = 50


def _paginate(query, arg="page"):
    return query.paginate(
        page=request.args.get(arg, 1, type=int),
        per_page=GAMES_PER_PAGE,
        error_out=False,
    )


@app.route("/archive")
@login_required
def archive():
    user_in = TriBoard.for_player(g.user.id)
    pagination = _paginate(
        TriBoard.query.filter_by(status=GameStatus.FINISHED)
        .filter(user_in)
        .order_by(TriBoard.modified_at.desc())
    )
    games = pagination.items
    scores = {
        (s.board_id, s.player_id): s.score
        for s in Score.query.filter(Score.board_id.in_([game.id for game in games]))
    }
    for game in games:
        for seat in range(3):
            player_id = game.player_ids[seat]
            setattr(game, f"player_{seat}_score", scores.get((game.id, player_id), 0.0))
        game.moves = slog_summary(game.slog or "").move_number
    if request.args.get("page", 1, type=int) == 1:
        track_event("archive_viewed", context="list")
    return render_template(
        "archive.html", games=games, pagination=pagination, board=g.user.board
    )


@app.route("/rating")
@login_required
def rating():
    """Standings: rated players ranked first, then unrated, then inactive.
    The status (ratings.rating_status) is derived from the rated games on every
    request; it never changes a rating."""
    users = {user.id: user for user in User.query.filter_by(is_bot=False)}
    # One row per player per rated game: win/coop/pass/loss counts and dates.
    counts = defaultdict(lambda: {"win": 0, "coop": 0, "pass": 0, "loss": 0})
    dates = defaultdict(list)
    for player_id, score, onmove, tag, finished in rated_game_rows():
        counts[player_id][score_outcome(score, onmove, tag)] += 1
        dates[player_id].append(finished)

    blocks = {RATED: [], UNRATED: [], INACTIVE: []}
    for user_id, finished in dates.items():
        user = users.get(user_id)
        if user is None:  # bots have no Score rows; just in case
            continue
        status = rating_status(finished)
        user.status = status
        user.played_games = status.games
        user.last_game = status.last
        user.counts = counts[user_id]
        blocks[status.status].append(user)

    def by_rating(user):
        return (-(user.rating if user.rating is not None else 0), user.username)

    rated = sorted(blocks[RATED], key=by_rating)
    for position, user in enumerate(rated, 1):
        user.position = position
    unrated = sorted(blocks[UNRATED], key=lambda u: (-u.played_games, u.username))
    inactive = sorted(blocks[INACTIVE], key=by_rating)
    return render_template(
        "rating.html",
        rated=rated,
        unrated=unrated,
        inactive=inactive,
        uid=g.user.id,
        min_games=rating_rules.RATED_MIN_GAMES,
        established=rating_rules.ESTABLISHED_GAMES,
        inactive_days=rating_rules.INACTIVE_DAYS,
        window_months=round(rating_rules.RATING_WINDOW_DAYS / 30.4),
    )


@app.route("/join", methods=["GET", "POST"])
@login_required
def available_games():
    """The lobby: games waiting for players. Each POST action flashes its
    outcome and comes back here."""
    if request.method == "POST":
        if (delete := request.form.get("delete", type=int)) is not None:
            _cancel_game(delete)
        elif (board_id := request.form.get("board", type=int)) is not None:
            _take_seat(board_id, request.form.get("seat"), request.form.get("fill_bot"))
        else:
            _create_game(NewGameForm())
        return redirect(url_for("available_games"))
    available = TriBoard.query.filter_by(status=GameStatus.WAITING).all()
    form = NewGameForm()
    return render_template(
        "available.html",
        games=available,
        player_id=g.user.id,
        form=form,
        statuses=_seated_statuses(available),
    )


def _cancel_game(board_id):
    """The owner deletes a waiting game nobody else has joined yet."""
    board = db.session.get(TriBoard, board_id)
    if (
        board is None
        or board.owner_id != g.user.id
        or board.status != GameStatus.WAITING
    ):
        return
    if any(p is not None and p != g.user.id for p in board.player_ids):
        return
    wait_minutes = minutes_since(board.created_at)
    # A plain delete: the game's log rows are kept, detached from it.
    db.session.delete(board)
    db.session.commit()
    track_event("game_cancelled", wait_minutes=wait_minutes)


def _take_seat(board_id, seat, fill_bot):
    """Seat the current player, or with *fill_bot* (owner only) a bot, in
    *seat* of a waiting game; filling the last seat starts the game."""
    board = (
        db.session.query(TriBoard)
        # Concurrent joins of the same game serialise here. FOR NO KEY
        # UPDATE: the "Game started" log row may reference it meanwhile.
        .with_for_update(key_share=True)
        .filter_by(id=board_id, status=GameStatus.WAITING)
        .first()
    )
    if board is None:
        flash("Game not found or already started", "error")
        return
    seat_str = fill_bot if fill_bot is not None else seat
    if seat_str not in ("0", "1", "2"):
        flash("Invalid seat", "error")
        return
    seat = int(seat_str)
    if board.player_ids[seat] is not None:
        flash("Seat already taken", "error")
        return
    newcomer = _newcomer(board, bot=fill_bot is not None)
    if newcomer is None:
        return
    board.assign_seat(seat, newcomer)
    if board.is_full:
        _start_game(board)
    db.session.commit()
    # game_started is sent by each player's board page (analytics.js).
    track_event("bot_seat_added" if fill_bot is not None else "game_joined", seat=seat)
    if board.status == GameStatus.ACTIVE:
        maybe_trigger_bot(board.id)


def _newcomer(board, bot):
    """Who takes the seat: a free bot account (owner only) or the current
    player. None, with a message flashed, if nobody can."""
    seated = set(board.player_ids) - {None}
    if bot:
        if board.owner_id != g.user.id:
            flash("Only the game owner can add a bot", "error")
            return None
        newcomer = (
            User.query.filter_by(is_bot=True).filter(User.id.notin_(seated)).first()
        )
        if newcomer is None:
            flash("No bot account available", "error")
        return newcomer
    # One seat per player: two seats for one user would map to a single
    # seat in the game (TriBoard.seat_of) and stall it.
    if g.user.id in seated:
        flash("You already have a seat in this game", "warning")
        return None
    return g.user


def _start_game(board):
    board.status = GameStatus.ACTIVE
    board.started_at = utcnow_naive()
    logger.log(GAME, "Game started", extra={"user_id": g.user.id, "board_id": board.id})
    # The player in seat 0 moves first.
    if not board.player_0.is_bot:
        post_notification(
            board.player_0.username,
            f"The game {board.id} just started, it's your turn",
            "Game started",
            board.id,
        )


def _create_game(form):
    """A new waiting game with the current player in the chosen seat."""
    if not form.validate_on_submit():
        return
    seat = int(form.seat.data[-1]) - 1  # "Seat 1" .. "Seat 3"
    board = TriBoard(owner_id=g.user.id)
    board.assign_seat(seat, g.user)
    db.session.add(board)
    db.session.commit()
    logger.log(GAME, "Game created", extra={"user_id": g.user.id, "board_id": board.id})
    track_event("game_created", seat=seat)
    flash("Game created successfuly!", "success")


@app.route("/play/<int:id>")
@login_required
def play(id):
    access_token = create_access_token(identity=str(g.user.id))
    user_in = TriBoard.for_player(g.user.id)
    tb = TriBoard.query.filter_by(id=id).filter(user_in).first()
    if tb:
        pieces_paths = load_style("pieces", g.user.pieces)
        template = "board_ondro.html" if g.user.board == "ondro" else "board_filio.html"
        return render_template(
            template,
            id=id,
            access_token=access_token,
            pieces_paths=pieces_paths,
            board=True,
            ga_game=board_context(tb, g.user),
        )
    else:
        flash("You have no access to this game", "error")
        return redirect(url_for("active_games"))


@app.route("/profile", methods=["GET", "POST"])
@login_required
def profile():
    form_profile = ProfileForm(
        email=g.user.email, theme=g.user.theme, board=g.user.board, pieces=g.user.pieces
    )
    form_password = PasswordForm(username=g.user.username)
    if form_profile.validate_on_submit():
        new_email = form_profile.email.data
        email_changed = new_email != g.user.email

        if email_changed:
            if User.query.filter(User.email == new_email, User.id != g.user.id).first():
                flash("Email already in use by another user.", "warning")
                return redirect(url_for("profile"))
            g.user.email = new_email
            g.user.email_verified = False
            send_verification_email(g.user)
            flash(
                "Email updated. Check your inbox to verify the new address.",
                "info",
            )

        for field in ("theme", "board", "pieces"):
            value = getattr(form_profile, field).data
            previous = getattr(g.user, field)
            if previous != value:
                track_event(
                    "pref_changed",
                    pref=PREF_PARAMS[field],
                    pref_value=value,
                    previous_value=previous or "",
                )
                setattr(g.user, field, value)
        db.session.commit()
        flash("Profile saved successfuly!", "success")
        return redirect(url_for("active_games"))
    user_in = TriBoard.for_player(g.user.id)
    active = TriBoard.query.filter_by(status=GameStatus.ACTIVE).filter(user_in).all()
    archive = TriBoard.query.filter_by(status=GameStatus.FINISHED).filter(user_in).all()
    avg = sum([t.modified_at - t.started_at for t in archive], timedelta(0))
    if avg.total_seconds() > 0:
        avg = avg / len(archive)
        avg_length = str(avg - timedelta(microseconds=avg.microseconds)) + " hours"
    else:
        avg_length = "Unknown"

    if g.user.is_admin:
        selected_user_id = request.args.get("user_id", g.user.id, type=int)
        selected_user = db.session.get(User, selected_user_id) or g.user
        selected_user_id = selected_user.id
        users = User.query.order_by(User.username).all()
        rh_raw = get_user_rating_history(selected_user_id)
    else:
        selected_user_id = g.user.id
        selected_user = g.user
        users = []
        rh_raw = get_user_rating_history(g.user.id)

    own_status = rating_statuses([g.user.id])[g.user.id]
    rh_labels = []
    rh_values = []
    for dt, r in rh_raw:
        rh_labels.append(dt.strftime("%Y-%m-%d"))
        rh_values.append(round(r, 2))

    return render_template(
        "profile.html",
        form_profile=form_profile,
        form_password=form_password,
        username=g.user.username,
        rating_text=profile_rating_text(g.user.rating, own_status),
        score=g.user.score(),
        average_score=g.user.average_score(),
        active=len(active),
        archive=len(archive),
        avg_length=avg_length,
        stats=g.user.stats(),
        rating_history_labels=rh_labels,
        rating_history_values=rh_values,
        users=users,
        selected_user=selected_user,
        selected_user_id=selected_user_id,
    )


@app.route("/profile_password", methods=["GET", "POST"])
@login_required
def password():
    form_profile = ProfileForm(email=g.user.email, theme=g.user.theme)
    form_password = PasswordForm(username=g.user.username)
    if form_password.validate_on_submit():
        if check_password_hash(g.user.password, form_password.password.data):
            g.user.password = generate_password_hash(form_password.password_new.data)
            db.session.commit()
            # New session id for this browser; every other session ends.
            login_user(g.user)
            flash("Password changed successfuly!", "success")
        return redirect(url_for("active_games"))
    return render_template(
        "profile.html",
        form_profile=form_profile,
        form_password=form_password,
        username=g.user.username,
        score=g.user.score(),
    )


@app.route("/help")
def help():
    return render_template("help.html")


# === Admin section ===


def admin_required(view):
    """Admin-only route (the admin is user id 1). Others get a message and
    their games for a page, 403 for a form post. Put it under @login_required.
    """

    @functools.wraps(view)
    def wrapper(*args, **kwargs):
        if g.user.is_admin:
            return view(*args, **kwargs)
        if request.method != "GET":
            abort(403)
        flash("You are not admin.", "error")
        return redirect(url_for("active_games"))

    return wrapper


def delete_game(board):
    """Delete a game with everything that references it. A rated game's
    points and rating changes go with it: ratings are recomputed. The caller
    commits."""
    if delete_board(board):
        rebuild_ratings()


def remove_user(user):
    """Remove an account. One with games is anonymised instead of deleted, so
    games, scores and ratings stay consistent: its name, email and password
    are scrubbed and it can never log in again. It leaves the games still
    waiting for players (a game it waited in alone is deleted). The caller
    commits."""
    for board in TriBoard.query.filter_by(status=GameStatus.WAITING).filter(
        TriBoard.for_player(user.id)
    ):
        board.clear_seat(board.seat_of(user.id))
        others = [p for p in board.player_ids if p is not None]
        if not others:
            delete_game(board)
        elif board.owner_id == user.id:
            board.owner_id = others[0]
    db.session.flush()
    in_games = (
        TriBoard.query.filter(
            TriBoard.for_player(user.id) | (TriBoard.owner_id == user.id)
        ).count()
        or Score.query.filter_by(player_id=user.id).count()
        or RatingHistory.query.filter_by(user_id=user.id).count()
    )
    if in_games:
        # Brackets and spaces fail RegistrationForm's username rule, so no
        # one can have registered this name first.
        user.username = f"[deleted {user.id}]"
        user.email = None
        user.email_verified = False
        user.password = generate_password_hash(secrets.token_hex(32))
        user.active = False
    else:
        Log.query.filter_by(user_id=user.id).delete()
        db.session.delete(user)


@app.route("/admin-games", methods=["GET", "POST"])
@login_required
@admin_required
def admin_games():
    if request.method == "POST":
        delete = request.form.get("delete", type=int)
        board = db.session.get(TriBoard, delete) if delete is not None else None
        if board is not None:
            delete_game(board)
            db.session.commit()
        return redirect(url_for("admin_games"))
    available = (
        TriBoard.query.filter_by(status=GameStatus.WAITING)
        .order_by(TriBoard.modified_at.desc())
        .all()
    )
    active_pages = _paginate(
        TriBoard.query.filter_by(status=GameStatus.ACTIVE).order_by(
            TriBoard.modified_at.desc()
        ),
        "active_page",
    )
    archive_pages = _paginate(
        TriBoard.query.filter_by(status=GameStatus.FINISHED).order_by(
            TriBoard.modified_at.desc()
        ),
        "archive_page",
    )
    # add onmove attribute
    for game in active_pages.items + archive_pages.items:
        game.onmove = slog_summary(game.slog or "").on_move
    return render_template(
        "admin-games.html",
        available=available,
        active=active_pages.items,
        archive=archive_pages.items,
        active_pages=active_pages,
        archive_pages=archive_pages,
    )


@app.route("/admin-users", methods=["GET", "POST"])
@login_required
@admin_required
def admin_users():
    if request.method == "POST":
        approve = request.form.get("approve", type=int)
        delete = request.form.get("delete", type=int)
        if approve is not None:
            user = db.session.get(User, approve)
            if user is not None:
                user.active = True
                db.session.commit()
        elif delete is not None:
            user = db.session.get(User, delete)
            if user is not None and not user.is_admin and not user.is_bot:
                remove_user(user)
                db.session.commit()
        return redirect(url_for("admin_users"))
    waiting = User.query.filter(User.id > 1).filter(User.active.is_(False)).all()
    users = (
        User.query.filter(User.id > 1)
        .filter(User.active.is_(True))
        .filter_by(is_bot=False)
        .order_by(User.last_login.desc())
        .all()
    )
    return render_template("admin-users.html", users=users, waiting=waiting)


# === User login methods ===


# Reachable for everyone during maintenance: assets, and logging in/out so
# the admin can still get in (non-admins are refused at login).
MAINTENANCE_OPEN_ENDPOINTS = {"static", "bootstrap.static", "login", "logout"}
MAINTENANCE_MESSAGE = "Maintenance in progress. Trichess will be back soon."
MAINTENANCE_RETRY_AFTER = {"Retry-After": "600"}


@app.before_request
def before_request():
    g.user = current_user
    if request.endpoint in MAINTENANCE_OPEN_ENDPOINTS:
        return None
    if g.user.is_authenticated and g.user.is_admin:
        return None
    if not is_maintenance():
        return None
    # JSON for the API (board JS, bots, tokens), a page for everything else.
    if request.path.startswith("/api/") or request.endpoint in ("token", "refresh"):
        return jsonify(message=MAINTENANCE_MESSAGE), 503, MAINTENANCE_RETRY_AFTER
    return (
        render_template("maintenance.html", message=MAINTENANCE_MESSAGE),
        503,
        MAINTENANCE_RETRY_AFTER,
    )


@app.route("/admin/maintenance", methods=["POST"])
@login_required
@admin_required
def maintenance_toggle():
    on = request.form.get("state") == "on"
    set_maintenance(on)
    logger.warning(f"Maintenance mode turned {'on' if on else 'off'} by admin")
    flash(
        "Maintenance mode is on: only you can use the app."
        if on
        else "Maintenance mode is off: the app is open again.",
        "warning" if on else "success",
    )
    return redirect(url_for("profile"))


@lm.user_loader
def load_user(session_id):
    """User.get_id()'s "<id>:<password fingerprint>"; an old fingerprint (the
    password has changed since) or an old plain-id session logs out."""
    user_id, _, fingerprint = session_id.partition(":")
    try:
        user = db.session.get(User, int(user_id))
    except ValueError:
        return None
    if user is None or not fingerprint or password_fingerprint(user) != fingerprint:
        return None
    return user


LOGIN_FAILED = Markup(
    'Invalid username or password. <a href="/forgot">Forgot password?</a>'
)
_DUMMY_HASH = generate_password_hash(secrets.token_hex(16))


def _login_name():
    """Rate-limit key for guessing one account's password from many IPs."""
    try:
        name = request.form.get("username") or ""
    except HTTPException:
        # An oversized or broken body. Raised from here, Flask-Limiter would
        # take it for a storage outage; the view still rejects the request.
        name = ""
    return "login:" + name.lower()


@app.route("/login", methods=["GET", "POST"])
@limiter.limit("10 per minute;50 per hour", methods=["POST"])
@limiter.limit("20 per hour", methods=["POST"], key_func=_login_name)
def login():
    if g.user is not None and g.user.is_authenticated:
        if g.user.is_admin:
            return redirect(url_for("index"))
        else:
            return redirect(url_for("active_games"))
    form = LoginForm()
    if form.validate_on_submit():
        user = User.query.filter_by(username=form.username.data).first()
        # A hash check either way, so an unknown name doesn't answer faster.
        password_ok = check_password_hash(
            user.password if user is not None else _DUMMY_HASH, form.password.data
        )
        if user is not None and password_ok:
            if is_maintenance() and not user.is_admin:
                flash(MAINTENANCE_MESSAGE, "warning")
            elif user.active:
                g.user = user
                login_user(user)
                user.last_login = utcnow_naive()
                db.session.commit()
                track_event("login", method="password")
                flash("Login successful!", "success")
                if user.is_admin:
                    return redirect(url_for("index"))
                else:
                    return redirect(url_for("active_games"))
            else:
                flash(LOGIN_FAILED, "danger")
        else:
            # Same message whether or not the username exists.
            flash(LOGIN_FAILED, "danger")
    return render_template("login.html", form=form)


@app.route("/forgot", methods=["GET", "POST"])
@limiter.limit("5 per minute;20 per hour", methods=["POST"])
def forgot():
    form = ForgotPasswordForm()
    if form.validate_on_submit():
        user = User.query.filter_by(email=form.email.data).first()
        if user is not None:
            send_password_reset_email(user)
        flash(
            "If that email is registered, a password reset link has been sent.",
            "info",
        )
        return redirect(url_for("login"))
    return render_template("forgot_password.html", form=form)


@app.route("/reset/<token>", methods=["GET", "POST"])
def reset(token):
    payload = verify_password_reset_token(token)
    user = db.session.get(User, payload[0]) if payload is not None else None
    # A token is single-use: it carries the password fingerprint at issue time.
    if user is None or password_fingerprint(user) != payload[1]:
        flash("Invalid or expired reset link. Please request a new one.", "danger")
        return redirect(url_for("forgot"))
    form = ResetPasswordForm()
    if form.validate_on_submit():
        user.password = generate_password_hash(form.password.data)
        db.session.commit()
        flash("Password reset successful! You can now log in.", "success")
        return redirect(url_for("login"))
    return render_template("reset_password.html", form=form)


@app.route("/token", methods=["POST"])
@csrf.exempt
@limiter.limit("10 per minute;50 per hour")
def token():
    """Issue a JWT for username+password credentials.

    Restricted to API_TOKEN_USERS — direct API/token access is limited to
    trusted accounts; normal browser gameplay never calls this route (see
    /play/<id>, which mints its own token server-side).

    Accepts an OAuth2 "password" grant form body (what Swagger UI's
    Authorize dialog sends for the jsonWebToken scheme) or a plain JSON
    body {"username", "password"} for other API clients.
    """
    allowed = {
        u.strip() for u in app.config.get("API_TOKEN_USERS", "").split(",") if u.strip()
    }
    if request.form:
        username = request.form.get("username", "")
        password = request.form.get("password", "")
    else:
        data = request.get_json(silent=True) or {}
        username = data.get("username", "")
        password = data.get("password", "")
    if username in allowed:
        user = User.query.filter_by(username=username).first()
        if user is not None and check_password_hash(user.password, password):
            access_token = create_access_token(identity=str(user.id))
            # Bound to the password, like login sessions (see /refresh).
            refresh_token = create_refresh_token(
                identity=str(user.id),
                additional_claims={"pwd": password_fingerprint(user)},
            )
            return jsonify(
                access_token=access_token,
                refresh_token=refresh_token,
                token_type="bearer",
            )
    return abort(404)


@app.route("/refresh", methods=["POST"])
@jwt_required(refresh=True)
@csrf.exempt
def refresh():
    user = get_current_user()
    if get_jwt().get("pwd") != password_fingerprint(user):
        return jsonify({"message": "Password changed, log in again"}), 401
    return jsonify(access_token=create_access_token(identity=str(user.id)))


# POST with CSRF: a GET would let any cross-site link log users out.
@app.route("/logout/", methods=["POST"])
@login_required
def logout():
    logout_user()
    return redirect(url_for("index"))


def _abandoned_signup(user):
    """A sign-up whose verification link (24 h) expired unused."""
    cutoff = utcnow_naive() - timedelta(days=1)
    return (
        not user.active
        and not user.email_verified
        and not user.is_bot
        and user.email is not None  # anonymised accounts keep their name
        and user.created_at is not None
        and user.created_at < cutoff
        and not TriBoard.query.filter(TriBoard.for_player(user.id)).count()
    )


def _flash_registered(email_queued):
    if email_queued:
        flash(
            "Registration successful! Check your email for the verification link.",
            "success",
        )
    else:
        flash(
            "Account created but verification email failed to send. "
            "You can contact admin for approval.",
            "warning",
        )


@app.route("/register", methods=["GET", "POST"])
@limiter.limit("5 per minute;20 per hour", methods=["POST"])
def register():
    form = RegistrationForm()
    if form.validate_on_submit():
        existing = User.query.filter_by(username=form.username.data).first()
        if existing is not None and _abandoned_signup(existing):
            # A sign-up never verified in time doesn't hold its name forever.
            Log.query.filter_by(user_id=existing.id).delete()
            db.session.delete(existing)
            db.session.flush()
            existing = None
        if existing is not None:
            # Usernames are public (ratings page), so saying so leaks nothing.
            flash("Username already in use. Try another one.", "warning")
            return redirect(url_for("register"))

        owner = User.query.filter_by(email=form.email.data).first()
        if owner is not None:
            # Same answer as a new sign-up, so the form doesn't reveal which
            # emails have accounts; the address's owner is told instead.
            _flash_registered(send_account_exists_email(owner))
            return redirect(url_for("index"))

        hashed_password = generate_password_hash(form.password.data)
        new_user = User(
            username=form.username.data,
            password=hashed_password,
            email=form.email.data,
            theme="default",
            board="ondro",
            pieces="default",
            active=False,
        )
        db.session.add(new_user)
        db.session.commit()
        track_event("sign_up", method="email")
        _flash_registered(send_verification_email(new_user))
        return redirect(url_for("index"))
    return render_template("register.html", form=form)


@app.route("/verify/<token>")
def verify(token):
    payload = verify_verification_token(token)
    if payload is None:
        flash("Invalid or expired verification link.", "danger")
        return redirect(url_for("index"))
    user_id, email = payload
    user = db.session.get(User, user_id)
    if user is None or user.email is None or user.is_bot:
        # email None: an anonymised (removed) account, never to be reopened.
        flash("Invalid or expired verification link.", "danger")
        return redirect(url_for("index"))
    # A link for an address the account no longer has. Links issued before
    # tokens named the email (email None; they expire 24 h after deploy, drop
    # this then) only activate a new sign-up, which can't have changed it.
    legacy_signup = email is None and not user.active
    if email != user.email and not legacy_signup:
        flash("Invalid or expired verification link.", "danger")
        return redirect(url_for("index"))
    if user.active:
        if user.email_verified:
            flash("Account already verified.", "info")
        else:
            user.email_verified = True
            db.session.commit()
            flash("New email verified!", "success")
    else:
        user.active = True
        user.email_verified = True
        db.session.commit()
        track_event("email_verified")
        flash("Email verified! You can now log in.", "success")
    return redirect(url_for("login"))


def contact_enabled():
    return bool(app.config["CONTACT_EMAILS"] and app.config["MAIL_SERVER"])


def _contact_user():
    """Rate-limit key: per player, not per IP."""
    user = g.get("user")
    return (
        f"contact:{user.id}"
        if user is not None and user.is_authenticated
        else "contact"
    )


@app.route("/contact", methods=["GET", "POST"])
@limiter.limit("3 per hour;10 per day", methods=["POST"], key_func=_contact_user)
@login_required
def contact():
    if not contact_enabled():
        abort(404)
    if g.user.is_admin:
        # The admins are the recipients.
        return redirect(url_for("index"))
    form = ContactForm()
    if form.validate_on_submit():
        file = form.attachment.data or None
        queued = send_contact_email(g.user, form.subject.data, form.message.data, file)
        logger.warning(
            "Contact message from %s: %s",
            g.user.username,
            form.subject.data,
            extra={"user_id": g.user.id},
        )
        track_event("contact_sent", has_attachment="yes" if file else "no")
        if queued:
            flash("Your message was sent to the admins.", "success")
        else:
            flash("Sorry, your message could not be sent. Try again later.", "warning")
        return redirect(url_for("active_games"))
    return render_template("contact.html", form=form)


@app.errorhandler(413)
def request_too_large(err):
    if request.endpoint == "contact":
        flash("Attachment too large (max 1 MB).", "danger")
        return redirect(url_for("contact"))
    return "Request too large", 413


# register API blueprint (bearer-JWT-only, no cookies — CSRF doesn't apply)
app.register_blueprint(api, url_prefix="/api/v1")
csrf.exempt(api)
