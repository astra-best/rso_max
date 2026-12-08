from __future__ import annotations

import os
import io
import sqlite3
import subprocess
import sys
import threading
from datetime import datetime, timedelta

import pytest
from fastapi import HTTPException
from werkzeug.security import check_password_hash, generate_password_hash

import database as db


@pytest.fixture()
def clean_db(tmp_path, monkeypatch):
    path = tmp_path / "test.sqlite"
    monkeypatch.setattr(db, "DB_PATH", str(path))
    monkeypatch.setattr(db, "BOOTSTRAP_ADMIN_PASSWORD", "")
    db.init_db()
    return path


def _future_slot(days: int = 2):
    date = (datetime.now() + timedelta(days=days)).date()
    return date, "10:00"


def _branch_with_schedule(date, capacity=1, start="09:00", end="12:00"):
    branch_id = db.create_branch("Центр", "ул. Тестовая")
    db.create_schedule(branch_id, date.weekday(), start, end, 30, capacity, 14)
    return branch_id


def test_bootstrap_admin_requires_explicit_secret_and_forces_change(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "bootstrap.sqlite"))
    monkeypatch.setattr(db, "BOOTSTRAP_ADMIN_PASSWORD", "")
    db.init_db()
    assert db.get_user("admin") is None

    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "with-admin.sqlite"))
    monkeypatch.setattr(db, "BOOTSTRAP_ADMIN_PASSWORD", "one-time-password-123")
    db.init_db()
    admin = db.get_user("admin")
    assert admin["must_change_password"] == 1
    assert check_password_hash(admin["password"], "one-time-password-123")
    assert not check_password_hash(admin["password"], "admin123")


def test_weak_bootstrap_secret_fails_before_database_changes(tmp_path, monkeypatch):
    path = tmp_path / "weak.sqlite"
    monkeypatch.setattr(db, "DB_PATH", str(path))
    monkeypatch.setattr(db, "BOOTSTRAP_ADMIN_PASSWORD", "  short  ")
    with pytest.raises(RuntimeError, match="12"):
        db.init_db()
    assert not path.exists()


def test_legacy_known_admin_password_is_disabled(tmp_path, monkeypatch):
    path = tmp_path / "legacy.sqlite"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL, "
        "password TEXT NOT NULL, name TEXT NOT NULL, role TEXT DEFAULT 'operator')"
    )
    conn.execute(
        "INSERT INTO users VALUES (1, 'admin', ?, 'Admin', 'admin')",
        (generate_password_hash("admin123"),),
    )
    conn.commit()
    conn.close()
    monkeypatch.setattr(db, "DB_PATH", str(path))
    monkeypatch.setattr(db, "BOOTSTRAP_ADMIN_PASSWORD", "")
    with pytest.raises(RuntimeError, match="BOOTSTRAP_ADMIN_PASSWORD"):
        db.init_db()
    monkeypatch.setattr(db, "BOOTSTRAP_ADMIN_PASSWORD", "recover-admin-123")
    db.init_db()
    admin = db.get_user("admin")
    assert not check_password_hash(admin["password"], "admin123")
    assert check_password_hash(admin["password"], "recover-admin-123")
    assert admin["must_change_password"] == 1


@pytest.mark.parametrize("secret", ["", "change-me-in-production", "too-short"])
def test_production_configuration_fails_closed(secret):
    env = os.environ.copy()
    env.update(APP_ENV="production", SECRET_KEY=secret, INTERNAL_API_TOKEN="valid-api-token")
    result = subprocess.run(
        [sys.executable, "-c", "import config"],
        cwd=os.getcwd(), env=env, capture_output=True, text=True, check=False,
    )
    assert result.returncode != 0
    assert "SECRET_KEY" in result.stderr


def test_production_configuration_accepts_strong_secret():
    env = os.environ.copy()
    env.update(
        APP_ENV="production",
        SECRET_KEY="a-unique-production-secret-value-123456789",
        INTERNAL_API_TOKEN="valid-api-token",
    )
    result = subprocess.run(
        [sys.executable, "-c", "import config"],
        cwd=os.getcwd(), env=env, capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr


def _production_1c_env(**overrides):
    env = os.environ.copy()
    env.update(
        APP_ENV="production",
        SECRET_KEY="a-unique-production-secret-value-123456789",
        INTERNAL_API_TOKEN="valid-api-token",
        ENABLE_1C_INTEGRATION="true",
        INTEGRATION_1C_MOCK="false",
        INTEGRATION_1C_BASE_URL="https://1c.example.test/publication/hs/service",
        INTEGRATION_1C_AUTH_TOKEN="valid-1c-token",
    )
    env.update(overrides)
    return env


def _import_config(env):
    return subprocess.run(
        [sys.executable, "-c", "import config"],
        cwd=os.getcwd(), env=env, capture_output=True, text=True, check=False,
    )


def test_production_enabled_1c_rejects_mock_mode():
    result = _import_config(_production_1c_env(INTEGRATION_1C_MOCK="true"))
    assert result.returncode != 0
    assert "INTEGRATION_1C_MOCK" in result.stderr


@pytest.mark.parametrize(
    ("missing_name", "overrides"),
    [
        ("INTEGRATION_1C_BASE_URL", {"INTEGRATION_1C_BASE_URL": ""}),
    ],
)
def test_production_real_1c_requires_connection_settings(missing_name, overrides):
    result = _import_config(_production_1c_env(**overrides))
    assert result.returncode != 0
    assert missing_name in result.stderr


def test_production_real_1c_accepts_complete_configuration():
    result = _import_config(_production_1c_env())
    assert result.returncode == 0, result.stderr


def test_production_real_1c_does_not_require_auth_token():
    result = _import_config(_production_1c_env(INTEGRATION_1C_AUTH_TOKEN=""))
    assert result.returncode == 0, result.stderr


def test_excel_import_reports_missing_openpyxl(monkeypatch):
    import builtins

    real_import = builtins.__import__

    def import_without_openpyxl(name, *args, **kwargs):
        if name == "openpyxl":
            raise ImportError("not installed")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", import_without_openpyxl)
    with pytest.raises(RuntimeError, match="openpyxl"):
        db.import_from_excel("meters.xlsx")


def test_web_healthz_is_public():
    import web

    response = web.app.test_client().get("/healthz")
    assert response.status_code == 200
    assert response.get_json() == {"status": "ok"}


def test_upload_displays_json_import_failure(clean_db, monkeypatch):
    import web

    ok, _ = db.create_user("upload-admin", "initial-password", "Admin", "admin")
    assert ok
    client = web.app.test_client()
    client.post(
        "/login",
        data={"username": "upload-admin", "password": "initial-password"},
    )
    imported = {}

    def fail_import(payload):
        imported["payload"] = payload
        raise RuntimeError("invalid JSON")

    monkeypatch.setattr(web.db, "import_from_1c_json", fail_import)
    response = client.post(
        "/upload",
        data={"file": (io.BytesIO(b"[]"), "export.txt")},
        content_type="multipart/form-data",
    )
    assert response.status_code == 302
    assert imported["payload"] == b"[]"
    with client.session_transaction() as session:
        assert session["_flashes"][-1] == ("error", "Ошибка импорта: invalid JSON")


def test_upload_imports_json_successfully(clean_db, monkeypatch):
    import web

    ok, _ = db.create_user("success-admin", "initial-password", "Admin", "admin")
    assert ok
    client = web.app.test_client()
    client.post(
        "/login",
        data={"username": "success-admin", "password": "initial-password"},
    )
    imported = {}

    def succeed_import(payload):
        imported["payload"] = payload
        return {
            "accounts_imported": 2,
            "points_imported": 3,
            "meters_imported": 4,
            "scales_imported": 5,
            "zones_imported": 6,
            "skipped": 0,
        }

    monkeypatch.setattr(web.db, "import_from_1c_json", succeed_import)

    response = client.post(
        "/upload",
        data={"file": (io.BytesIO(b"[]"), "export.txt")},
        content_type="multipart/form-data",
    )

    assert response.status_code == 302
    assert imported["payload"] == b"[]"
    with client.session_transaction() as session:
        assert session["_flashes"][-1] == (
            "success",
            "Импорт завершён: ЛС 2, точек учёта 3, приборов 4, шкал 5, тарифных зон 6",
        )
        assert all(category != "warning" for category, _ in session["_flashes"])


def test_upload_reports_skipped_elements_from_real_import(clean_db):
    import json

    import web

    ok, _ = db.create_user("skip-admin", "initial-password", "Admin", "admin")
    assert ok
    client = web.app.test_client()
    client.post(
        "/login",
        data={"username": "skip-admin", "password": "initial-password"},
    )
    ROOM_KEY = "11111111-1111-1111-1111-111111111111"
    payload = json.dumps([
        {"PersonalAccountID": "10000000-0000-4000-8000-000000000001", "PersonalAccount": "100-1", "RoomKeyID": ROOM_KEY, "MeteringPoints": []},
        {"PersonalAccountID": "10000000-0000-4000-8000-000000000002", "PersonalAccount": "100-2", "RoomKeyID": ROOM_KEY, "MeteringPoints": []},
        {"PersonalAccountID": "10000000-0000-4000-8000-000000000003", "PersonalAccount": "100-2", "RoomKeyID": ROOM_KEY, "MeteringPoints": []},
        {"PersonalAccount": "100-4", "RoomKeyID": ROOM_KEY, "MeteringPoints": []},
    ]).encode()

    response = client.post(
        "/upload",
        data={"file": (io.BytesIO(payload), "export.txt")},
        content_type="multipart/form-data",
    )

    assert response.status_code == 302
    assert db.get_ls("100-1") is not None
    assert db.get_ls("100-2") is None
    with client.session_transaction() as session:
        assert session["_flashes"][-2:] == [
            (
                "success",
                "Импорт завершён: ЛС 1, точек учёта 0, приборов 0, шкал 0, тарифных зон 0",
            ),
            ("warning", "Пропущено элементов: 3, подробности в логе"),
        ]


def test_upload_rejects_invalid_json_without_writing(clean_db):
    import web

    ok, _ = db.create_user("bad-json-admin", "initial-password", "Admin", "admin")
    assert ok
    client = web.app.test_client()
    client.post(
        "/login",
        data={"username": "bad-json-admin", "password": "initial-password"},
    )

    response = client.post(
        "/upload",
        data={"file": (io.BytesIO(b'[{"PersonalAccount": "100-1"'), "export.txt")},
        content_type="multipart/form-data",
    )

    assert response.status_code == 302
    assert db.get_ls("100-1") is None
    with client.session_transaction() as session:
        assert session["_flashes"][-1] == (
            "error",
            "Ошибка импорта: Файл должен содержать JSON в кодировке UTF-8",
        )


def test_upload_bounds_file_read_and_reports_oversize(clean_db, monkeypatch):
    import web

    ok, _ = db.create_user("bounded-admin", "initial-password", "Admin", "admin")
    assert ok
    client = web.app.test_client()
    client.post(
        "/login",
        data={"username": "bounded-admin", "password": "initial-password"},
    )
    monkeypatch.setattr(web, "MAX_CONTENT_LENGTH", 4)
    monkeypatch.setitem(web.app.config, "MAX_CONTENT_LENGTH", 2048)
    monkeypatch.setattr(
        web.db,
        "import_from_1c_json",
        lambda _payload: pytest.fail("Oversized file must not reach importer"),
    )

    response = client.post(
        "/upload",
        data={"file": (io.BytesIO(b"12345"), "export.txt")},
        content_type="multipart/form-data",
    )

    assert response.status_code == 302
    with client.session_transaction() as session:
        assert session["_flashes"][-1] == (
            "error",
            "Размер файла превышает допустимый лимит 4 байт",
        )


def test_upload_request_limit_returns_clear_error(clean_db, monkeypatch):
    import web

    ok, _ = db.create_user("request-limit-admin", "initial-password", "Admin", "admin")
    assert ok
    client = web.app.test_client()
    client.post(
        "/login",
        data={"username": "request-limit-admin", "password": "initial-password"},
    )
    monkeypatch.setattr(web, "MAX_CONTENT_LENGTH", 128)
    monkeypatch.setitem(web.app.config, "MAX_CONTENT_LENGTH", 128)

    response = client.post(
        "/upload",
        data={"file": (io.BytesIO(b"x" * 512), "export.txt")},
        content_type="multipart/form-data",
    )

    assert response.status_code == 302
    with client.session_transaction() as session:
        assert session["_flashes"][-1] == (
            "error",
            "Размер запроса превышает допустимый лимит 128 байт",
        )


def test_upload_rejects_excel_without_importing(clean_db, monkeypatch):
    import web

    ok, _ = db.create_user("save-admin", "initial-password", "Admin", "admin")
    assert ok
    client = web.app.test_client()
    client.post(
        "/login",
        data={"username": "save-admin", "password": "initial-password"},
    )
    monkeypatch.setattr(
        web.db,
        "import_from_1c_json",
        lambda _payload: pytest.fail("Excel upload must not reach importer"),
    )
    response = client.post(
        "/upload",
        data={"file": (io.BytesIO(b"not-an-xlsx"), "meters.xlsx")},
        content_type="multipart/form-data",
    )
    assert response.status_code == 302
    with client.session_transaction() as session:
        assert session["_flashes"][-1][0] == "error"


def test_upload_page_advertises_json_file_types_and_actions(clean_db):
    import web

    ok, _ = db.create_user("page-admin", "initial-password", "Admin", "admin")
    assert ok
    client = web.app.test_client()
    client.post(
        "/login",
        data={"username": "page-admin", "password": "initial-password"},
    )
    response = client.get("/upload")
    assert response.status_code == 200
    assert web.app.config["MAX_CONTENT_LENGTH"] == web.MAX_CONTENT_LENGTH
    assert b'accept=".txt,.json"' in response.data
    assert b".xlsx" not in response.data
    assert "Импорт выгрузки 1С".encode() in response.data
    assert "предыдущее показание тарифной зоны".encode() in response.data
    assert "Поддерживаемые форматы — .txt и .json".encode() in response.data
    check_label = "Предварительная проверка файла".encode()
    import_label = "Загрузить и импортировать".encode()
    assert response.data.index(check_label) < response.data.index(import_label)
    assert b"??" not in response.data


def test_upload_previews_and_then_imports_json_as_separate_actions(clean_db):
    import web

    ok, _ = db.create_user("preview-admin", "initial-password", "Admin", "admin")
    assert ok
    client = web.app.test_client()
    client.post(
        "/login",
        data={"username": "preview-admin", "password": "initial-password"},
    )
    payload = (
        '[{"PersonalAccount": "990-1", "PersonalAccountID": '
        '"10000000-0000-4000-8000-000000000001", "MeteringPoints": []}, null,'
        '{"PersonalAccount": "990-2", "PersonalAccountID": "10000000-0000-4000-8000-000000000002"},'
        '{"PersonalAccount": "990-2", "PersonalAccountID": "10000000-0000-4000-8000-000000000003"}]'
    ).encode("utf-8-sig")

    preview = client.post(
        "/upload", data={"action": "check", "file": (io.BytesIO(payload), "initial.JSON")},
    )
    assert preview.status_code == 200
    assert "Готово к импорту 1 из 4 записей ЛС".encode() in preview.data
    assert b"<code>[2]</code>" in preview.data
    assert b"<pre>3, 4</pre>" in preview.data
    assert b"990-1" not in preview.data
    assert b"990-2" not in preview.data
    assert db.get_ls("990-1") is None

    imported = client.post(
        "/upload", data={"action": "import", "file": (io.BytesIO(payload), "initial.json")},
    )
    assert imported.status_code == 302
    assert db.get_ls("990-1") is not None
    assert db.get_ls("990-2") is None


def test_bot_poll_heartbeat_is_written_atomically(tmp_path, monkeypatch):
    import bot

    heartbeat = tmp_path / "bot-heartbeat"
    monkeypatch.setattr(bot, "BOT_HEALTH_FILE", str(heartbeat))
    bot._mark_poll_healthy()
    assert float(heartbeat.read_text(encoding="ascii")) > 0
    assert not list(tmp_path.glob("bot-heartbeat.tmp.*"))


def test_max_bot_identity_uses_token_without_printing_it(monkeypatch, capsys):
    from scripts import max_bot_identity

    secret = "test-secret-token"
    monkeypatch.setenv("TOKEN", secret)
    monkeypatch.setattr(
        max_bot_identity,
        "fetch_identity",
        lambda token, _api_url: ("123", "test_bot") if token == secret else ("", ""),
    )
    assert max_bot_identity.main() == 0
    captured = capsys.readouterr()
    assert captured.out.strip() == "123\ttest_bot"
    assert secret not in captured.out + captured.err


def test_deploy_stops_bot_before_resetting_heartbeat():
    deploy_path = os.path.join(os.path.dirname(__file__), "..", "scripts", "deploy.sh")
    with open(deploy_path, encoding="utf-8") as deploy_file:
        script = deploy_file.read()

    stop_at = script.index("dc --profile bot stop bot")
    reset_at = script.index('rm -f -- "$runtime_dir/data/bot-heartbeat"')
    start_at = script.index("dc --profile bot up -d --force-recreate api web bot")
    assert stop_at < reset_at < start_at
    assert "|| true" not in script[stop_at:start_at]


def test_smoke_systemd_files_are_read_only_and_test_scoped():
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    with open(os.path.join(root, "scripts", "smoke.sh"), encoding="utf-8") as source:
        smoke = source.read()
    with open(
        os.path.join(root, "deploy", "systemd", "rso-max-smoke-test.service"),
        encoding="utf-8",
    ) as source:
        service = source.read()
    with open(
        os.path.join(root, "deploy", "systemd", "rso-max-smoke-test.timer"),
        encoding="utf-8",
    ) as source:
        timer = source.read()

    assert "file:/app/data/database.sqlite?mode=ro" in smoke
    assert "PRAGMA quick_check" in smoke
    assert "http://127.0.0.1:${web_port}/healthz" in smoke
    assert "SMOKE_RESTART_INTERVAL_SECONDS:-5" in smoke
    assert "threshold_percent=15" in smoke
    assert all(forbidden not in smoke for forbidden in ("/messages", "/updates", "/me"))
    assert all(
        forbidden not in smoke
        for forbidden in ("rso-max-prod", "runtime/prod", 'web_port="5000"')
    )
    assert 'if [[ "$stack" != "test" ]]' in smoke
    assert "WorkingDirectory=/srv/bot-sandbox/current/test" in service
    assert "User=botadmin" in service and "Group=botadmin" in service
    assert "/usr/bin/timeout" in service and "/usr/bin/flock" in service
    assert "/usr/local/libexec/rso-max-smoke test" in service
    assert "NoNewPrivileges=true" in service
    assert "PrivateTmp=true" in service and "ProtectSystem=strict" in service
    assert "Environment=DOCKER_CONFIG=/tmp/rso-max-docker-config" in service
    assert "ProtectHome=true" in service
    assert "RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6" in service
    assert "OnUnitActiveSec=5min" in timer
    assert "RandomizedDelaySec=" in timer


def test_smoke_installer_validates_release_and_installs_root_owned_copy():
    installer_path = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..", "scripts", "install-smoke-systemd.sh")
    )
    with open(installer_path, encoding="utf-8") as source:
        installer = source.read()

    assert "realpath -e" in installer
    assert "/srv/bot-sandbox/releases/*" in installer
    assert '"$release_dir/compose.yaml"' in installer
    assert "/usr/local/libexec/rso-max-smoke" in installer
    assert "-o root -g root" in installer
    assert "mv -Tf" in installer
    assert "/srv/bot-sandbox/current/test" in installer
    assert "sudo " not in installer

    with open(os.path.join(os.path.dirname(installer_path), "..", "DEPLOYMENT.md"), encoding="utf-8") as source:
        deployment = source.read()
    assert "/srv/bot-sandbox/releases/rso_max-2973d64" in deployment
    assert "smoke.sh prod" not in deployment


def test_smoke_script_with_fake_read_only_commands(tmp_path):
    if os.name == "nt":
        pytest.skip("behavioral smoke command test runs in Linux CI")

    root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    smoke = os.path.join(root, "scripts", "smoke.sh")
    work = tmp_path / "release"
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    (work / "runtime" / "test" / "data").mkdir(parents=True)
    (work / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
    (work / ".env.test").write_text("TOKEN=\n", encoding="utf-8")
    (work / ".env.test.runtime").write_text("", encoding="utf-8")
    (work / "runtime" / "test" / "data" / "bot-heartbeat").write_text(
        "healthy\n", encoding="ascii"
    )

    commands = {
        "docker": """#!/usr/bin/env bash
echo "$*" >> "$FAKE_COMMAND_LOG"
if [[ "$1" == "compose" ]]; then
  service="${@: -1}"
  echo "cid-$service"
elif [[ "$1" == "inspect" ]]; then
  cid="${@: -1}"
  service="${cid#cid-}"
  if [[ "$*" == *".State.Status"* ]]; then
    health="healthy"
    [[ "$service" == "bot" && "${FAKE_BOT_HEALTH:-}" == "unhealthy" ]] && health="unhealthy"
    echo "running|$health|0|rso-max-test|$service|sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
  elif [[ "$*" == *".RestartCount"* ]]; then
    echo "0"
  else
    echo "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
  fi
elif [[ "$1" == "exec" ]]; then
  echo "ok"
fi
""",
        "curl": """#!/usr/bin/env bash
echo '{"status":"ok"}'
""",
        "df": """#!/usr/bin/env bash
printf 'Filesystem 1024-blocks Used Available Capacity Mounted on\\n'
printf 'fake 100 80 20 80%% /\\n'
""",
        "git": """#!/usr/bin/env bash
echo 2973d64abcde
""",
    }
    for name, body in commands.items():
        path = fakebin / name
        path.write_text(body, encoding="utf-8")
        os.chmod(path, 0o755)

    command_log = tmp_path / "commands.log"
    env = os.environ.copy()
    env.update(
        PATH=f"{fakebin}{os.pathsep}{env['PATH']}",
        SMOKE_WORKING_DIRECTORY=str(work),
        SMOKE_RESTART_INTERVAL_SECONDS="0",
        FAKE_COMMAND_LOG=str(command_log),
    )
    success = subprocess.run(
        ["bash", smoke, "test"],
        cwd=work,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert success.returncode == 0, success.stdout + success.stderr
    assert "SUMMARY stack=test result=PASS failures=0" in success.stdout
    assert "rso-max-prod" not in command_log.read_text(encoding="utf-8")

    env["FAKE_BOT_HEALTH"] = "unhealthy"
    failure = subprocess.run(
        ["bash", smoke, "test"],
        cwd=work,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert failure.returncode != 0
    assert "FAIL stack=test check=container service=bot reason=not-healthy" in failure.stdout


def test_internal_api_missing_token_is_closed(monkeypatch):
    import api.deps as deps

    monkeypatch.setattr(deps, "INTERNAL_API_TOKEN", "")
    monkeypatch.setattr(deps, "ALLOW_INSECURE_DEV_API", False)
    with pytest.raises(HTTPException) as exc:
        deps.verify_token(None)
    assert exc.value.status_code == 503

    monkeypatch.setattr(deps, "ALLOW_INSECURE_DEV_API", True)
    monkeypatch.setattr(deps, "APP_ENV", "development")
    monkeypatch.setattr(deps, "API_HOST", "127.0.0.1")
    deps.verify_token(None)


def test_password_and_role_changes_revoke_existing_session(clean_db):
    ok, _ = db.create_user("operator", "initial-password", "Operator", "admin")
    assert ok
    user = db.get_user("operator")
    original_version = user["session_version"]
    db.change_role(user["id"], "operator")
    assert db.get_user("operator")["session_version"] == original_version + 1
    db.change_password(user["id"], "replacement-password")
    assert db.get_user("operator")["session_version"] == original_version + 2
    db.delete_user(user["id"])
    assert db.get_user_by_id(user["id"]) is None


def test_web_session_is_rejected_after_role_change(clean_db):
    import web

    ok, _ = db.create_user("admin2", "initial-password", "Admin", "admin")
    assert ok
    user = db.get_user("admin2")
    client = web.app.test_client()
    response = client.post(
        "/login",
        data={"username": "admin2", "password": "initial-password"},
    )
    assert response.status_code == 302
    assert client.get("/users").status_code == 200
    db.change_role(user["id"], "operator")
    response = client.get("/users")
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/login")


@pytest.mark.parametrize(
    "duration,capacity",
    [(0, 1), (-1, 1), (30, 0), (30, -1)],
)
def test_schedule_rejects_non_positive_values(clean_db, duration, capacity):
    branch = db.create_branch("Филиал", "Адрес")
    with pytest.raises(ValueError):
        db.create_schedule(branch, 1, "09:00", "10:00", duration, capacity, 14)


def test_invalid_legacy_schedule_is_skipped_without_loop(clean_db):
    date, _ = _future_slot()
    branch = db.create_branch("Филиал", "Адрес")
    conn = db.get_conn()
    conn.execute("PRAGMA ignore_check_constraints = ON")
    conn.execute(
        "INSERT INTO branch_schedules "
        "(branch_id,weekday,time_from,time_to,slot_duration_min,capacity,booking_horizon_days) "
        "VALUES (?,?,?,?,?,?,?)",
        (branch, date.weekday(), "09:00", "10:00", 0, 1, 14),
    )
    conn.commit()
    conn.close()
    assert db.get_available_slots(branch, date.isoformat()) == []


def test_concurrent_booking_never_exceeds_capacity(clean_db):
    date, slot = _future_slot()
    branch = _branch_with_schedule(date, capacity=1)
    barrier = threading.Barrier(2)
    results = []

    def book(ls):
        barrier.wait()
        results.append(db.create_appointment(ls, branch, date.isoformat(), slot, "max", 1))

    threads = [threading.Thread(target=book, args=(f"LS-{i}",)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sum(row_id is not None for row_id, _ in results) == 1


def test_booking_uses_exact_day_interval_capacity(clean_db):
    date, _ = _future_slot()
    branch = _branch_with_schedule(date, capacity=1, start="09:00", end="10:00")
    db.create_schedule(branch, date.weekday(), "14:00", "16:00", 30, 2, 14)
    assert db.create_appointment("A", branch, date.isoformat(), "14:00", "max", 1)[0]
    assert db.create_appointment("B", branch, date.isoformat(), "14:00", "max", 2)[0]
    assert db.create_appointment("C", branch, date.isoformat(), "14:00", "max", 3)[0] is None


def test_overlapping_schedules_use_same_deterministic_capacity(clean_db):
    date, _ = _future_slot()
    branch = _branch_with_schedule(date, capacity=1, start="09:00", end="12:00")
    db.create_schedule(branch, date.weekday(), "10:00", "11:00", 30, 2, 14)
    assert "10:00" in db.get_available_slots(branch, date.isoformat())
    assert db.create_appointment("A", branch, date.isoformat(), "10:00", "max", 1)[0]
    assert db.create_appointment("B", branch, date.isoformat(), "10:00", "max", 2)[0]
    assert "10:00" not in db.get_available_slots(branch, date.isoformat())


def test_overlapping_schedule_horizon_is_consistent_for_listing_and_booking(clean_db):
    date, _ = _future_slot(days=14)
    branch = db.create_branch("Филиал", "Адрес")
    db.create_schedule(branch, date.weekday(), "09:00", "12:00", 30, 1, 30)
    db.create_schedule(branch, date.weekday(), "10:00", "11:00", 30, 1, 7)

    slots = db.get_available_slots(branch, date.isoformat())
    assert "09:00" in slots
    assert "10:00" not in slots
    appointment_id, error = db.create_appointment(
        "A", branch, date.isoformat(), "10:00", "max", 1
    )
    assert appointment_id is None
    assert "горизонта" in error
    assert date.isoformat() in db.get_available_dates(branch)


def test_booking_revalidates_exception_and_slot_alignment(clean_db):
    date, _ = _future_slot()
    branch = _branch_with_schedule(date)
    assert db.create_appointment("A", branch, date.isoformat(), "09:15", "max", 1)[0] is None
    db.add_exception(branch, date.isoformat(), "Закрыто")
    assert db.create_appointment("B", branch, date.isoformat(), "10:00", "max", 2)[0] is None

    far_date, _ = _future_slot(days=30)
    far_branch = _branch_with_schedule(far_date)
    assert db.create_appointment(
        "C", far_branch, far_date.isoformat(), "10:00", "max", 3
    )[0] is None


def test_house_chat_router_contract_and_keywords(clean_db, monkeypatch):
    import api.deps as deps
    import api.main as api_main
    from fastapi.testclient import TestClient

    monkeypatch.setattr(deps, "INTERNAL_API_TOKEN", "test-token")
    client = TestClient(api_main.app)
    headers = {"Authorization": "Bearer test-token"}
    assert client.get("/api/v1/house-chats").status_code == 401
    assert client.get(
        "/api/v1/house-chats", headers={"Authorization": "Bearer wrong"}
    ).status_code == 401
    scenario = client.post(
        "/api/v1/scenarios",
        headers=headers,
        json={"title": "Течь", "keywords": [" течь ", "вода"], "response_text": "Принято"},
    )
    assert scenario.status_code == 201
    chat = client.post(
        "/api/v1/house-chats",
        headers=headers,
        json={"address": "Дом 1", "messenger": "max", "chat_id": "100"},
    )
    assert chat.status_code == 201
    linked = client.post(
        f"/api/v1/house-chats/{chat.json()['id']}/scenarios/{scenario.json()['id']}",
        headers=headers,
    )
    assert linked.status_code == 201
    row = db.get_scenario(scenario.json()["id"])
    assert row["keywords"] == '["течь", "вода"]'

    for invalid in (
        {"title": " ", "keywords": ["течь"], "response_text": "Ответ"},
        {"title": "Течь", "keywords": ["   "], "response_text": "Ответ"},
        {"title": "Течь", "keywords": ["течь"], "response_text": "   "},
    ):
        assert client.post("/api/v1/scenarios", headers=headers, json=invalid).status_code == 422

    assert client.put(
        f"/api/v1/scenarios/{scenario.json()['id']}",
        headers=headers,
        json={
            "title": "Течь",
            "keywords": ["  "],
            "response_text": "Ответ",
            "is_active": True,
        },
    ).status_code == 422


def test_reopen_reason_and_latest_response_are_persisted(clean_db):
    ok, _ = db.create_user("op", "password", "Оператор", "operator")
    assert ok
    user = db.get_user("op")
    ticket = db.create_appeal("1", "max", "прочее", "Текст", 11)
    appeal = db.get_appeal_by_ticket(ticket)
    db.update_appeal_status(appeal["id"], "in_work", reason="Проблема осталась")
    assert db.get_appeal_by_id(appeal["id"])["reopen_reason"] == "Проблема осталась"
    first = db.add_appeal_response(appeal["id"], user["id"], "Первый")
    second = db.add_appeal_response(appeal["id"], user["id"], "Второй")
    assert second > first
    assert db.get_last_appeal_response(appeal["id"])["body"] == "Второй"


def test_reopen_client_sends_reason(monkeypatch):
    import client_api

    captured = {}

    def fake_patch(path, body):
        captured.update(path=path, body=body)
        return {"ok": True}, None

    monkeypatch.setattr(client_api, "_patch", fake_patch)
    client_api.reopen_appeal(42, "Вода всё ещё течёт")
    assert captured == {
        "path": "/api/v1/appeals/42/status",
        "body": {
            "status": "in_work",
            "operator_id": None,
            "reason": "Вода всё ещё течёт",
        },
    }


def test_auto_resolve_does_not_overwrite_reopened_candidate(clean_db, monkeypatch):
    ticket = db.create_appeal("1", "max", "прочее", "Текст", 11)
    appeal = db.get_appeal_by_ticket(ticket)
    old = (datetime.now() - timedelta(days=2)).strftime("%Y-%m-%d %H:%M")
    conn = db.get_conn()
    conn.execute(
        "UPDATE appeals SET status='pending_confirmation', updated_at=? WHERE id=?",
        (old, appeal["id"]),
    )
    conn.commit()
    conn.close()

    real_get_conn = db.get_conn

    class CursorProxy:
        def __init__(self, cursor):
            self.cursor = cursor

        def fetchall(self):
            rows = self.cursor.fetchall()
            other = real_get_conn()
            other.execute("UPDATE appeals SET status='in_work' WHERE id=?", (appeal["id"],))
            other.commit()
            other.close()
            return rows

    class ConnProxy:
        def __init__(self, conn):
            self.conn = conn

        def execute(self, sql, params=()):
            cursor = self.conn.execute(sql, params)
            if sql.lstrip().startswith("SELECT id FROM appeals"):
                return CursorProxy(cursor)
            return cursor

        def __getattr__(self, name):
            return getattr(self.conn, name)

    monkeypatch.setattr(db, "get_conn", lambda: ConnProxy(real_get_conn()))
    assert db.auto_resolve_pending(hours=24) == 0
    monkeypatch.setattr(db, "get_conn", real_get_conn)
    assert db.get_appeal_by_id(appeal["id"])["status"] == "in_work"
