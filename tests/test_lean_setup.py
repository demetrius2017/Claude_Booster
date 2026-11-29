"""Focused tests for the lean line setup (templates/scripts/lean_setup.py).

Covers: catalogue order, reading effective values, the minimal-edit writer (comments and unrelated lines preserved,
missing keys inserted, missing tables created, people and watch entries), refusals that leave the file untouched
(loader, semantic guard, stale base), backup rotation, dependency rules, feature detection on stub lean modules,
the CSRF token / loopback Host on the HTTP endpoints, and the show/set CLI. All on temp copies of a sample config.
"""
from __future__ import annotations

import http.client
import importlib.util
import json
import sys
import threading
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SETUP_PATH = ROOT / "templates" / "scripts" / "lean_setup.py"

SAMPLE = """# Конвейер · тестовая конфигурация
[project]
name = "Проба"

[board]
adapter = "external"            # существующая доска
url = "http://127.0.0.1:18999"
criterion_fields = ["criterion", "tags"]   # поле критерия
enforce = false            # наблюдение

[enforce]                        # точечные переопределения
notes = true

[limits]
in_progress = 1                  # карточек в работе
idle_minutes = 15                # андон простоя
target_releases_per_hour = 2       # цель владельца

[executors]
kind = "codex"
accounts = ["/tmp/acc-a", "/tmp/acc-b"]

[probes]
required = ["ui", "api"]         # какие пробы нужны
ui = ""            # команда UI-пробы

[authorizations]
rules = [
  "Правило один # не комментарий",
  "Правило два",
]                       # постоянные решения

[people]                         # адресаты
"Татьяна Никитина" = ["Татьяна", "Татьяне"]

[[agents.watch]]                 # чат-сессии
name = "Диспетчер"
codex_session = "01a21edb-dddd-7460-94e4-9188e6cdadce"

[planner]                        # источник работы
enabled = true
sources = ["roadmap.md"]
max_cards = 3
min_queue = 3                    # пополнять очередь

[release]                        # выпуск
mode = "executor"
batch = 3                        # поезд
windows_note = "Ночью."

[dash]                           # панель
port = 18790
"""


@pytest.fixture(scope="module")
def ls():
    spec = importlib.util.spec_from_file_location("lean_setup_under_test", SETUP_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def lean(ls):
    return ls.load_lean()


@pytest.fixture(scope="module")
def features(ls, lean):
    return ls.detect_features(lean)


@pytest.fixture
def cfg_path(tmp_path):
    path = tmp_path / "proj" / ".claude" / "lean.toml"
    path.parent.mkdir(parents=True)
    path.write_text(SAMPLE, encoding="utf-8")
    return path


@pytest.fixture
def restarts():
    return []


@pytest.fixture
def setup(ls, lean, features, cfg_path, restarts):
    def fake_restart(path):
        restarts.append(path)
        return {"ok": True, "steps": [{"cmd": "stop", "rc": 0}, {"cmd": "start", "rc": 0}]}
    return ls.Setup(cfg_path, lean=lean, restarter=fake_restart, features=features)


def changed_lines(old: str, new: str) -> tuple[list[str], list[str]]:
    a, b = old.splitlines(), new.splitlines()
    return [x for x in a if x not in b], [x for x in b if x not in a]


# ── catalogue ────────────────────────────────────────────────────────

def test_catalogue_in_production_chain_order(ls):
    assert [s["id"] for s in ls.STATIONS] == ["source", "ready", "work", "holds", "check", "release", "news", "control", "rnd"]
    assert [s["n"] for s in ls.STATIONS] == list(range(1, 10))
    order = {"master": 0, **{s["id"]: s["n"] for s in ls.STATIONS}}
    ranks = [order[f["station"]] for f in ls.FUNCTIONS]
    assert ranks == sorted(ranks), "functions must follow the chain order"
    ids = [f["id"] for f in ls.FUNCTIONS]
    assert ids[0] == "enforce"
    for before, after in [("board", "planner"), ("planner", "criterion"), ("criterion", "executors"),
                          ("executors", "decider"), ("decider", "probe_ui"), ("probe_ui", "release"),
                          ("release", "train"), ("train", "news"), ("news", "pace"), ("pace", "dash")]:
        assert ids.index(before) < ids.index(after)
    for f in ls.FUNCTIONS:
        assert f["title"] and f["explain"] and f["keys"], f["id"]
        assert f["control"] in {"always", "toggle_bool", "toggle_value", "toggle_member", "radio"}
        for p in f.get("params", []):
            assert p["key"] in f["keys"], (f["id"], p["key"])


def test_snapshot_reads_values_from_config(setup):
    snap = setup.snapshot()
    funcs = {f["id"]: f for s in snap["stations"] for f in s["functions"]}
    assert snap["master"]["option"] == "observe"
    assert funcs["planner"]["on"] and funcs["planner"]["values"]["planner.max_cards"] == 3
    assert funcs["release"]["option"] == "executor"
    assert funcs["train"]["on"] and funcs["train"]["values"]["release.batch"] == 3
    assert funcs["watch"]["on"] and funcs["watch"]["values"]["agents.watch"][0]["name"] == "Диспетчер"
    assert funcs["people"]["values"]["people"] == {"Татьяна Никитина": ["Татьяна", "Татьяне"]}
    assert funcs["probe_ui"]["on"] and funcs["probe_api"]["on"]
    assert funcs["decider"]["on"] is False  # default from lean
    assert funcs["pace"]["on"] and funcs["dash"]["values"]["dash.port"] == 18790
    assert snap["issues"] == []
    assert [s["id"] for s in snap["stations"]] == ["source", "ready", "work", "holds", "check", "release", "news", "control", "rnd"]


# ── writer ───────────────────────────────────────────────────────────

def test_edit_preserves_comments_and_unrelated_lines(setup, cfg_path):
    res = setup.apply({"planner": {"on": True, "params": {"max_cards": 4}}, "idle": {"params": {"idle_minutes": 20}}})
    assert res["ok"] and res["written"], res
    new = cfg_path.read_text(encoding="utf-8")
    removed, added = changed_lines(SAMPLE, new)
    assert removed == ["idle_minutes = 15                # андон простоя", "max_cards = 3"]
    assert added == ["idle_minutes = 20                # андон простоя", "max_cards = 4"]
    assert len(new.splitlines()) == len(SAMPLE.splitlines())
    assert '  "Правило один # не комментарий",' in new


def test_insert_missing_key_and_create_missing_table(setup, cfg_path):
    res = setup.apply({"decider": {"on": True, "params": {"owner_names": ["Владелец"], "batch": 2}},
                       "probe_capacity": {"params": {"probe_slots": 3}}})
    assert res["ok"], res
    new = cfg_path.read_text(encoding="utf-8")
    removed, added = changed_lines(SAMPLE, new)
    assert removed == [] and added[0] == "probe_slots = 3"  # only additions; every original line kept
    assert "\n[decider]\nenabled = true\nowner_names = [\"Владелец\"]\nbatch = 2\n" in new
    lim = new.split("[limits]\n", 1)[1].split("\n\n", 1)[0].splitlines()
    assert lim[-1] == "probe_slots = 3" and lim[0].startswith("in_progress = 1")
    data = tomllib.loads(new)
    assert data["decider"] == {"enabled": True, "owner_names": ["Владелец"], "batch": 2}


def test_people_and_watch_entries(setup, cfg_path):
    res = setup.apply({"people": {"on": True, "params": {"people": "Татьяна Никитина: Татьяна, Татьяне\nАнна Ким: Анна"}},
                       "watch": {"on": True, "params": {"watch": "Диспетчер = 01a21edb-dddd-7460-94e4-9188e6cdadce\n"
                                                                 "Второй = 11111111-2222-3333-4444-555555555555"}}})
    assert res["ok"], res
    data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    assert data["people"] == {"Татьяна Никитина": ["Татьяна", "Татьяне"], "Анна Ким": ["Анна"]}
    assert [w["name"] for w in data["agents"]["watch"]] == ["Диспетчер", "Второй"]
    assert "[[agents.watch]]                 # чат-сессии" in cfg_path.read_text(encoding="utf-8")
    res = setup.apply({"watch": {"on": False}})
    assert res["ok"]
    assert "watch" not in tomllib.loads(cfg_path.read_text(encoding="utf-8")).get("agents", {})


def test_multiline_list_rewritten_one_item_per_line(ls):
    text = 'title = "x"\n[a]\nitems = [\n    "p",\n    "q",\n]  # c\nz = 1\n'
    new = ls.edit_text(text, {"a.items": ["p", "r", "s"]})
    assert new == 'title = "x"\n[a]\nitems = [\n    "p",\n    "r",\n    "s",\n]  # c\nz = 1\n'


# ── refusals leave the file untouched ────────────────────────────────

def _no_side_files(cfg_path: Path) -> None:
    assert sorted(p.name for p in cfg_path.parent.iterdir()) == ["lean.toml"]


def test_loader_refusal_leaves_file_untouched(setup, cfg_path):
    before = cfg_path.read_bytes()
    res = setup.apply({"planner": {"on": True, "params": {"sources": ["../outside.md"]}}})
    assert not res["ok"]
    assert "внутри проекта" in res["errors"][0]["message"]
    assert res["errors"][0]["function"] == "planner"
    assert cfg_path.read_bytes() == before
    _no_side_files(cfg_path)


def test_param_range_refusal(setup, cfg_path):
    before = cfg_path.read_bytes()
    res = setup.apply({"planner": {"on": True, "params": {"max_cards": 9}}})
    assert not res["ok"] and "не больше 5" in res["errors"][0]["message"]
    res = setup.apply({"board": {"params": {"url": "http://example.com"}}})
    assert not res["ok"] and "не меняется" in res["errors"][0]["message"]
    res = setup.apply({"board": {"on": False}})
    assert not res["ok"] and "работает всегда" in res["errors"][0]["message"]
    assert cfg_path.read_bytes() == before
    _no_side_files(cfg_path)


def test_semantic_guard_refuses_inline_table(ls, lean, features, tmp_path):
    path = tmp_path / "p" / ".claude" / "lean.toml"
    path.parent.mkdir(parents=True)
    text = 'limits = { idle_minutes = 20 }\n[board]\nurl = "http://127.0.0.1:18999"\n'
    path.write_text(text, encoding="utf-8")
    s = ls.Setup(path, lean=lean, restarter=lambda p: {"ok": True}, features=features)
    res = s.apply({"idle": {"params": {"idle_minutes": 30}}})
    assert not res["ok"]
    assert path.read_text(encoding="utf-8") == text
    _no_side_files(path)


def test_stale_base_refused(setup, cfg_path):
    pre = setup.preview({"planner": {"on": False}})
    cfg_path.write_text(SAMPLE + "\n# правка рукой\n", encoding="utf-8")
    before = cfg_path.read_bytes()
    res = setup.apply({"planner": {"on": False}}, base_sha=pre["base_sha"])
    assert not res["ok"] and "изменился на диске" in res["errors"][0]["message"]
    assert cfg_path.read_bytes() == before


# ── backups, restart ─────────────────────────────────────────────────

def test_backup_rotation_keeps_last_ten(ls, setup, cfg_path):
    for i in range(12):
        res = setup.apply({"planner": {"on": True, "params": {"max_cards": 1 + i % 2 + (i % 3 == 0)}}})
        if res.get("written") is False:
            continue
        assert res["ok"], res
    backups = ls.backups_of(cfg_path)
    assert 1 <= len(backups) <= 10
    for _ in range(12):
        cur = tomllib.loads(cfg_path.read_text(encoding="utf-8"))["planner"]["max_cards"]
        assert setup.apply({"planner": {"on": True, "params": {"max_cards": 4 if cur != 4 else 2}}})["written"]
    backups = ls.backups_of(cfg_path)
    assert len(backups) == 10
    assert all(b.name.startswith("lean.toml.bak-") for b in backups)
    assert tomllib.loads(backups[-1].read_text(encoding="utf-8"))  # a backup is a whole valid config


def test_restart_is_injected_and_optional(setup, restarts, cfg_path):
    res = setup.apply({"dash": {"on": False}})
    assert res["ok"] and "restart" not in res and restarts == []
    res = setup.apply({"dash": {"on": True, "params": {"port": 18791}}}, restart=True)
    assert res["ok"] and res["restart"]["ok"] and restarts == [cfg_path.resolve()]


# ── dependencies ─────────────────────────────────────────────────────

def test_dependency_rules(ls, setup, cfg_path):
    before = cfg_path.read_bytes()
    res = setup.preview({"release": {"option": "owner"}})
    msgs = {e["function"]: e["message"] for e in res["errors"]}
    assert not res["ok"] and set(msgs) == {"train", "pace"}
    assert "«Агент»" in msgs["train"]
    res = setup.preview({"release": {"option": "owner"}, "train": {"on": False}, "pace": {"on": False}})
    assert res["ok"], res
    res = setup.preview({"probe_ui": {"on": False}, "probe_api": {"on": False}})
    assert not res["ok"] and res["errors"][0]["function"] == "release"
    res = setup.preview({"release": {"option": "cmd"}, "train": {"on": False}})
    assert not res["ok"] and any("команду выпуска" in e["message"] for e in res["errors"])
    res = setup.preview({"release": {"option": "cmd", "params": {"cmd": "make release"}}, "train": {"on": False}})
    assert res["ok"], res  # windows_note cleared by the option itself
    assert {c["key"] for c in res["changes"]} == {"release.mode", "release.cmd", "release.windows_note", "release.batch"}
    assert cfg_path.read_bytes() == before
    vals = {"release.mode": "owner", "release.batch": 1, "limits.target_releases_per_hour": 0, "probes.required": [],
            "board.criterion_fields": ["c"], "release.cmd": "", "release.windows_note": "", "news.enabled": False}
    assert ls.dependency_issues(ls.FUNCTIONS, vals) == []
    vals["release.batch"] = 2
    assert [i["function"] for i in ls.dependency_issues(ls.FUNCTIONS, vals)] == ["train"]


def test_toggle_needs_value_to_switch_on(setup, cfg_path):
    setup.apply({"people": {"on": False}})
    res = setup.preview({"people": {"on": True}})
    assert not res["ok"] and "Адресаты" in res["errors"][0]["message"]
    res = setup.preview({"train": {"on": False}})
    assert res["ok"] and res["changes"] == [{"key": "release.batch", "old": 3, "new": 1}]


# ── feature detection ────────────────────────────────────────────────

class _StubError(Exception):
    pass


def _stub(accept):
    class Stub:
        LeanError = _StubError

        @staticmethod
        def load_config(path):
            data = tomllib.loads(Path(path).read_text(encoding="utf-8"))
            if not accept(data):
                raise _StubError("нет")
            return object()
    return Stub


def test_detection_without_news_modes(ls):
    # accepts any news.mode: it does not know the key; an older lean also refuses the newer [release] keys
    stub = _stub(lambda d: not {"base_cmd", "precheck_cmd", "smoke_cmd"} & set(d.get("release", {})))
    feats = ls.detect_features(stub)
    assert feats == {"news.mode": [], "release.base_cmd": False, "release.precheck_cmd": False, "strategy": False,
                     "resources": False, "release.news_per_release": False, "rnd": False}
    train = next(f for f in ls.visible_functions(feats) if f["id"] == "train")  # an older lean without the news limit
    assert "release.news_per_release" not in {p["key"] for p in train["params"]} | set(train["keys"])
    assert "resources" not in [f["id"] for f in ls.visible_functions(feats)]  # an older lean without [[resources]]
    funcs = ls.visible_functions(feats)
    assert "base_cmd" not in [f["id"] for f in funcs]
    assert not {"strategy", "strategy_release"} & {f["id"] for f in funcs}  # an older lean without [strategy]
    assert "rnd" not in {f["id"] for f in funcs}  # an older lean without [rnd]
    release = next(f for f in funcs if f["id"] == "release")
    assert not {"release.precheck_cmd", "release.smoke_cmd"} & ({p["key"] for p in release["params"]} | set(release["keys"]))
    assert "release.precheck_cmd" in {p["key"] for p in next(f for f in ls.FUNCTIONS if f["id"] == "release")["params"]}
    news = next(f for f in funcs if f["id"] == "news")
    assert [o["value"] for o in news["options"]] == ["draft", "off"]
    assert news["options"][0]["sets"] == {"news.enabled": True}
    assert "news.mode" not in news["keys"]


def test_detection_with_some_news_modes(ls):
    stub = _stub(lambda d: d.get("news", {}).get("mode", "draft") in ("draft", "in_release"))
    feats = ls.detect_features(stub)
    assert feats["news.mode"] == ["in_release", "draft"] and feats["release.base_cmd"] is True
    news = next(f for f in ls.visible_functions(feats) if f["id"] == "news")
    assert [o["value"] for o in news["options"]] == ["in_release", "draft", "off"]


def test_news_off_and_unknown_option(setup, cfg_path):
    res = setup.preview({"news": {"option": "off"}})
    assert res["ok"] and res["changes"] == [{"key": "news.enabled", "old": True, "new": False}]
    res = setup.preview({"news": {"option": "loud"}})
    assert not res["ok"] and "недоступен" in res["errors"][0]["message"]


# ── HTTP: token and loopback ─────────────────────────────────────────

@pytest.fixture
def server(ls, setup):
    app = ls.SetupApp(setup, token="tok-123")
    srv = ls.make_server(app, 0)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield srv
    srv.shutdown()
    srv.server_close()


def _req(srv, method, path, body=None, headers=None):
    port = srv.server_address[1]
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    h = {"Host": f"127.0.0.1:{port}"}
    h.update(headers or {})
    conn.request(method, path, body=json.dumps(body).encode() if body is not None else None, headers=h)
    r = conn.getresponse()
    data = r.read()
    conn.close()
    return r.status, data


def test_http_page_api_and_csrf(server, cfg_path):
    status, page = _req(server, "GET", "/setup")
    assert status == 200 and b'content="tok-123"' in page and b"__LEAN_SETUP_TOKEN__" not in page
    status, data = _req(server, "GET", "/api/setup")
    assert status == 200 and json.loads(data)["stations"][0]["title"] == "Источник работы"
    body = {"functions": {"dash": {"on": False}}}
    before = cfg_path.read_bytes()
    status, _ = _req(server, "POST", "/api/setup/apply", body, {"Content-Type": "application/json"})
    assert status == 403
    status, _ = _req(server, "POST", "/api/setup/apply", body,
                     {"Content-Type": "application/json", "X-Lean-Setup-Token": "wrong"})
    assert status == 403
    status, _ = _req(server, "POST", "/api/setup/apply", body,
                     {"Content-Type": "text/plain", "X-Lean-Setup-Token": "tok-123"})
    assert status == 415
    status, _ = _req(server, "POST", "/api/setup/apply", body,
                     {"Content-Type": "application/json", "X-Lean-Setup-Token": "tok-123", "Host": "evil.example:80"})
    assert status == 403
    status, _ = _req(server, "POST", "/api/setup/apply", body,
                     {"Content-Type": "application/json", "X-Lean-Setup-Token": "tok-123", "Origin": "http://evil.example"})
    assert status == 403
    status, _ = _req(server, "GET", "/api/setup", headers={"Host": "rebind.example"})
    assert status == 403
    assert cfg_path.read_bytes() == before
    status, data = _req(server, "POST", "/api/setup/preview", body,
                        {"Content-Type": "application/json", "X-Lean-Setup-Token": "tok-123"})
    res = json.loads(data)
    assert status == 200 and res["ok"] and "+port = 0" in res["diff"] and "new_text" not in res
    assert cfg_path.read_bytes() == before
    status, data = _req(server, "POST", "/api/setup/apply", {**body, "base_sha": res["base_sha"]},
                        {"Content-Type": "application/json", "X-Lean-Setup-Token": "tok-123"})
    assert status == 200 and json.loads(data)["written"] is True
    assert tomllib.loads(cfg_path.read_text(encoding="utf-8"))["dash"]["port"] == 0
    after = cfg_path.read_bytes()
    status, data = _req(server, "POST", "/api/setup/apply", {"functions": {"planner": {"params": {"max_cards": 99}}}},
                        {"Content-Type": "application/json", "X-Lean-Setup-Token": "tok-123"})
    res = json.loads(data)  # a refusal is 422 with the same body, so scripts cannot mistake it for success
    assert status == 422 and res["ok"] is False and res["errors"][0]["key"] == "planner.max_cards"
    assert cfg_path.read_bytes() == after


def test_register_mounts_on_foreign_handler(ls, setup):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Dash(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"dash")

    srv = ThreadingHTTPServer(("127.0.0.1", 0), ls.register(Dash, ls.SetupApp(setup, token="t")))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        assert _req(srv, "GET", "/")[1] == b"dash"
        status, page = _req(srv, "GET", "/setup")
        assert status == 200 and b"lean-setup-token" in page
    finally:
        srv.shutdown()
        srv.server_close()


# ── CLI ──────────────────────────────────────────────────────────────

def test_cli_show_and_set(ls, cfg_path, capsys, monkeypatch):
    calls = []
    monkeypatch.setattr(ls, "restart_sync", lambda p: calls.append(p) or {"ok": True, "steps": []})
    assert ls.main(["--config", str(cfg_path), "show"]) == 0
    out = capsys.readouterr().out
    assert "☑ Планировщик очереди" in out and "☐ Решения за владельца" in out
    assert out.index("1. Источник работы") < out.index("5. Проверка") < out.index("8. Контроль")
    assert "Кто выпускает: ○ Владелец  ◉ Агент  ○ Команда" in out
    assert ls.main(["--config", str(cfg_path), "--json", "show"]) == 0
    assert json.loads(capsys.readouterr().out)["master"]["id"] == "enforce"
    before = cfg_path.read_bytes()
    assert ls.main(["--config", str(cfg_path), "set", "planner", "on", "max_cards=2", "--dry-run"]) == 0
    assert "+max_cards = 2" in capsys.readouterr().out and cfg_path.read_bytes() == before
    assert ls.main(["--config", str(cfg_path), "set", "release", "owner"]) == 2
    assert "Поезду выпуска" in capsys.readouterr().err and cfg_path.read_bytes() == before
    assert ls.main(["--config", str(cfg_path), "set", "planner", "on", "max_cards=2", "--restart"]) == 0
    assert "Записано" in capsys.readouterr().out and calls == [cfg_path.resolve()]
    assert tomllib.loads(cfg_path.read_text(encoding="utf-8"))["planner"]["max_cards"] == 2
    assert ls.main(["--config", str(cfg_path), "set", "nope", "on"]) == 2
    assert "неизвестная функция" in capsys.readouterr().err


# ── sweep: every function in every state on a full and a minimal config ──

MINIMAL = '[board]\nurl = "http://127.0.0.1:18999"\n'


def _states(f):
    if f["control"] == "radio":
        return [{"option": o["value"]} for o in f["options"]]
    if f["control"] == "always":
        return [{}]
    params = {"watch": {"watch": "Один = 11111111-2222-3333-4444-555555555555"}, "people": {"people": "Анна Ким: Анна"},
              "base_cmd": {"base_cmd": "git rev-parse origin/main"},
              "resources": {"resources": '[{"name": "vm", "capacity": 2, "stop_cmd": "true"}]'},
              "rnd": {"charter": "docs/rnd.md"}}.get(f["id"], {})
    return [{"on": True, "params": params}, {"on": False}]


@pytest.mark.parametrize("text", [SAMPLE, MINIMAL], ids=["sample", "minimal"])
def test_sweep_every_function_state_is_ok_or_plain_refusal(ls, lean, features, tmp_path, text):
    path = tmp_path / "s" / ".claude" / "lean.toml"
    path.parent.mkdir(parents=True)
    path.write_text(text, encoding="utf-8")
    s = ls.Setup(path, lean=lean, restarter=lambda p: {"ok": True}, features=features)
    guards = ("неразбираемый", "изменила бы лишнее", "внутренняя")
    applied = 0
    for f in s.funcs:
        for state in _states(f):
            res = s.preview({f["id"]: state})
            for e in res["errors"]:
                assert not any(g in e["message"] for g in guards), (f["id"], state, e)
            if res["ok"] and res["changes"]:
                applied += 1
                after = s.apply({f["id"]: state})
                assert after["ok"], (f["id"], state, after)
    assert applied >= 8
    assert path.read_text(encoding="utf-8").startswith(text.split("\n", 1)[0])


def test_preexisting_issue_does_not_block_unrelated_edit(ls, lean, features, tmp_path):
    path = tmp_path / "w" / ".claude" / "lean.toml"
    path.parent.mkdir(parents=True)
    path.write_text(MINIMAL + "[limits]\ntarget_releases_per_hour = 2\n", encoding="utf-8")  # lean accepts (doctor warns)
    s = ls.Setup(path, lean=lean, restarter=lambda p: {"ok": True}, features=features)
    res = s.preview({"planner": {"on": True, "params": {"sources": ["roadmap.md"]}}})
    assert res["ok"] and [w["function"] for w in res["warnings"]] == ["pace"]
    res = s.preview({"planner": {"on": True}})  # nothing to read: refused, the message names the field
    assert not res["ok"] and res["errors"][0]["key"] == "planner.sources"
    assert "хотя бы один документ" in res["errors"][0]["message"]


# ── owner-facing preview: comments, summary, field errors ───────────

def test_comment_quoting_old_number_is_marked_and_unmarked_on_revert(ls, setup, cfg_path):
    text = SAMPLE.replace("# андон простоя", "# андон простоя через 15 мин (план 150)")
    cfg_path.write_text(text, encoding="utf-8")
    res = setup.preview({"idle": {"params": {"idle_minutes": 20}}})
    assert res["ok"] and res["stale"] == [{"key": "limits.idle_minutes", "line": 16, "marked": True,
                                           "comment": "# андон простоя через 15 мин (план 150)",
                                           "message": "комментарий у limits.idle_minutes описывал прежнее значение — помечен «было»"}]
    assert setup.apply({"idle": {"params": {"idle_minutes": 20}}})["ok"]
    line = next(x for x in cfg_path.read_text(encoding="utf-8").splitlines() if x.startswith("idle_minutes"))
    assert line == "idle_minutes = 20                # (было: 15) андон простоя через 15 мин (план 150)"
    assert setup.apply({"idle": {"params": {"idle_minutes": 25}}})["ok"]  # the comment still describes 15
    assert "# (было: 15) андон простоя через 15 мин" in cfg_path.read_text(encoding="utf-8")
    assert setup.apply({"idle": {"params": {"idle_minutes": 15}}})["ok"]  # back to 15: the mark goes away
    assert cfg_path.read_text(encoding="utf-8") == text
    assert ls.refresh_comment("# процедура 15–25 мин", "1", "2") == "# процедура 15–25 мин"  # 1 is not in 15


def test_summary_and_header_comment_flag_for_radio_change(setup):
    res = setup.preview({"release": {"option": "owner"}, "train": {"on": False}, "pace": {"on": False}})
    assert res["ok"], res
    texts = [x["text"] for x in res["summary"]]
    assert texts == ["Кто выпускает: Агент → Владелец", "Поезд выпуска: выключается (было 3)",
                     "Андон темпа: выключается (было 2)"]
    keys = [x["key"] for x in res["stale"]]
    assert "[release]" in keys and "release.batch" in keys and "limits.target_releases_per_hour" in keys
    res = setup.preview({"idle": {"params": {"idle_minutes": 20}}})
    assert [x["text"] for x in res["summary"]] == ["Андон простоя · Минут простоя до сигнала: 15 → 20"]


def test_field_errors_carry_key_and_russian_quotes(setup):
    res = setup.preview({"planner": {"on": True, "params": {"max_cards": "abc"}}})
    err = res["errors"][0]
    assert err["function"] == "planner" and err["key"] == "planner.max_cards"
    assert "«abc»" in err["message"] and "'abc'" not in err["message"]
    res = setup.preview({"planner": {"on": True, "params": {"sources": ["../outside.md"]}}})
    assert res["errors"][0]["key"] == "planner.sources"


def test_news_default_option_marked(setup):
    snap = setup.snapshot()
    news = next(f for st in snap["stations"] for f in st["functions"] if f["id"] == "news")
    if any(o["value"] == "draft" for o in news["options"]):
        assert next(o for o in news["options"] if o["value"] == "draft").get("default") is True
    assert "news.mode" not in snap["explicit"] and "planner.enabled" in snap["explicit"]


def test_bad_json_param_is_plain_refusal(setup, cfg_path):
    res = setup.preview({"people": {"on": True, "params": {"people": "{oops"}}})
    assert not res["ok"] and "JSON не разбирается" in res["errors"][0]["message"]


def test_cli_json_after_subcommand_and_enforce_alias(ls, cfg_path, capsys):
    assert ls.main(["--config", str(cfg_path), "show", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["master"]["option"] == "observe"
    assert ls.main(["--config", str(cfg_path), "set", "enforce", "on", "--dry-run"]) == 0
    assert "+enforce = true             # наблюдение" in capsys.readouterr().out


def test_release_function_shows_precheck_and_smoke_params(setup, cfg_path, lean):
    snap = setup.snapshot()
    release = next(f for s in snap["stations"] for f in s["functions"] if f["id"] == "release")
    params = {p["key"]: p for p in release["params"]}
    assert {"release.precheck_cmd", "release.smoke_cmd"} <= set(params)
    assert "до сдачи работы" in params["release.precheck_cmd"]["hint"] and "код 0" in params["release.precheck_cmd"]["hint"]
    assert "откатывает только при её провале" in params["release.smoke_cmd"]["hint"]
    res = setup.apply({"release": {"option": "executor", "params": {"precheck_cmd": "scripts/admit.py --dry-run",
                                                                   "smoke_cmd": "scripts/smoke.sh"}}})
    assert res["ok"] and res["written"], res
    cfg = lean.load_config(cfg_path)  # validated through lean as every other key
    assert cfg.release["precheck_cmd"] == "scripts/admit.py --dry-run" and cfg.release["smoke_cmd"] == "scripts/smoke.sh"


def test_train_function_writes_the_news_limit(setup, cfg_path, lean, features):
    assert features["release.news_per_release"] is True
    snap = setup.snapshot()
    train = next(f for s in snap["stations"] for f in s["functions"] if f["id"] == "train")
    params = {p["key"]: p for p in train["params"]}
    assert "news_skip не считается" in params["release.news_per_release"]["hint"] and "0 — без ограничения" in params["release.news_per_release"]["hint"]
    res = setup.apply({"release": {"option": "executor"}, "train": {"on": True, "params": {"batch": 3, "news_per_release": 1}}})
    assert res["ok"] and res["written"], res
    cfg = lean.load_config(cfg_path)
    assert cfg.release["batch"] == 3 and cfg.release["news_per_release"] == 1


def test_readiness_station_explains_kinds_of_work_and_shows_the_field(ls, setup):
    f = ls.FUNC_BY_ID["work_kinds"]
    assert f["station"] == "ready" and f["control"] == "always" and f["keys"] == ["board.kind_field"]
    for word in ("change", "check", "doc", "ops", "одна независимая проверка результата", "без выпуска", "по умолчанию"):
        assert word in f["explain"], word
    assert f["params"][0]["readonly"] and "проверка" in f["params"][0]["hint"]
    ids = [x["id"] for x in ls.FUNCTIONS]
    assert ids.index("criterion") < ids.index("work_kinds") < ids.index("executors")
    snap = setup.snapshot()
    funcs = {x["id"]: x for s in snap["stations"] for x in s["functions"]}
    assert funcs["work_kinds"]["on"] and funcs["work_kinds"]["values"]["board.kind_field"] == "work_kind"
    assert snap["issues"] == []


def test_strategist_functions_sit_in_readiness_and_release_and_toggle_one_key(ls, lean, setup, cfg_path, features):
    assert features["strategy"] is True
    ids = [x["id"] for x in ls.FUNCTIONS]
    f_in, f_out = ls.FUNC_BY_ID["strategy"], ls.FUNC_BY_ID["strategy_release"]
    assert f_in["station"] == "ready" and f_out["station"] == "release"
    assert ids.index("work_kinds") < ids.index("strategy") < ids.index("executors")
    assert ids.index("train") < ids.index("strategy_release") < ids.index("news")
    assert f_in["key"] == f_out["key"] == "strategy.enabled"
    snap = setup.snapshot()
    funcs = {x["id"]: x for s in snap["stations"] for x in s["functions"]}
    assert funcs["strategy"]["on"] is False and funcs["strategy_release"]["on"] is False  # opt-in, default from lean
    assert funcs["strategy"]["values"]["strategy.batch"] == 5
    res = setup.preview({"strategy": {"on": True}})
    assert not res["ok"] and any("документ" in e["message"] for e in res["errors"]), res
    res = setup.apply({"strategy": {"on": True, "params": {"path": "docs/STRATEGY.md", "exempt_sources": ["владелец"], "batch": 3}}})
    assert res["ok"], res
    data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    assert data["strategy"] == {"enabled": True, "path": "docs/STRATEGY.md", "exempt_sources": ["владелец"], "batch": 3}
    assert lean.load_config(cfg_path).strategy["enabled"] is True
    funcs = {x["id"]: x for s in setup.snapshot()["stations"] for x in s["functions"]}
    assert funcs["strategy"]["on"] and funcs["strategy_release"]["on"]
    res = setup.apply({"strategy_release": {"on": False}})  # the release station switches the same filter off
    assert res["ok"], res
    assert tomllib.loads(cfg_path.read_text(encoding="utf-8"))["strategy"]["enabled"] is False


def test_strategy_hidden_for_a_lean_without_it(ls):
    funcs = ls.visible_functions({"news.mode": [], "release.base_cmd": True, "release.precheck_cmd": True, "strategy": False})
    assert not {"strategy", "strategy_release"} & {f["id"] for f in funcs}


def test_shared_resources_function_writes_and_removes_the_resources_tables(ls, setup, cfg_path, features, lean):
    assert features["resources"] is True
    ids = [x["id"] for x in ls.FUNCTIONS]
    assert ids.index("base_cmd") < ids.index("resources") < ids.index("parking")
    f = next(x for x in setup.snapshot()["stations"] if x["id"] == "work")["functions"]
    assert next(x for x in f if x["id"] == "resources")["on"] is False  # no [[resources]] in the file
    before = cfg_path.read_text(encoding="utf-8")
    res = setup.preview({"resources": {"on": True}})
    assert not res["ok"] and "чтобы включить" in res["errors"][0]["message"]
    vm = [{"name": "proof-vm", "capacity": 2, "start_cmd": "limactl start x", "stop_cmd": "limactl stop x",
           "check_cmd": "limactl list x --format '{{.Status}}' | grep -qx Running", "idle_stop_minutes": 10,
           "hint": "тяжёлые контейнеры", "cleanup_cmd": "scripts/clean-containers.sh", "cleanup_minutes": 5,
           "retry_stop_minutes": 15, "reserve_release": 1, "unused": None}]
    del vm[0]["unused"]
    res = setup.apply({"resources": {"on": True, "params": {"resources": json.dumps(vm, ensure_ascii=False)}}})
    assert res["ok"] and res["written"], res
    assert res["summary"][0]["text"] == "Общие ресурсы: включается (proof-vm ×2)"
    text = cfg_path.read_text(encoding="utf-8")
    assert text.startswith(before.rstrip("\n")) and "[[resources]]" in text  # appended, the rest untouched
    assert tomllib.loads(text)["resources"] == vm
    loaded = lean.load_config(cfg_path).resources[0]
    assert loaded["capacity"] == 2 and loaded["cleanup_cmd"] == "scripts/clean-containers.sh"
    assert (loaded["cleanup_minutes"], loaded["retry_stop_minutes"], loaded["reserve_release"]) == (5, 15, 1)
    res = setup.preview({"resources": {"params": {"resources": '[{"name": "proof-vm", "capacity": 0}]'}}})
    assert not res["ok"] and res["errors"][0]["function"] == "resources" and "capacity" in res["errors"][0]["message"]
    res = setup.preview({"resources": {"params": {"resources": "[{"}}})
    assert not res["ok"] and "JSON не разбирается" in res["errors"][0]["message"]
    res = setup.apply({"resources": {"on": False}})
    assert res["ok"] and "[[resources]]" not in cfg_path.read_text(encoding="utf-8")
    assert "resources" not in tomllib.loads(cfg_path.read_text(encoding="utf-8"))


def test_sub_minute_strategy_cooldown_does_not_lock_later_strategist_edits(setup, cfg_path):
    req = {"on": True, "params": {"path": "docs/strategy.md", "strategy_cooldown_minutes": 0.5}}
    assert setup.apply({"strategy": req})["ok"]
    snap = setup.snapshot()
    p = next(x for st in snap["stations"] for f in st["functions"] if f["id"] == "strategy" for x in f["params"]
             if x["key"] == "strategy.strategy_per_day")
    assert p["value"] == 2880 and p["derived"]
    # the panel round-trip sends the shown derived value back unchanged: accepted, not written
    res = setup.apply({"strategy": {"params": {"batch": 3, "strategy_per_day": 2880}}})
    assert res["ok"] and "strategy_per_day" not in cfg_path.read_text(encoding="utf-8"), res
    # an explicit value over the field maximum is still refused
    res = setup.apply({"strategy": {"params": {"strategy_per_day": 2000}}})
    assert not res["ok"] and "не больше 1440" in res["errors"][0]["message"], res


def test_strategy_per_day_shows_the_cooldown_default_and_is_not_frozen_by_other_edits(setup, cfg_path):
    snap = setup.snapshot()
    f = next(x for st in snap["stations"] for x in st["functions"] if x["id"] == "strategy")
    p = next(x for x in f["params"] if x["key"] == "strategy.strategy_per_day")
    assert "strategy.strategy_per_day" not in snap["explicit"]
    assert p["value"] == 144 and p["derived"] and p["hint"] == "не задано — по паузе: 24·60 / 10 = 144 за сутки", p
    req = {"on": True, "params": {"path": "docs/strategy.md", "strategy_cooldown_minutes": 20, "strategy_per_day": 144}}
    res = setup.apply({"strategy": req})  # the panel sends the shown (derived) value back unchanged: not written
    assert res["ok"] and "strategy.strategy_per_day" not in [c["key"] for c in res["changes"]], res
    assert "strategy.strategy_cooldown_minutes" in [c["key"] for c in res["changes"]], res
    assert "strategy_per_day" not in cfg_path.read_text(encoding="utf-8")
    snap = setup.snapshot()
    p = next(x for st in snap["stations"] for f in st["functions"] if f["id"] == "strategy" for x in f["params"]
             if x["key"] == "strategy.strategy_per_day")
    assert p["value"] == 72 and p["derived"]
    assert setup.apply({"strategy": {"params": {"strategy_per_day": 100}}})["ok"]
    snap = setup.snapshot()
    p = next(x for st in snap["stations"] for f in st["functions"] if f["id"] == "strategy" for x in f["params"]
             if x["key"] == "strategy.strategy_per_day")
    assert p["value"] == 100 and not p.get("derived") and "strategy.strategy_per_day" in snap["explicit"]


def test_rnd_lab_is_its_own_station_and_toggles_with_the_charter(ls, lean, setup, cfg_path, features):
    assert features["rnd"] is True
    f = ls.FUNC_BY_ID["rnd"]
    assert f["station"] == "rnd" and [x["id"] for x in ls.FUNCTIONS][-1] == "rnd" and f["key"] == "rnd.enabled"
    funcs = {x["id"]: x for s in setup.snapshot()["stations"] for x in s["functions"]}
    assert funcs["rnd"]["on"] is False and funcs["rnd"]["values"]["rnd.max_cards"] == 3  # opt-in, defaults from lean
    per_day = next(p for p in funcs["rnd"]["params"] if p["key"] == "rnd.study_per_day")
    assert per_day["value"] == 24 and per_day.get("derived")
    res = setup.preview({"rnd": {"on": True}})
    assert not res["ok"] and any("устав" in e["message"] for e in res["errors"]), res
    res = setup.apply({"rnd": {"on": True, "params": {"charter": "docs/lean_rnd_charter.md", "max_cards": 2}}})
    assert res["ok"], res
    data = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    assert data["rnd"] == {"enabled": True, "charter": "docs/lean_rnd_charter.md", "max_cards": 2}
    cfg = lean.load_config(cfg_path)
    assert cfg.rnd["enabled"] and cfg.rnd["charter"] == "docs/lean_rnd_charter.md" and cfg.rnd["out_dir"] == "reports/rnd"
    res = setup.apply({"rnd": {"on": False}})
    assert res["ok"] and tomllib.loads(cfg_path.read_text(encoding="utf-8"))["rnd"]["enabled"] is False


# ── project documents: mission, vision, strategy; R&D charter ────────

STRATEGY_DOC = """# Миссия, видение, стратегия Пробы

Вводный абзац.

## Миссия — зачем продукт существует
Сметчик получает точную смету.

## Видение
Ноль ручных правок.

## Стратегия — каким путём идём
Сначала точность.

### Что не делаем
Украшения.

## Как фильтровать (миссия → видение → стратегия)
По порядку.
"""


@pytest.fixture
def doc_setup(ls, lean, features, cfg_path):
    text = cfg_path.read_text(encoding="utf-8") + '\n[strategy]\nenabled = true\npath = "docs/strategy.md"\n'
    cfg_path.write_text(text, encoding="utf-8")
    doc = cfg_path.parent.parent / "docs" / "strategy.md"
    doc.parent.mkdir()
    doc.write_text(STRATEGY_DOC, encoding="utf-8")
    return ls.Setup(cfg_path, lean=lean, restarter=lambda p: {"ok": True, "steps": []}, features=features), doc


def test_docs_read_returns_sections_with_roles(doc_setup):
    setup, doc = doc_setup
    res = setup.docs()
    d = next(x for x in res["docs"] if x["id"] == "strategy")
    assert d["path"] == "docs/strategy.md" and d["text"] == STRATEGY_DOC and d["missing"] == [] and d["sha"]
    roles = {s["role"]: s for s in d["sections"] if s["role"]}
    assert set(roles) == {"Миссия", "Видение", "Стратегия"}  # no «Ценности» in this document
    assert roles["Миссия"]["name"].startswith("Миссия —") and roles["Миссия"]["body"] == "Сметчик получает точную смету."
    assert "### Что не делаем" in roles["Стратегия"]["body"]  # deeper headings stay inside their H2
    assert d["sections"][0]["level"] == 1 and d["sections"][0]["role"] == ""  # the title does not take «Миссия»
    assert not any(x["id"] == "rnd" for x in res["docs"])  # no charter configured


def test_docs_save_writes_backup_and_new_sha(ls, doc_setup):
    setup, doc = doc_setup
    d = setup.docs()["docs"][0]
    new = d["text"] + "\n## Ценности\nЧестность цифр.\n"
    code, res = setup.save_doc("strategy", new, d["sha"])
    assert code == 200 and res["ok"] and res["written"] and res["doc"]["sha"] == ls.sha(new)
    assert doc.read_text(encoding="utf-8") == new
    backups = ls.backups_of(doc)
    assert len(backups) == 1 and backups[0].read_text(encoding="utf-8") == STRATEGY_DOC and backups[0].name.startswith("strategy.md.bak-")
    assert any(s["role"] == "Ценности" for s in res["doc"]["sections"])


def test_docs_save_stale_sha_is_409_with_current_text(doc_setup):
    setup, doc = doc_setup
    d = setup.docs()["docs"][0]
    doc.write_text(STRATEGY_DOC + "\nправка из редактора\n", encoding="utf-8")
    code, res = setup.save_doc("strategy", STRATEGY_DOC + "\nмоя правка\n", d["sha"])
    assert code == 409 and not res["ok"] and "правка из редактора" in res["doc"]["text"]
    assert doc.read_text(encoding="utf-8").endswith("правка из редактора\n")


def test_docs_save_missing_section_or_empty_is_422(ls, doc_setup):
    setup, doc = doc_setup
    d = setup.docs()["docs"][0]
    code, res = setup.save_doc("strategy", "# Документ\n\n## Миссия\nА.\n\n## Стратегия\nБ.\n", d["sha"])
    assert code == 422 and res["missing"] == ["Видение"] and "«Видение»" in res["error"]
    code, res = setup.save_doc("strategy", "   \n", d["sha"])
    assert code == 422
    code, res = setup.save_doc("strategy", "## Миссия\n## Видение\n## Стратегия\n" + "я" * (ls.DOC_MAX_BYTES // 2), d["sha"])
    assert code == 422 and "КБ" in res["error"]
    assert doc.read_text(encoding="utf-8") == STRATEGY_DOC and not ls.backups_of(doc)


def test_docs_path_escaping_the_project_is_refused(ls, doc_setup, tmp_path):
    setup, doc = doc_setup
    outside = tmp_path / "outside.md"
    outside.write_text(STRATEGY_DOC, encoding="utf-8")
    doc.unlink()
    doc.symlink_to(outside)  # the loader refuses «..»; a symlink is the remaining way out of the root
    d = setup.docs()["docs"][0]
    assert not d["editable"] and "вне проекта" in d["error"] and d["text"] == ""
    code, res = setup.save_doc("strategy", STRATEGY_DOC + "x", ls.sha(STRATEGY_DOC))
    assert code == 403 and outside.read_text(encoding="utf-8") == STRATEGY_DOC
    code, _ = setup.save_doc("other", STRATEGY_DOC, "")
    assert code == 404


def test_docs_http_get_and_save_need_loopback_and_token(ls, doc_setup):
    setup, doc = doc_setup
    srv = ls.make_server(ls.SetupApp(setup, token="tok-9"), 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        status, data = _req(srv, "GET", "/api/setup/docs")
        d = json.loads(data)["docs"][0]
        assert status == 200 and d["id"] == "strategy" and d["sections"]
        assert _req(srv, "GET", "/api/setup/docs", headers={"Host": "rebind.example"})[0] == 403
        body = {"id": "strategy", "text": STRATEGY_DOC + "\nновое\n", "base_sha": d["sha"]}
        ok = {"Content-Type": "application/json", "X-Lean-Setup-Token": "tok-9"}
        assert _req(srv, "POST", "/api/setup/docs/save", body, {"Content-Type": "application/json"})[0] == 403
        assert _req(srv, "POST", "/api/setup/docs/save", body, {**ok, "Origin": "http://evil.example"})[0] == 403
        assert _req(srv, "POST", "/api/setup/docs/save", body, {**ok, "Host": "evil.example:80"})[0] == 403
        assert doc.read_text(encoding="utf-8") == STRATEGY_DOC
        status, data = _req(srv, "POST", "/api/setup/docs/save", body, ok)
        assert status == 200 and json.loads(data)["written"] and doc.read_text(encoding="utf-8").endswith("новое\n")
        status, data = _req(srv, "POST", "/api/setup/docs/save", body, ok)  # same base sha again
        assert status == 409 and json.loads(data)["doc"]["text"].endswith("новое\n")
    finally:
        srv.shutdown()
        srv.server_close()


def test_rnd_charter_listed_and_its_sections_enforced(ls, lean, features, cfg_path):
    cfg_path.write_text(cfg_path.read_text(encoding="utf-8") + '\n[rnd]\nenabled = true\ncharter = "docs/rnd.md"\n', encoding="utf-8")
    setup = ls.Setup(cfg_path, lean=lean, features=features)
    d = next(x for x in setup.docs()["docs"] if x["id"] == "rnd")
    assert d["exists"] is False and d["editable"] and d["sha"] == "" and d["required"] == ["Миссия", "Метрика", "Исследования"]
    code, res = setup.save_doc("rnd", "# Устав\n## Миссия\nА\n", "")
    assert code == 422 and res["missing"] == ["Метрика", "Исследования"]
    code, res = setup.save_doc("rnd", "# Устав\n## Миссия\nА\n## Метрика\nБ\n## Исследования\n1. Первое\n", "")
    assert code == 200 and (cfg_path.parent.parent / "docs" / "rnd.md").is_file() and res["backup"] == ""
