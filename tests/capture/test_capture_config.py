"""K9a: capture config (``capture.toml``, mode 600) and the denylist hot-reload helper.

Owner decisions (provisional): an unknown key or an out-of-range value is a ``ConfigError``
(exit 2) that names the key, never the value; browser markers and the denylist are add-only;
a reload that fails keeps the last good denylist. Tests never read the owner's real file.
"""

from __future__ import annotations

import logging
import re
import secrets
import traceback
from dataclasses import replace
from pathlib import Path

import pytest

from seesaw.capture.build import Limits
from seesaw.capture.config import (
    DEFAULT_URL,
    PASSWORD_ENV,
    CaptureSettings,
    ConfigError,
    NatsSettings,
    default_path,
    load,
    read_settings,
    reload_denylist,
    render,
    restart_keys,
)
from seesaw.capture.crops import CropConfig
from seesaw.capture.service import CaptureConfig
from seesaw.privacy.denylist import DEFAULT_BUNDLE_IDS, Denylist

GOLDEN = Path(__file__).parent / "golden" / "capture.toml"
SENTINEL = "s3ntinel" + secrets.token_hex(8)
"""Planted as a value in bad files: it must never appear in an error."""
ENV = {PASSWORD_ENV: "pw-" + secrets.token_hex(4)}


def write(tmp_path: Path, text: str | bytes, *, mode: int = 0o600) -> Path:
    path = tmp_path / "capture.toml"
    if isinstance(text, bytes):
        path.write_bytes(text)
    else:
        path.write_text(text, encoding="utf-8")
    path.chmod(mode)
    return path


def error_of(path: Path) -> ConfigError:
    with pytest.raises(ConfigError) as info:
        read_settings(path)
    return info.value


def everything_said(exc: BaseException) -> str:
    return str(exc) + "".join(traceback.format_exception(exc))


# --- defaults and the golden file ------------------------------------------------------------


def test_the_default_path_is_application_support() -> None:
    assert default_path() == Path.home() / "Library/Application Support/SeeSaw/capture.toml"


def test_a_missing_file_means_defaults(tmp_path: Path) -> None:
    settings = read_settings(tmp_path / "absent.toml")
    assert settings == CaptureSettings()
    assert settings.crops.enabled is False
    assert settings.nats == NatsSettings(url=DEFAULT_URL, heartbeat_s=30.0)
    assert settings.limits == Limits()


def test_crops_stay_disabled_unless_the_file_says_so(tmp_path: Path) -> None:
    assert read_settings(write(tmp_path, "[crops]\nmin_interval_s = 9\n")).crops == CropConfig(
        enabled=False, min_interval_s=9.0
    )
    assert read_settings(write(tmp_path, "[crops]\nenabled = true\n")).crops.enabled is True


def test_golden_file_loads_to_the_expected_settings(tmp_path: Path) -> None:
    path = write(tmp_path, GOLDEN.read_text(encoding="utf-8"))
    assert read_settings(path) == CaptureSettings(
        denylist_extra=("com.example.Diary", "com.example.Bank"),
        adapter_overrides=(
            ("com.example.ChromiumFork", "browser"),
            ("com.example.NativeEditor", "generic"),
        ),
        browser_title_markers=("sekrit mode",),
        limits=Limits(text_bytes=4096, title_chars=256, document_chars=512, url_chars=1024),
        crops=CropConfig(enabled=False, min_interval_s=10.0),
        nats=NatsSettings(url="nats://127.0.0.1:4333", heartbeat_s=15.0),
    )


def test_golden_round_trip(tmp_path: Path) -> None:
    golden = read_settings(write(tmp_path, GOLDEN.read_text(encoding="utf-8")))
    again = read_settings(write(tmp_path, render(golden)))
    assert again == golden
    assert read_settings(write(tmp_path, render(CaptureSettings()))) == CaptureSettings()


def test_render_escapes_strings(tmp_path: Path) -> None:
    odd = CaptureSettings(denylist_extra=('com.example."quoted"\\x', "com.example.ünï"))
    assert read_settings(write(tmp_path, render(odd))) == odd


# --- mapping onto what capture already consumes ----------------------------------------------


def test_maps_onto_the_service_config_denylist_and_registry(tmp_path: Path) -> None:
    settings = read_settings(write(tmp_path, GOLDEN.read_text(encoding="utf-8")))
    assert settings.capture_config() == CaptureConfig(limits=settings.limits, crops=settings.crops)
    denylist = settings.denylist()
    assert "com.example.diary" in denylist
    assert denylist.bundle_ids >= DEFAULT_BUNDLE_IDS
    registry = settings.registry()
    assert registry("com.example.ChromiumFork").adapter_id == "browser"
    assert registry("com.example.NativeEditor").adapter_id == "generic"


# --- password: environment only --------------------------------------------------------------


def test_load_takes_the_password_from_the_environment_only(tmp_path: Path) -> None:
    settings = load(tmp_path / "absent.toml", ENV)
    assert settings.nats.password == ENV[PASSWORD_ENV]
    assert ENV[PASSWORD_ENV] not in repr(settings)


def test_load_without_a_password_is_a_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match=PASSWORD_ENV):
        load(tmp_path / "absent.toml", {})


def test_a_password_in_the_file_is_an_unknown_key(tmp_path: Path) -> None:
    exc = error_of(write(tmp_path, f'[nats]\npassword = "{SENTINEL}"\n'))
    assert "nats.password" in str(exc)
    assert PASSWORD_ENV in str(exc)
    assert SENTINEL not in everything_said(exc)


def test_load_url_argument_overrides_the_file(tmp_path: Path) -> None:
    path = write(tmp_path, '[nats]\nurl = "nats://127.0.0.1:4333"\n')
    assert load(path, ENV, url="nats://127.0.0.1:5999").nats.url == "nats://127.0.0.1:5999"
    with pytest.raises(ConfigError, match="url"):
        load(path, ENV, url="http://example.com")


@pytest.mark.parametrize(
    "url",
    [
        "nats://example.com:4222",
        "nats://10.0.0.5:4222",
        "tls://nats.internal:4222",
        "nats://localhost:4222",  # loopback by address only (DESIGN 9.3)
    ],
)
def test_a_non_loopback_nats_url_is_refused(tmp_path: Path, url: str) -> None:
    """NFR-S1 (PR #38 review): capture talks only to a NATS server on this Mac."""
    with pytest.raises(ConfigError, match="loopback"):
        load(write(tmp_path, f'[nats]\nurl = "{url}"\n'), ENV)
    with pytest.raises(ConfigError, match="loopback"):
        load(write(tmp_path, ""), ENV, url=url)


@pytest.mark.parametrize("url", ["nats://127.0.0.1:4222", "nats://[::1]:4222", "tls://127.0.0.2:1"])
def test_a_loopback_nats_url_is_accepted(tmp_path: Path, url: str) -> None:
    assert load(write(tmp_path, ""), ENV, url=url).nats.url == url


@pytest.mark.parametrize(
    ("bundle_id", "adapter_id"),
    [
        ("com.google.Chrome", "safari"),  # loses Chromium's Incognito/InPrivate markers
        ("com.apple.Safari", "browser"),  # loses Safari's markers
        ("com.google.Chrome", "browser"),  # even its own: built-ins are not re-routed
    ],
)
def test_a_built_in_browser_cannot_be_re_routed(
    tmp_path: Path, bundle_id: str, adapter_id: str
) -> None:
    """PR #38 review: Chrome -> ``safari`` would capture Incognito windows."""
    text = f'[adapters.overrides]\n"{bundle_id}" = "{adapter_id}"\n'
    with pytest.raises(ConfigError, match="built-in browser"):
        load(write(tmp_path, text), ENV)


# --- unknown keys and out-of-range values: named, never echoed --------------------------------


@pytest.mark.parametrize(
    ("text", "key"),
    [
        (f'unknown = "{SENTINEL}"\n', "unknown"),
        (f'[limits]\nfoo = "{SENTINEL}"\n', "limits.foo"),
        (f'[crops]\nenable = "{SENTINEL}"\n', "crops.enable"),
        (f'[denylist]\nremove = ["{SENTINEL}"]\n', "denylist.remove"),
        (f'[browser]\ntitle_markers = ["{SENTINEL}"]\n', "browser.title_markers"),
        (f'[adapters]\nroutes = {{x = "{SENTINEL}"}}\n', "adapters.routes"),
    ],
)
def test_unknown_key_is_named(tmp_path: Path, text: str, key: str) -> None:
    exc = error_of(write(tmp_path, text))
    assert f"unknown key '{key}'" in str(exc)
    assert SENTINEL not in everything_said(exc)


@pytest.mark.parametrize(
    ("text", "key"),
    [
        ("[limits]\ntext_bytes = 0\n", "limits.text_bytes"),
        ("[limits]\ntext_bytes = 8193\n", "limits.text_bytes"),
        ("[limits]\ntitle_chars = 513\n", "limits.title_chars"),
        ("[limits]\ndocument_chars = -1\n", "limits.document_chars"),
        ("[limits]\nurl_chars = 2049\n", "limits.url_chars"),
        ("[crops]\nmin_interval_s = 0\n", "crops.min_interval_s"),
        ("[crops]\nmin_interval_s = 3601\n", "crops.min_interval_s"),
        ("[crops]\nmin_interval_s = nan\n", "crops.min_interval_s"),
        ("[crops]\nmin_interval_s = inf\n", "crops.min_interval_s"),
        ("[nats]\nheartbeat_s = 0.0\n", "nats.heartbeat_s"),
        ("[nats]\nheartbeat_s = 3601\n", "nats.heartbeat_s"),
    ],
)
def test_out_of_range_value_names_the_key_only(tmp_path: Path, text: str, key: str) -> None:
    exc = error_of(write(tmp_path, text))
    assert str(exc).startswith(key)
    value = text.split("= ")[1].strip()
    assert value not in str(exc).removeprefix(key).split("between")[0]


@pytest.mark.parametrize(
    ("text", "key"),
    [
        (f'[limits]\ntext_bytes = "{SENTINEL}"\n', "limits.text_bytes"),
        ("[limits]\ntext_bytes = true\n", "limits.text_bytes"),
        ("[limits]\ntext_bytes = 100.5\n", "limits.text_bytes"),
        (f'[crops]\nenabled = "{SENTINEL}"\n', "crops.enabled"),
        ("[crops]\nenabled = 1\n", "crops.enabled"),
        ("[crops]\nmin_interval_s = true\n", "crops.min_interval_s"),
        (f'[denylist]\nextra = "{SENTINEL}"\n', "denylist.extra"),
        (f'[denylist]\nextra = ["ok.id", 7, "{SENTINEL}"]\n', "denylist.extra"),
        ('[denylist]\nextra = ["   "]\n', "denylist.extra"),
        (f'[denylist]\nextra = ["{SENTINEL}\\u0001"]\n', "denylist.extra"),
        (f'[denylist]\nextra = ["{SENTINEL * 20}"]\n', "denylist.extra"),
        (f'[browser]\nextra_title_markers = ["{SENTINEL * 5}"]\n', "browser.extra_title_markers"),
        ('[browser]\nextra_title_markers = [" "]\n', "browser.extra_title_markers"),
        (f'[nats]\nurl = "http://{SENTINEL}.example"\n', "nats.url"),
        (f'[nats]\nurl = "nats://user:{SENTINEL}@127.0.0.1:4222"\n', "nats.url"),
        (f'[nats]\nurl = "nats://{SENTINEL}@127.0.0.1:4222"\n', "nats.url"),
        ('[nats]\nurl = "nats://"\n', "nats.url"),
        (f'[nats]\nurl = "nats://127.0.0.1:{SENTINEL}"\n', "nats.url"),
        (f'[nats]\nurl = ["{SENTINEL}"]\n', "nats.url"),
        (f'limits = "{SENTINEL}"\n', "limits"),
        (f'[adapters]\noverrides = "{SENTINEL}"\n', "adapters.overrides"),
    ],
)
def test_bad_value_error_names_the_key_never_the_value(tmp_path: Path, text: str, key: str) -> None:
    exc = error_of(write(tmp_path, text))
    assert key in str(exc)
    assert SENTINEL not in everything_said(exc)


def test_override_naming_an_unknown_adapter(tmp_path: Path) -> None:
    exc = error_of(write(tmp_path, f'[adapters.overrides]\n"com.example.x" = "{SENTINEL}"\n'))
    assert "adapters.overrides" in str(exc)
    assert "com.example.x" in str(exc)  # a key: named
    assert SENTINEL not in everything_said(exc)


def test_override_repeating_a_bundle_id_case_insensitively(tmp_path: Path) -> None:
    text = '[adapters.overrides]\n"com.example.X" = "browser"\n"com.example.x" = "generic"\n'
    assert "repeats" in str(error_of(write(tmp_path, text)))


def test_unquoted_dotted_bundle_id_gets_a_hint(tmp_path: Path) -> None:
    exc = error_of(write(tmp_path, '[adapters.overrides]\ncom.example.x = "browser"\n'))
    assert "quote" in str(exc)


@pytest.mark.parametrize("adapter", ["generic", "generic-web", "terminal"])
@pytest.mark.parametrize(
    "bundle_id",
    [
        "com.google.Chrome",
        "COM.APPLE.SAFARI",
        "org.chromium.Chromium",
        "com.google.Chrome.app.iclpmlnembjacejeakihmcahmdoobmnl",
    ],
)
def test_an_override_cannot_take_a_built_in_browser_off_its_private_window_check(
    tmp_path: Path, bundle_id: str, adapter: str
) -> None:
    exc = error_of(write(tmp_path, f'[adapters.overrides]\n"{bundle_id}" = "{adapter}"\n'))
    assert "private-window" in str(exc)


@pytest.mark.parametrize(
    "text",
    [
        f"[nats]\nurl = {SENTINEL}\n",  # bare value
        f'[nats]\nurl = "a"\nurl = "{SENTINEL}"\n',  # duplicate key
        f'[nats]\nurl = "{SENTINEL}\n',  # unterminated string
    ],
)
def test_invalid_toml_reports_only_the_position(tmp_path: Path, text: str) -> None:
    """Exactly the position: tomllib's own message never reaches the owner (it may quote
    the document in some future version)."""
    exc = error_of(write(tmp_path, text))
    assert re.fullmatch(r"capture\.toml is not valid TOML \(line \d+, column \d+\)", str(exc))
    assert SENTINEL not in everything_said(exc)


def test_invalid_utf8_is_refused_without_echoing_bytes(tmp_path: Path) -> None:
    exc = error_of(write(tmp_path, b'[denylist]\nextra = ["' + SENTINEL.encode() + b'\xff"]\n'))
    assert "UTF-8" in str(exc)
    assert SENTINEL not in everything_said(exc)
    assert "xff" not in everything_said(exc)


def test_an_oversized_file_is_refused(tmp_path: Path) -> None:
    assert "larger" in str(error_of(write(tmp_path, "#" * (64 * 1024 + 1))))


# --- mode 600 --------------------------------------------------------------------------------


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o620, 0o602, 0o660, 0o666])
def test_a_file_others_can_read_or_write_is_refused(tmp_path: Path, mode: int) -> None:
    exc = error_of(write(tmp_path, "", mode=mode))
    assert "600" in str(exc)


@pytest.mark.parametrize("mode", [0o600, 0o400])
def test_owner_only_modes_are_accepted(tmp_path: Path, mode: int) -> None:
    assert read_settings(write(tmp_path, "", mode=mode)) == CaptureSettings()


def test_a_directory_is_not_a_config_file(tmp_path: Path) -> None:
    path = tmp_path / "capture.toml"
    path.mkdir(mode=0o700)
    assert "regular file" in str(error_of(path))


# --- denylist hot reload: add-only, last good on any failure ---------------------------------


def test_reload_adds_the_files_entries_to_the_default(tmp_path: Path) -> None:
    path = write(tmp_path, '[denylist]\nextra = ["com.example.Diary"]\n')
    denylist, ok = reload_denylist(path, Denylist.default())
    assert ok
    assert denylist.bundle_ids == DEFAULT_BUNDLE_IDS | {"com.example.Diary"}


@pytest.mark.parametrize("default_id", sorted(DEFAULT_BUNDLE_IDS))
def test_a_reload_can_never_lift_a_default_entry(tmp_path: Path, default_id: str) -> None:
    """Even from a last-good set that somehow lacks it, and whatever the file says."""
    path = write(tmp_path, '[denylist]\nextra = ["com.example.Other"]\n')
    weakened = Denylist(frozenset({"com.example.Only"}))
    denylist, ok = reload_denylist(path, weakened)
    assert ok
    assert default_id in denylist


def test_a_reload_with_an_empty_file_keeps_every_default(tmp_path: Path) -> None:
    denylist, ok = reload_denylist(write(tmp_path, ""), Denylist.default())
    assert ok
    assert denylist.bundle_ids == DEFAULT_BUNDLE_IDS


def test_a_reload_never_lifts_an_extra_removal_waits_for_a_restart(tmp_path: Path) -> None:
    """Owner decision 2026-12-10: a hot reload only adds. A valid but shorter file (an
    editor's empty write mid-save, or a deleted line) cannot lift an extra while capture
    runs; removing one takes effect on restart, through ``load``."""
    last = Denylist.default().with_extra(["com.example.Diary"])
    path = write(tmp_path, '[denylist]\nextra = ["com.example.Notes"]\n')
    denylist, ok = reload_denylist(path, last)
    assert ok
    assert "com.example.Diary" in denylist  # kept until restart
    assert "com.example.Notes" in denylist  # added now
    denylist, ok = reload_denylist(write(tmp_path, ""), denylist)
    assert ok
    assert {"com.example.Diary", "com.example.Notes"} <= denylist.bundle_ids


@pytest.mark.parametrize(
    "bad",
    [
        "[denylist\nextra = [",  # not TOML
        '[denylist]\nextra = "com.example.x"\n',  # wrong type
        '[denylist]\nextra = ["com.example.x"]\n[limits]\ntext_bytes = 0\n',  # bad elsewhere
        '[denylist]\nextra = ["com.example.x"]\nsurprise = 1\n',  # unknown key elsewhere
        b"\xff\xfe",  # not UTF-8
    ],
)
def test_a_corrupt_file_keeps_the_last_good_set(
    tmp_path: Path, bad: str | bytes, caplog: pytest.LogCaptureFixture
) -> None:
    last = Denylist.default().with_extra(["com.example.Diary"])
    with caplog.at_level(logging.WARNING, logger="seesaw"):
        denylist, ok = reload_denylist(write(tmp_path, bad), last)
    assert not ok
    assert denylist is last
    assert [r.event for r in caplog.records] == ["capture_denylist_reload_failed"]  # type: ignore[attr-defined]


def test_a_file_that_became_readable_by_others_keeps_the_last_good_set(tmp_path: Path) -> None:
    last = Denylist.default().with_extra(["com.example.Diary"])
    path = write(tmp_path, '[denylist]\nextra = ["com.example.Other"]\n', mode=0o644)
    assert reload_denylist(path, last) == (last, False)


def test_a_deleted_file_keeps_the_last_good_set(tmp_path: Path) -> None:
    """Fail closed: a missing file on reload is not "back to defaults"."""
    last = Denylist.default().with_extra(["com.example.Diary"])
    assert reload_denylist(tmp_path / "gone.toml", last) == (last, False)


def test_reload_logs_no_path_and_no_value(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    deep = tmp_path / ("d" * 100) / ("e" * 100)
    deep.mkdir(parents=True)
    path = write(deep, f'[denylist]\nextra = "{SENTINEL}"\n')
    with caplog.at_level(logging.INFO, logger="seesaw"):
        reload_denylist(path, Denylist.default())
    assert caplog.records
    assert SENTINEL not in caplog.text
    assert str(deep) not in caplog.text


def test_settings_replace_keeps_password_out_of_repr() -> None:
    s = replace(CaptureSettings(), nats=NatsSettings(password=SENTINEL))
    assert SENTINEL not in repr(s)


# --- K9b: the password from fnox when the environment has none (owner decision 1) -----------


def test_secrets_fnox_must_be_an_absolute_path(tmp_path: Path) -> None:
    ok = read_settings(write(tmp_path, '[secrets]\nfnox = "/usr/local/bin/fnox"\n'))
    assert ok.fnox == "/usr/local/bin/fnox"
    assert read_settings(write(tmp_path, "")).fnox is None
    for bad in ('"fnox"', '"./fnox"', '""', "1", f'"/bin/{SENTINEL}\\u0007"'):
        exc = error_of(write(tmp_path, f"[secrets]\nfnox = {bad}\n"))
        assert "secrets.fnox" in str(exc)
        assert SENTINEL not in everything_said(exc)


def test_secrets_round_trip(tmp_path: Path) -> None:
    s = CaptureSettings(fnox="/opt/x/fnox")
    assert read_settings(write(tmp_path, render(s))) == s
    assert "# fnox = " in render(CaptureSettings())  # the default, as a hint


def test_load_asks_fetch_only_when_the_environment_has_no_password(tmp_path: Path) -> None:
    asked: list[str | None] = []

    def fetch(fnox: str | None) -> str:
        asked.append(fnox)
        return SENTINEL

    assert load(tmp_path / "absent.toml", ENV, fetch=fetch).nats.password == ENV[PASSWORD_ENV]
    assert asked == []
    settings = load(tmp_path / "absent.toml", {}, fetch=fetch)
    assert settings.nats.password == SENTINEL
    assert asked == [None]
    path = write(tmp_path, '[secrets]\nfnox = "/opt/x/fnox"\n')
    load(path, {}, fetch=fetch)
    assert asked == [None, "/opt/x/fnox"]


def test_load_reads_the_file_before_fetching(tmp_path: Path) -> None:
    """A bad file exits 2 without running fnox."""

    def fetch(fnox: str | None) -> str:
        raise AssertionError("must not fetch")

    with pytest.raises(ConfigError):
        load(write(tmp_path, "[nats]\nnope = 1\n"), {}, fetch=fetch)


def test_load_passes_a_fetch_failure_through(tmp_path: Path) -> None:
    from seesaw.fnox import PasswordUnavailable

    def fetch(fnox: str | None) -> str:
        raise PasswordUnavailable("TimeoutExpired")

    with pytest.raises(PasswordUnavailable):
        load(tmp_path / "absent.toml", {}, fetch=fetch)


# --- K9b: the install script creates the file once ----------------------------------------------


def test_create_default_writes_mode_600_defaults_with_crops_off(tmp_path: Path) -> None:
    from seesaw.capture.config import create_default

    path = tmp_path / "SeeSaw" / "capture.toml"
    assert create_default(path) is True
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    settings = read_settings(path)
    assert settings == CaptureSettings()
    assert settings.crops.enabled is False
    assert "enabled = false" in path.read_text()


def test_create_default_never_overwrites(tmp_path: Path) -> None:
    from seesaw.capture.config import create_default

    path = write(tmp_path, '[denylist]\nextra = ["com.example.Mine"]\n')
    before = path.read_bytes()
    assert create_default(path) is False
    assert path.read_bytes() == before


def test_create_default_does_not_follow_a_symlink(tmp_path: Path) -> None:
    from seesaw.capture.config import create_default

    target = tmp_path / "elsewhere"
    link = tmp_path / "capture.toml"
    link.symlink_to(target)
    assert create_default(link) is False
    assert not target.exists()


def test_log_level_is_optional_and_round_trips(tmp_path: Path) -> None:
    assert CaptureSettings().log_level is None
    s = CaptureSettings(log_level="debug")
    assert read_settings(write(tmp_path, render(s))) == s
    assert read_settings(write(tmp_path, '[log]\nlevel = "WARNING"\n')).log_level == "warning"
    assert '# level = "info"' in render(CaptureSettings())  # the default, as a hint


@pytest.mark.parametrize("bad", ['"loud"', "10", "true", '""'])
def test_a_bad_log_level_is_named(tmp_path: Path, bad: str) -> None:
    exc = error_of(write(tmp_path, f"[log]\nlevel = {bad}\n"))
    assert "log.level" in str(exc)


# --- issue #44: what a reload cannot apply ---------------------------------------------------


def test_restart_keys_name_every_setting_a_reload_cannot_apply() -> None:
    started = CaptureSettings()
    now = CaptureSettings(
        denylist_extra=("com.example.Diary",),  # applies live: not listed
        adapter_overrides=(("com.example.App", "generic"),),
        browser_title_markers=("Incognito-ish",),
        limits=replace(Limits(), text_bytes=4096),
        crops=CropConfig(enabled=True, min_interval_s=9.0),
        nats=NatsSettings(url="nats://127.0.0.1:4223", heartbeat_s=60.0),
        fnox="/opt/fnox",
        log_level="debug",
    )
    assert restart_keys(started, now) == (
        "adapters.overrides",
        "browser.title_markers",
        "limits",
        "crops.enabled",
        "crops.min_interval_s",
        "nats.url",
        "nats.heartbeat_s",
        "secrets.fnox",
        "log.level",
    )


def test_restart_keys_ignore_the_denylist_and_the_password() -> None:
    started = replace(CaptureSettings(), nats=NatsSettings(password="from-env"))  # noqa: S106
    now = CaptureSettings(denylist_extra=("com.example.Diary",))
    assert restart_keys(started, now) == ()


def test_every_setting_is_either_reloaded_live_or_named_by_restart_keys() -> None:
    """PR #52 review: a field added later must not drop out of the restart log unseen.
    Changing each field alone must make ``restart_keys`` name it, unless it is applied
    live or is not in the file."""
    import dataclasses

    live_or_not_in_file = {
        "denylist_extra",
        "known_apps.apps",  # its own file, reloaded live (DESIGN 5.2)
        "known_apps.folded",
        "nats.password",
        "overridden",
    }
    samples: dict[type, object] = {
        bool: True,
        int: 7,
        float: 7.5,
        str: "x",
    }

    def changed(value: object) -> object:
        if dataclasses.is_dataclass(value):
            return None  # nested: handled field by field below
        if isinstance(value, tuple):
            return (*value, ("a.b", "generic") if value and isinstance(value[0], tuple) else "a")
        if value is None:
            return "x"
        if isinstance(value, bool):
            return not value
        return samples[type(value)] if value != samples[type(value)] else type(value)(1)

    base = CaptureSettings()
    for f in dataclasses.fields(CaptureSettings):
        value = getattr(base, f.name)
        if dataclasses.is_dataclass(value):
            for sub in dataclasses.fields(value):
                name = f"{f.name}.{sub.name}"
                if name in live_or_not_in_file:
                    continue
                now = replace(
                    base,
                    **{f.name: replace(value, **{sub.name: changed(getattr(value, sub.name))})},
                )
                keys = restart_keys(base, now)
                assert keys, f"{name} changes are not reported"
            continue
        if f.name in live_or_not_in_file:
            continue
        now = replace(base, **{f.name: changed(value)})
        assert restart_keys(base, now), f"{f.name} changes are not reported"


# --- issue #48: arguments, then the environment, then capture.toml ---------------------------


def test_capture_reads_the_url_from_the_environment_between_the_argument_and_the_file(
    tmp_path: Path,
) -> None:
    path = write(tmp_path, '[nats]\nurl = "nats://127.0.0.1:4333"\n')
    env = {**ENV, "SEESAW_NATS_URL": "nats://127.0.0.1:4444"}
    assert load(path, env).nats.url == "nats://127.0.0.1:4444"
    assert load(path, env, url="nats://127.0.0.1:5999").nats.url == "nats://127.0.0.1:5999"
    assert load(path, ENV).nats.url == "nats://127.0.0.1:4333"


def test_a_bad_url_in_the_environment_names_it(tmp_path: Path) -> None:
    env = {**ENV, "SEESAW_NATS_URL": "nats://10.9.8.7:4222"}
    with pytest.raises(ConfigError, match=r"^SEESAW_NATS_URL") as info:
        load(write(tmp_path, ""), env)
    assert "10.9.8.7" not in str(info.value)


def test_capture_reads_the_heartbeat_from_the_environment_over_the_file(tmp_path: Path) -> None:
    path = write(tmp_path, "[nats]\nheartbeat_s = 15.0\n")
    assert load(path, ENV).nats.heartbeat_s == 15.0
    env = {**ENV, "SEESAW_CAPTURE_HEARTBEAT_S": "5"}
    assert load(path, env).nats.heartbeat_s == 5.0
    assert load(path, {**ENV, "SEESAW_CAPTURE_HEARTBEAT_S": ""}).nats.heartbeat_s == 15.0


@pytest.mark.parametrize("raw", ["fast", "0", "nan", "99999"])
def test_a_bad_heartbeat_in_the_environment_names_it(tmp_path: Path, raw: str) -> None:
    env = {**ENV, "SEESAW_CAPTURE_HEARTBEAT_S": raw}
    with pytest.raises(ConfigError, match=r"^SEESAW_CAPTURE_HEARTBEAT_S") as info:
        load(write(tmp_path, ""), env)
    assert raw not in str(info.value) or raw in ("0",)


def test_a_file_key_overridden_at_start_never_reads_as_needing_a_restart(tmp_path: Path) -> None:
    """PR #53 review: with ``--url`` or the environment winning, editing the file's value
    changes nothing even after a restart, so a reload must not say it needs one."""
    path = write(tmp_path, '[nats]\nurl = "nats://127.0.0.1:4333"\nheartbeat_s = 15.0\n')
    env = {
        **ENV,
        "SEESAW_NATS_URL": "nats://127.0.0.1:4444",
        "SEESAW_CAPTURE_HEARTBEAT_S": "5",
    }
    started = load(path, env)
    assert started.overridden == frozenset({"nats.url", "nats.heartbeat_s"})
    now = read_settings(
        write(tmp_path, '[nats]\nurl = "nats://127.0.0.1:4999"\nheartbeat_s = 20.0\n')
    )
    assert restart_keys(started, now) == ()
    assert load(path, ENV, url="nats://127.0.0.1:5999").overridden == frozenset({"nats.url"})
    assert load(path, ENV).overridden == frozenset()
