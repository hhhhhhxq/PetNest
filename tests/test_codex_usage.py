"""Codex account quota, local token correlation, and account history."""

from __future__ import annotations

from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
import json
from io import StringIO
import os
from pathlib import Path
from typing import Any

import pytest

import petnest.core.codex_usage as codex_usage_module
from petnest.core.codex_usage import (
    AccountTokenSummary,
    CodexApiPricingBucket,
    CodexAccount,
    CodexAccountObservationStore,
    CodexManualAttributionStore,
    CodexDeviceUsageSnapshot,
    CodexDeviceUsageStore,
    CodexModelUsage,
    CodexReasoningUsage,
    CodexRateLimit,
    CodexRateWindow,
    CodexTokenUsage,
    CodexUsageClient,
    CodexUsageError,
    CodexUsageHistoryStore,
    CodexUsageReport,
    LocalCodexUsage,
    CODEX_USAGE_WEIGHT_VERSION,
    breakdown_codex_device_weight,
    discover_codex_executable,
    estimate_codex_device_weight,
    estimate_codex_api_reference,
    estimate_codex_api_usd,
    estimate_codex_standard_api_usd,
    locate_codex_home,
    scan_local_codex_usage,
)


def test_codex_home_locator_prefers_environment_override(tmp_path: Path) -> None:
    configured = tmp_path / "portable-codex"

    resolved = locate_codex_home(
        environment={"CODEX_HOME": str(configured)},
        user_home=tmp_path / "user",
        client_factory=lambda: (_ for _ in ()).throw(AssertionError("不应启动 app-server")),
    )

    assert resolved == configured.resolve()


def test_codex_home_locator_uses_existing_default_without_starting_server(tmp_path: Path) -> None:
    default = tmp_path / "user" / ".codex"
    (default / "sessions").mkdir(parents=True)

    resolved = locate_codex_home(
        environment={},
        user_home=tmp_path / "user",
        client_factory=lambda: (_ for _ in ()).throw(AssertionError("不应启动 app-server")),
    )

    assert resolved == default.resolve()


def test_codex_home_locator_uses_app_server_when_default_is_missing(tmp_path: Path) -> None:
    discovered = tmp_path / "managed-codex-home"

    class Client:
        def fetch_codex_home(self) -> Path:
            return discovered

    resolved = locate_codex_home(
        environment={},
        user_home=tmp_path / "user",
        client_factory=Client,
    )

    assert resolved == discovered.resolve()


def _responses(codex_home: Path, *, email: str = "person@example.com") -> tuple[dict[int, dict[str, Any]], datetime]:
    now = datetime.now(UTC).replace(microsecond=0)
    reset = now + timedelta(days=6)
    responses = {
        1: {"codexHome": str(codex_home)},
        2: {
            "account": {
                "type": "chatgpt",
                "email": email,
                "planType": "pro",
            }
        },
        3: {
            "rateLimitsByLimitId": {
                "codex": {
                    "limitId": "codex",
                    "limitName": "Codex",
                    "planType": "pro",
                    "primary": {
                        "usedPercent": 4.0,
                        "windowDurationMins": 10_080,
                        "resetsAt": int(reset.timestamp()),
                    },
                    "secondary": None,
                    "credits": {
                        "balance": "0",
                        "hasCredits": False,
                        "unlimited": False,
                    },
                }
            },
            "rateLimitResetCredits": {
                "availableCount": 1,
                "credits": [
                    {
                        "id": "RateLimitResetCredit_1",
                        "resetType": "codexRateLimits",
                        "status": "available",
                        "grantedAt": int(now.timestamp()),
                        "expiresAt": int((now + timedelta(days=30)).timestamp()),
                        "title": "Rate-limit reset",
                        "description": "Reset an eligible Codex rate-limit window.",
                    }
                ],
            },
        },
        4: {
            "summary": {
                "lifetimeTokens": 9_000_000,
                "peakDailyTokens": 800_000,
                "currentStreakDays": 3,
                "longestStreakDays": 8,
                "longestRunningTurnSec": 120,
            },
            "dailyUsageBuckets": [
                {"startDate": now.date().isoformat(), "tokens": 123_456},
            ],
        },
    }
    return responses, reset


def _write_token_event(
    path: Path,
    *,
    timestamp: datetime,
    reset: datetime,
    used_percent: float,
    total_tokens: int,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cached_input_tokens: int = 0,
    limit_id: str = "codex",
    cumulative_tokens: int | None = None,
    include_rate_limits: bool = True,
) -> str:
    event = {
        "timestamp": timestamp.isoformat().replace("+00:00", "Z"),
        "type": "event_msg",
        "payload": {
            "type": "token_count",
            "info": {
                "total_token_usage": {
                    "input_tokens": cumulative_tokens or total_tokens,
                    "cached_input_tokens": 0,
                    "cache_write_input_tokens": 0,
                    "output_tokens": 0,
                    "reasoning_output_tokens": 0,
                    "total_tokens": cumulative_tokens or total_tokens,
                },
                "last_token_usage": {
                    "input_tokens": input_tokens,
                    "cached_input_tokens": cached_input_tokens,
                    "cache_write_input_tokens": 0,
                    "output_tokens": output_tokens,
                    "reasoning_output_tokens": 0,
                    "total_tokens": total_tokens,
                }
            },
            "rate_limits": (
                {
                    "limit_id": limit_id,
                    "primary": {
                        "used_percent": used_percent,
                        "resets_at": int(reset.timestamp()),
                    },
                }
                if include_rate_limits
                else None
            ),
        },
    }
    line = json.dumps(event)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(line + "\n")
    return line


def _write_compaction_event(path: Path, *, timestamp: datetime) -> None:
    event = {
        "timestamp": timestamp.isoformat().replace("+00:00", "Z"),
        "type": "compacted",
        "payload": {},
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(event) + "\n")


def _weekly_limit(reset: datetime, *, used_percent: float = 4.0) -> CodexRateLimit:
    return CodexRateLimit(
        limit_id="codex",
        limit_name="Codex",
        plan_type="pro",
        primary=CodexRateWindow(used_percent, 10_080, reset),
        secondary=None,
        credit_balance=None,
        has_credits=False,
        unlimited_credits=False,
    )


def test_windows_discovery_prefers_user_codex_binary_over_protected_path(
    tmp_path: Path,
    monkeypatch,
) -> None:
    user_binary = tmp_path / "OpenAI/Codex/bin/revision/codex.exe"
    user_binary.parent.mkdir(parents=True)
    user_binary.write_bytes(b"codex")
    monkeypatch.setattr("petnest.core.codex_usage.sys.platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.delenv("PETNEST_CODEX_EXECUTABLE", raising=False)
    monkeypatch.delenv("CODEX_BIN", raising=False)
    monkeypatch.setattr("petnest.core.codex_usage.shutil.which", lambda _name: "C:/protected/codex.exe")

    assert discover_codex_executable() == user_binary


@pytest.mark.parametrize("app_name", ["ChatGPT.app", "Codex.app"])
def test_macos_discovery_finds_nested_desktop_cli_without_path(
    tmp_path: Path,
    monkeypatch,
    app_name: str,
) -> None:
    binary = (
        tmp_path / "Applications" / app_name
        / "Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
    )
    binary.parent.mkdir(parents=True)
    binary.touch(mode=0o755)
    monkeypatch.setattr(codex_usage_module.sys, "platform", "darwin")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("PETNEST_CODEX_EXECUTABLE", raising=False)
    monkeypatch.delenv("CODEX_BIN", raising=False)
    monkeypatch.setattr(codex_usage_module.shutil, "which", lambda _name: None)

    assert binary in codex_usage_module.discover_codex_executables()


def _write_model_context(
    path: Path,
    *,
    timestamp: datetime,
    model: str,
    turn_id: str = "turn-1",
    reasoning_effort: str | None = None,
) -> None:
    payload: dict[str, Any] = {"model": model, "turn_id": turn_id}
    if reasoning_effort is not None:
        payload["collaboration_mode"] = {
            "settings": {"reasoning_effort": reasoning_effort}
        }
    event = {
        "timestamp": timestamp.isoformat().replace("+00:00", "Z"),
        "type": "turn_context",
        "payload": payload,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(event) + "\n")


def _write_speed_setting(
    path: Path,
    *,
    timestamp: datetime,
    service_tier: str,
    reasoning_effort: str | None = None,
) -> None:
    settings = {"service_tier": service_tier}
    if reasoning_effort is not None:
        settings["reasoning_effort"] = reasoning_effort
    event = {
        "timestamp": timestamp.isoformat().replace("+00:00", "Z"),
        "type": "event_msg",
        "payload": {
            "type": "thread_settings_applied",
            "thread_settings": settings,
        },
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(event) + "\n")


def _write_session_meta(path: Path, *, timestamp: datetime, parent_thread_id: str) -> None:
    event = {
        "timestamp": timestamp.isoformat().replace("+00:00", "Z"),
        "type": "session_meta",
        "payload": {"parent_thread_id": parent_thread_id},
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(event) + "\n")


def test_client_reads_weekly_quota_and_only_current_account_window_tokens(tmp_path: Path) -> None:
    responses, reset = _responses(tmp_path)
    event_time = datetime.now(UTC) - timedelta(hours=1)
    session = (
        tmp_path
        / "sessions"
        / event_time.strftime("%Y/%m/%d")
        / f"rollout-{event_time:%Y-%m-%dT%H-%M-%S}-11111111-1111-1111-1111-111111111111.jsonl"
    )
    _write_speed_setting(session, timestamp=event_time - timedelta(seconds=2), service_tier="default")
    _write_model_context(
        session,
        timestamp=event_time - timedelta(seconds=1),
        model="gpt-5.6-sol",
        reasoning_effort="high",
    )
    matching_line = _write_token_event(
        session,
        timestamp=event_time,
        reset=reset,
        used_percent=1.5,
        total_tokens=1_500,
        input_tokens=1_000,
        output_tokens=200,
        cached_input_tokens=300,
    )
    # Repeated identical events and a switched account's different quota window
    # must not increase the current account total.
    with session.open("a", encoding="utf-8") as stream:
        stream.write(matching_line + "\n")
    _write_token_event(
        session,
        timestamp=event_time + timedelta(minutes=1),
        reset=reset + timedelta(hours=3),
        used_percent=70,
        total_tokens=99_999,
    )
    _write_speed_setting(
        session,
        timestamp=event_time + timedelta(minutes=2),
        service_tier="priority",
        reasoning_effort="medium",
    )
    _write_model_context(
        session,
        timestamp=event_time + timedelta(minutes=2, seconds=1),
        model="gpt-5.6-sol",
    )
    _write_token_event(
        session,
        timestamp=event_time + timedelta(minutes=2, seconds=2),
        reset=reset,
        used_percent=2,
        total_tokens=500,
        input_tokens=400,
        output_tokens=100,
    )
    seen_methods: list[str] = []

    def transport(
        executable: Path,
        messages: list[dict[str, Any]],
        expected_ids: frozenset[int],
        timeout: float,
    ) -> dict[int, dict[str, Any]]:
        del executable, expected_ids, timeout
        seen_methods.extend(str(item.get("method")) for item in messages)
        return responses

    report = CodexUsageClient(Path("/fake/codex"), transport=transport).fetch_report()

    assert seen_methods == [
        "initialize",
        "initialized",
        "account/read",
        "account/rateLimits/read",
        "account/usage/read",
    ]
    assert report.account.label == "pe*****@example.com"
    assert report.account.plan_type == "pro"
    assert report.primary_limit.primary is not None
    assert report.primary_limit.primary.remaining_percent == 96
    assert report.rate_limit_reset_credits is not None
    assert report.rate_limit_reset_credits.available_count == 1
    reset_credit = report.rate_limit_reset_credits.credits[0]
    assert reset_credit.credit_id == "RateLimitResetCredit_1"
    assert reset_credit.reset_type == "codexRateLimits"
    assert reset_credit.status == "available"
    assert reset_credit.granted_at is not None
    assert reset_credit.expires_at == reset_credit.granted_at + timedelta(days=30)
    assert report.account_tokens.lifetime_tokens == 9_000_000
    assert report.local_usage.tokens.total_tokens == 2_000
    assert report.local_usage.tokens.input_tokens == 1_400
    assert report.local_usage.tokens.output_tokens == 300
    assert report.local_usage.tokens.cached_input_tokens == 300
    assert report.local_usage.tokens.requests == 2
    assert tuple(replace(item, api_pricing=()) for item in report.local_usage.model_usage) == (
        CodexModelUsage(
            "gpt-5.6-sol",
            uses=2,
            total_tokens=2_000,
            input_tokens=1_400,
            cached_input_tokens=300,
            output_tokens=300,
            weighted_credits=pytest.approx(0.55375),
        ),
    )
    assert report.local_usage.fast_uses == 1
    assert report.local_usage.standard_uses == 1
    assert report.local_usage.reasoning_usage == (
        CodexReasoningUsage("high", uses=1),
        CodexReasoningUsage("medium", uses=1),
    )
    assert report.local_usage.scan_status == "matched"
    assert report.local_usage.files_scanned == 1
    assert report.local_usage.observed_quota_change == 2.5


@pytest.mark.parametrize("failed_id", [3, 4])
def test_optional_usage_error_keeps_quota_available(tmp_path, monkeypatch, failed_id) -> None:
    responses, _ = _responses(tmp_path)
    messages = [
        {"id": failed_id, "error": {"code": -32603, "message": "network request failed"}},
        *({"id": key, "result": value} for key, value in responses.items() if key != failed_id),
    ]

    class FakeProcess:
        stdin = StringIO()
        stdout = StringIO("\n".join(json.dumps(item) for item in messages) + "\n")

        def poll(self):
            return 0

    monkeypatch.setattr(codex_usage_module.subprocess, "Popen", lambda *args, **kwargs: FakeProcess())
    client = CodexUsageClient(Path("/fake/codex"))
    if failed_id == 3:
        with pytest.raises(CodexUsageError, match="账号额度读取失败"):
            client.fetch_report()
    else:
        report = client.fetch_report()
        assert report.primary_limit.primary.remaining_percent == 96
        assert report.account_tokens.lifetime_tokens is None
        assert report.daily_usage == ()
        assert report.account_tokens_warning
        assert report.local_usage is not None


@pytest.mark.parametrize("reported_total", [None, 1261, 1300, 0])
def test_token_usage_nested_details_do_not_double_count(reported_total) -> None:
    now = datetime.now(UTC)
    last = {
        "input_tokens": 75,
        "input_tokens_details": {"cached_tokens": 40, "cache_write_tokens": 20},
        "output_tokens": 1186,
        "output_tokens_details": {"reasoning_tokens": 1024},
    }
    if reported_total is not None:
        last["total_tokens"] = reported_total
    raw = {"timestamp": now.isoformat(), "type": "event_msg", "payload": {
        "type": "token_count", "info": {"last_token_usage": last}
    }}
    event = codex_usage_module._local_token_event(raw, now)
    assert event is not None
    assert event.usage.total_tokens == (1261 if reported_total is None else reported_total)
    assert event.usage.cached_input_tokens == 40
    assert event.usage.cache_write_input_tokens == 20
    assert event.usage.reasoning_output_tokens == 1024
    last["cached_input_tokens"] = 0
    assert codex_usage_module._local_token_event(raw, now).usage.cached_input_tokens == 0


def test_client_distinguishes_no_local_session_files_from_zero_usage(tmp_path: Path) -> None:
    responses, _reset = _responses(tmp_path)

    report = CodexUsageClient(
        Path("/fake/codex"),
        transport=lambda *_args: responses,
    ).fetch_report()

    assert report.local_usage.tokens.total_tokens == 0
    assert report.local_usage.scan_status == "no_session_files"


def test_client_falls_back_to_next_discovered_codex_launcher(tmp_path: Path, monkeypatch) -> None:
    responses, _reset = _responses(tmp_path)
    protected = tmp_path / "WindowsApps" / "codex.exe"
    npm_launcher = tmp_path / "npm" / "codex.cmd"
    attempted: list[Path] = []
    monkeypatch.setattr(
        codex_usage_module,
        "discover_codex_executables",
        lambda: (protected, npm_launcher),
    )

    def transport(executable, *_args):
        attempted.append(executable)
        if executable == protected:
            raise CodexUsageError("WinError 5 拒绝访问")
        return responses

    client = CodexUsageClient(transport=transport)
    report = client.fetch_report()

    assert report.account.label == "pe*****@example.com"
    assert attempted == [protected, npm_launcher]
    assert client.executable == npm_launcher


def test_client_retries_transient_app_server_failure_once(tmp_path: Path) -> None:
    responses, _reset = _responses(tmp_path)
    attempts = 0

    def transport(*_args):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise codex_usage_module._TransientCodexUsageError(
                "Codex app-server 未返回完整用量数据"
            )
        return responses

    report = CodexUsageClient(Path("/fake/codex"), transport=transport).fetch_report()

    assert report.account.label == "pe*****@example.com"
    assert attempts == 2


def test_client_does_not_retry_non_transient_app_server_error(tmp_path: Path) -> None:
    attempts = 0

    def transport(*_args):
        nonlocal attempts
        attempts += 1
        raise CodexUsageError("当前 Codex 版本或账号不支持用量读取")

    with pytest.raises(CodexUsageError, match="不支持用量读取"):
        CodexUsageClient(Path("/fake/codex"), transport=transport).fetch_report()

    assert attempts == 1


def test_windows_cmd_launcher_uses_command_processor(tmp_path: Path, monkeypatch) -> None:
    launcher = tmp_path / "Codex CLI" / "codex.cmd"
    monkeypatch.setattr(codex_usage_module.sys, "platform", "win32")
    monkeypatch.setenv("COMSPEC", "C:/Windows/System32/cmd.exe")

    command = codex_usage_module._codex_app_server_command(launcher)

    assert command[:4] == ["C:/Windows/System32/cmd.exe", "/d", "/s", "/c"]
    assert "codex.cmd" in command[4]
    assert "app-server --stdio" in command[4]


def test_lightweight_account_observation_does_not_request_usage(tmp_path: Path) -> None:
    responses, _reset = _responses(tmp_path)
    seen_methods: list[str] = []

    def transport(
        executable: Path,
        messages: list[dict[str, Any]],
        expected_ids: frozenset[int],
        timeout: float,
    ) -> dict[int, dict[str, Any]]:
        del executable, expected_ids, timeout
        seen_methods.extend(str(item.get("method")) for item in messages)
        return {1: responses[1], 2: responses[2]}

    account = CodexUsageClient(
        Path("/fake/codex"),
        transport=transport,
        observation_store=CodexAccountObservationStore(tmp_path / "observations.json"),
    ).observe_account()

    assert account is not None
    assert account.label == "pe*****@example.com"
    assert seen_methods == ["initialize", "initialized", "account/read"]


def test_explicit_model_accepts_codex_sub_limit_and_is_weighted(tmp_path: Path) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    reset = now + timedelta(days=6)
    event_time = now - timedelta(minutes=10)
    session = (
        tmp_path
        / "sessions"
        / event_time.strftime("%Y/%m/%d")
        / f"rollout-{event_time:%Y-%m-%dT%H-%M-%S}-22222222-2222-2222-2222-222222222222.jsonl"
    )
    _write_speed_setting(session, timestamp=event_time - timedelta(seconds=2), service_tier="fast")
    _write_model_context(
        session,
        timestamp=event_time - timedelta(seconds=1),
        model="gpt-5.6-sol",
    )
    _write_token_event(
        session,
        timestamp=event_time,
        reset=event_time + timedelta(days=7),
        used_percent=0,
        total_tokens=1_500,
        input_tokens=1_000,
        cached_input_tokens=300,
        output_tokens=200,
        limit_id="codex_bengalfox",
    )

    usage = scan_local_codex_usage(tmp_path, _weekly_limit(reset), now=now)

    assert usage.tokens.total_tokens == 1_500
    assert usage.anomaly_tokens.total_tokens == 0
    assert usage.pending_tokens.total_tokens == 0
    assert usage.fast_uses == 1
    assert usage.reasoning_usage == (CodexReasoningUsage("unknown", uses=1),)
    assert usage.weighted_complete
    assert usage.weighted_credits == pytest.approx(0.603125)
    assert tuple(replace(item, api_pricing=()) for item in usage.model_usage) == (
        CodexModelUsage(
            "gpt-5.6-sol",
            uses=1,
            total_tokens=1_500,
            input_tokens=1_000,
            cached_input_tokens=300,
            output_tokens=200,
            weighted_credits=pytest.approx(0.603125),
        ),
    )


@pytest.mark.parametrize(
    ("model", "speed", "expected"),
    [
        ("gpt-6.3-astra", "default", 0.262),
        ("gpt-6.3-astra", "fast", 0.524),
        ("gpt-6.2-astra", "default", 0.262),
        ("gpt-6.2-astra", "fast", 0.524),
        ("gpt-6.2-astra", "ultrafast", 1.572),
        ("gpt-6.2-sol", "default", 0.0655),
        ("gpt-6.2-sol", "fast", 0.131),
        ("gpt-6.2-sol", "ultrafast", 0.393),
        ("gpt-6.1-terra", "default", 0.03275),
        ("gpt-6-astra", "default", 0.33),
        ("gpt-6.1-sol", "default", 0.0655),
        ("gpt-6.1-terra", "fast", 0.081875),
        ("gpt-6-astra", "fast", 0.825),
        ("gpt-6-astra", "ultrafast", 2.64),
    ],
)
def test_model_price_and_speed_weight_actual_token_breakdown(
    tmp_path: Path, model: str, speed: str, expected: float,
) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    reset = now + timedelta(days=6)
    session = tmp_path / "sessions/2026/11/10/rollout-22222222-2222-2222-2222-222222222222.jsonl"
    _write_speed_setting(session, timestamp=now - timedelta(minutes=2), service_tier=speed)
    _write_model_context(
        session, timestamp=now - timedelta(minutes=1), model=model, reasoning_effort="max"
    )
    _write_token_event(
        session,
        timestamp=now - timedelta(seconds=30),
        reset=reset,
        used_percent=1,
        total_tokens=1_100,
        input_tokens=1_000,
        cached_input_tokens=200,
        output_tokens=100,
    )

    usage = scan_local_codex_usage(tmp_path, _weekly_limit(reset), now=now)

    assert usage.weighted_complete
    assert usage.weighted_credits == pytest.approx(expected)
    assert usage.reasoning_usage == (CodexReasoningUsage("max", 1),)
    assert usage.fast_uses == (0 if speed == "default" else 1)


def test_cached_input_has_a_different_astra_to_terra_price_ratio() -> None:
    cached = CodexTokenUsage(input_tokens=1_000_000, cached_input_tokens=1_000_000, total_tokens=1_000_000)
    uncached = CodexTokenUsage(input_tokens=1_000_000, total_tokens=1_000_000)

    terra_cached = codex_usage_module._weighted_credits("gpt-6.1-terra", cached, "default")
    astra_cached = codex_usage_module._weighted_credits("gpt-6-astra", cached, "default")
    terra_input = codex_usage_module._weighted_credits("gpt-6.1-terra", uncached, "default")
    astra_input = codex_usage_module._weighted_credits("gpt-6-astra", uncached, "default")

    assert (terra_cached, astra_cached) == (1.25, 25)
    assert (terra_input, astra_input) == (25, 250)


def test_standard_api_dollar_estimate_distinguishes_cached_input_and_output() -> None:
    sol = CodexModelUsage(
        "gpt-6.1-sol", total_tokens=1_200_000, input_tokens=1_000_000,
        cached_input_tokens=300_000, output_tokens=200_000,
    )
    astra = replace(sol, model="gpt-6-astra")
    new_astra = replace(sol, model="gpt-6.2-astra")
    new_sol = replace(sol, model="gpt-6.2-sol")

    assert estimate_codex_standard_api_usd(sol) == pytest.approx(3.43)
    assert estimate_codex_standard_api_usd(astra) == pytest.approx(17.3)
    assert estimate_codex_standard_api_usd(new_astra) == pytest.approx(13.72)
    assert estimate_codex_standard_api_usd(replace(sol, model="gpt-6.3-astra")) == pytest.approx(13.72)
    assert estimate_codex_standard_api_usd(replace(sol, model="gpt-5.6-sol")) == pytest.approx(9.65)
    assert estimate_codex_standard_api_usd(new_sol) == pytest.approx(3.43)
    assert estimate_codex_standard_api_usd(replace(sol, model="codex-auto-review")) is None
    assert estimate_codex_standard_api_usd(replace(sol, input_tokens=0)) is None
    assert estimate_codex_standard_api_usd(replace(sol, total_tokens=1_300_000)) is None


def test_legacy_api_reference_uses_model_tokens_and_device_speed_mix() -> None:
    model = CodexModelUsage(
        "gpt-6.1-sol", total_tokens=1_200_000, input_tokens=1_000_000,
        cached_input_tokens=300_000, output_tokens=200_000,
    )
    mixed = estimate_codex_api_reference(model, fast_uses=1, standard_uses=1)
    assert mixed.value == pytest.approx(5.145)
    assert mixed.unknown_tokens == 0
    assert mixed.aggregate_estimate
    assert mixed.speed_basis == "device_mix"
    assert mixed.token_basis == "model"
    assert estimate_codex_api_reference(model, fast_uses=9).value == pytest.approx(6.86)

    missing_speed = estimate_codex_api_reference(model)
    assert missing_speed.value == pytest.approx(3.43)
    assert missing_speed.aggregate_estimate
    assert missing_speed.speed_basis == "standard"


def test_legacy_model_without_categories_estimates_from_device_token_mix() -> None:
    model = CodexModelUsage("gpt-6.1-sol", total_tokens=600_000)
    device = CodexTokenUsage(
        input_tokens=1_000_000, cached_input_tokens=300_000,
        output_tokens=200_000, total_tokens=1_200_000,
    )
    estimate = estimate_codex_api_reference(model, fast_uses=1, standard_uses=1, device_tokens=device)
    assert estimate.value == pytest.approx(2.5725)
    assert estimate.aggregate_estimate
    assert estimate.token_basis == "device_mix"
    assert estimate.speed_basis == "device_mix"
    assert estimate_codex_api_reference(model).value is None
    assert estimate_codex_api_reference(model, device_tokens=replace(device, total_tokens=1_300_000)).value is None
    assert estimate_codex_api_reference(replace(model, total_tokens=2_000_000), device_tokens=device).value is None
    assert estimate_codex_api_reference(replace(model, model="unknown"), device_tokens=device).value is None


def test_api_reference_keeps_recorded_cost_and_does_not_fabricate_missing_tokens() -> None:
    model = CodexModelUsage(
        "gpt-6.1-sol", total_tokens=1_200_000, input_tokens=1_000_000,
        cached_input_tokens=300_000, output_tokens=200_000,
        api_pricing=(CodexApiPricingBucket("standard", "short", 1, 1_200_000, 500_000, 2.0),),
    )
    recorded = estimate_codex_api_reference(model, fast_uses=10)
    assert recorded.value == 2.0
    assert recorded.unknown_tokens == 700_000
    assert not recorded.aggregate_estimate
    assert estimate_codex_api_reference(replace(model, model="unknown", api_pricing=())).value is None
    assert estimate_codex_api_reference(replace(model, input_tokens=0, api_pricing=())).value is None
    assert estimate_codex_api_reference(replace(model, total_tokens=0, api_pricing=())).value is None

    older_model = estimate_codex_api_reference(replace(model, model="gpt-5.4", api_pricing=()), fast_uses=1)
    assert older_model.value == pytest.approx(4.825)
    assert older_model.speed_basis == "standard"


def _api_bucket_for_test(
    last: dict[str, Any], speed: str, *, when: datetime | None = None, model: str = "gpt-6.2-sol",
):
    timestamp = when or datetime(2026, 11, 17, tzinfo=UTC)
    event = codex_usage_module._local_token_event(
        {"timestamp": timestamp.isoformat(), "type": "event_msg",
         "payload": {"type": "token_count", "info": {"last_token_usage": last}}},
        timestamp,
    )
    assert event is not None
    return codex_usage_module._api_pricing_for_event(model, event, speed)


@pytest.mark.parametrize(
    ("speed", "input_tokens", "context", "expected"),
    [
        ("default", 272_000, "short", 0.5412),
        ("priority", 272_001, "long", 2.163808),
        ("fast", 1_000, "short", 0.00524),
        ("ultrafast", 1_000, "short", 0.00786),
        ("batch", 1_000, "short", 0.00131),
    ],
)
def test_api_pricing_uses_per_request_speed_and_context(speed, input_tokens, context, expected):
    cached = 2_000 if input_tokens > 1_000 else 200
    bucket = _api_bucket_for_test(
        {"input_tokens": input_tokens, "cached_input_tokens": cached,
         "cache_write_input_tokens": 0, "output_tokens": 100,
         "total_tokens": input_tokens + 100}, speed,
    )
    assert bucket.context == context
    assert bucket.priced_tokens == input_tokens + 100
    assert bucket.reference_usd == pytest.approx(expected)


@pytest.mark.parametrize(
    ("speed", "expected"),
    [("default", 4.327616), ("priority", 8.655232), ("batch", 2.163808)],
)
def test_astra_63_long_context_api_rates(speed: str, expected: float) -> None:
    bucket = _api_bucket_for_test(
        {"input_tokens": 272_001, "cached_input_tokens": 2_000,
         "cache_write_input_tokens": 0, "output_tokens": 100, "total_tokens": 272_101},
        speed, model="gpt-6.3-astra",
    )
    assert bucket.context == "long"
    assert bucket.priced_tokens == 272_101
    assert bucket.reference_usd == pytest.approx(expected)


@pytest.mark.parametrize("speed", ["ultrafast", "flex"])
def test_astra_63_unsupported_speeds_have_no_rate(speed: str) -> None:
    usage = CodexTokenUsage(input_tokens=1_000, total_tokens=1_000)
    assert codex_usage_module._weighted_credits("gpt-6.3-astra", usage, speed) is None
    bucket = _api_bucket_for_test(
        {"input_tokens": 1_000, "cached_input_tokens": 0,
         "cache_write_input_tokens": 0, "output_tokens": 0, "total_tokens": 1_000},
        speed, model="gpt-6.3-astra",
    )
    assert bucket.priced_tokens == 0


def test_api_flex_pricing_requires_a_supported_model() -> None:
    last = {"input_tokens": 1_000, "cached_input_tokens": 200,
            "cache_write_input_tokens": 0, "output_tokens": 100, "total_tokens": 1_100}
    supported = _api_bucket_for_test(last, "flex", model="gpt-6.1-sol")
    unconfirmed = _api_bucket_for_test(last, "flex")
    assert supported.reference_usd == pytest.approx(0.00131)
    assert supported.priced_tokens == 1_100
    assert unconfirmed.priced_tokens == 0
    assert unconfirmed.reference_usd == 0


def test_api_ultrafast_promotion_changes_at_pacific_deadline() -> None:
    last = {"input_tokens": 1_000, "cached_input_tokens": 200,
            "cache_write_input_tokens": 0, "output_tokens": 100, "total_tokens": 1_100}
    before = _api_bucket_for_test(last, "ultrafast", when=datetime(2027, 3, 1, 7, 59, tzinfo=UTC))
    after = _api_bucket_for_test(last, "ultrafast", when=datetime(2027, 3, 1, 8, tzinfo=UTC))
    assert before.reference_usd == pytest.approx(0.00786)
    assert after.reference_usd == pytest.approx(0.01572)


def test_api_gpt6_sol_long_context_uses_its_own_cached_input_rate() -> None:
    bucket = _api_bucket_for_test(
        {"input_tokens": 272_001, "cached_input_tokens": 2_000,
         "cache_write_input_tokens": 0, "output_tokens": 100, "total_tokens": 272_101},
        "priority", model="gpt-6-sol",
    )
    assert bucket.context == "long"
    assert bucket.priced_tokens == 272_101
    assert bucket.reference_usd == pytest.approx(2.164608)


def test_api_missing_speed_and_cache_write_are_not_guessed() -> None:
    last = {"input_tokens": 1_000, "cached_input_tokens": 200,
            "output_tokens": 100, "total_tokens": 1_100}
    unknown = _api_bucket_for_test(last, "unknown")
    assert unknown.priced_tokens == 0
    assert unknown.reference_usd == 0
    partial = _api_bucket_for_test(last, "default")
    assert partial.priced_tokens == 300
    assert partial.reference_usd == pytest.approx(0.00102)
    assert estimate_codex_api_usd(CodexModelUsage("gpt-6.2-sol", total_tokens=1_100,
                                                  api_pricing=(partial,))) == (pytest.approx(0.00102), 800)


def test_api_cache_write_retention_prices_only_known_components() -> None:
    last = {"input_tokens": 1_000, "cached_input_tokens": 100,
            "cache_write_input_tokens": 300, "output_tokens": 100, "total_tokens": 1_100}
    partial = _api_bucket_for_test(last, "default")
    assert partial.priced_tokens == 800
    assert partial.reference_usd == pytest.approx(0.00221)
    last["input_tokens_details"] = {"cache_write_tokens_details": {"ttl_30m_tokens": 100, "ttl_12h_tokens": 200}}
    complete = _api_bucket_for_test(last, "default")
    assert complete.priced_tokens == 1_100
    assert complete.reference_usd == pytest.approx(0.00346)


def test_missing_speed_is_unknown_during_session_scan(tmp_path: Path) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    reset = now + timedelta(days=6)
    session = tmp_path / "sessions" / "rollout-test.jsonl"
    _write_model_context(session, timestamp=now - timedelta(minutes=2), model="gpt-6.2-sol")
    _write_token_event(session, timestamp=now - timedelta(minutes=1), reset=reset, used_percent=1,
                       total_tokens=1_100, input_tokens=1_000, cached_input_tokens=200, output_tokens=100)
    usage = scan_local_codex_usage(tmp_path, _weekly_limit(reset), now=now)
    assert usage.tokens.total_tokens == 1_100
    assert not usage.weighted_complete
    assert usage.model_usage[0].api_pricing[0].speed == "unknown"
    assert estimate_codex_api_usd(usage.model_usage[0]) == (None, 1_100)


def test_scanned_per_request_pricing_survives_account_and_device_history(tmp_path: Path) -> None:
    now = datetime(2026, 11, 17, 12, 0, tzinfo=UTC)
    reset = now + timedelta(days=6)
    session = tmp_path / "sessions" / "rollout-pricing.jsonl"
    examples = (
        ("default", 1_000, 200, 1_100),
        ("priority", 272_001, 2_000, 273_201),
        ("ultrafast", 1_000, 200, 274_301),
    )
    for index, (speed, input_tokens, cached, cumulative) in enumerate(examples):
        timestamp = now - timedelta(minutes=5 - index)
        _write_speed_setting(session, timestamp=timestamp, service_tier=speed)
        _write_model_context(session, timestamp=timestamp + timedelta(seconds=1),
                             model="gpt-6.2-sol", turn_id=f"turn-{index}")
        _write_token_event(session, timestamp=timestamp + timedelta(seconds=2), reset=reset,
                           used_percent=1, input_tokens=input_tokens, cached_input_tokens=cached,
                           output_tokens=100, total_tokens=input_tokens + 100, cumulative_tokens=cumulative)
    limit = _weekly_limit(reset)
    usage = scan_local_codex_usage(tmp_path, limit, now=now)
    model = usage.model_usage[0]
    buckets = {(item.speed, item.context): item for item in model.api_pricing}
    assert set(buckets) == {("standard", "short"), ("fast", "long"), ("ultrafast", "short")}
    assert buckets[("standard", "short")].reference_usd == pytest.approx(0.00262)
    assert buckets[("fast", "long")].reference_usd == pytest.approx(2.163808)
    assert buckets[("ultrafast", "short")].reference_usd == pytest.approx(0.00786)
    assert estimate_codex_api_usd(model) == (pytest.approx(2.174288), 0)
    report = CodexUsageReport(
        account=CodexAccount("a" * 24, "us*****@example.com", "pro"),
        rate_limits=(limit,), primary_limit=limit, account_tokens=AccountTokenSummary(),
        daily_usage=(), local_usage=usage, fetched_at=now, codex_home=tmp_path,
    )
    history = CodexUsageHistoryStore(tmp_path / "history.json")
    history.save_report(report)
    assert history.load_cycles(report.account.key)[0].local_model_usage[0].api_pricing == model.api_pricing
    device = CodexDeviceUsageSnapshot.from_report(report, device_id="local", device_label="Mac")
    store = CodexDeviceUsageStore(tmp_path / "devices.json")
    store.save(device)
    assert store.load()[0].model_usage[0].api_pricing == model.api_pricing


def test_legacy_weight_uses_model_breakdown_speed_mix_and_unknown_model_share() -> None:
    tokens = CodexTokenUsage(input_tokens=1_000_000, total_tokens=1_000_000)
    models = (
        CodexModelUsage("gpt-6.1-sol", uses=1, total_tokens=900_000, input_tokens=900_000),
        CodexModelUsage("codex-auto-review", uses=20, total_tokens=100_000, input_tokens=100_000),
    )

    estimate = estimate_codex_device_weight(
        tokens,
        models,
        fast_uses=1,
        standard_uses=1,
        weighted_credits=9999,
        weighted_complete=True,
        weight_version=None,
    )

    # 50 credits per million standard input tokens, 50% fast at 2.5x.
    # The unpriced share uses the known model's average per-token weight.
    assert estimate.value == pytest.approx(87.5)
    assert estimate.approximate
    breakdown = breakdown_codex_device_weight(
        tokens, models, fast_uses=1, standard_uses=1,
        weighted_credits=9999, weighted_complete=True, weight_version=None,
    )
    assert breakdown.per_model == pytest.approx((78.75, 8.75))
    assert breakdown.other_weight == 0
    assert breakdown.approximate


@pytest.mark.parametrize(
    ("name", "expected"),
    [("gpt-6.2-astra", 300), ("gpt-6.3-astra", 300), ("gpt-5.6-sol", 218.75)],
)
def test_older_snapshot_reconstructs_new_model_using_current_rates(name: str, expected: float) -> None:
    tokens = CodexTokenUsage(input_tokens=1_000_000, total_tokens=1_000_000)
    model = CodexModelUsage(name, uses=2, total_tokens=1_000_000, input_tokens=1_000_000)
    estimate = estimate_codex_device_weight(
        tokens, (model,), fast_uses=1, standard_uses=1,
        weighted_credits=9999, weighted_complete=True,
        weight_version=CODEX_USAGE_WEIGHT_VERSION - 1,
    )
    assert estimate.value == pytest.approx(expected)
    assert estimate.approximate


def test_current_complete_weight_is_used_without_reconstruction() -> None:
    estimate = estimate_codex_device_weight(
        CodexTokenUsage(total_tokens=1_000),
        (),
        fast_uses=0,
        standard_uses=0,
        weighted_credits=12.5,
        weighted_complete=True,
        weight_version=CODEX_USAGE_WEIGHT_VERSION,
    )

    assert estimate.value == 12.5
    assert not estimate.approximate


def test_weight_breakdown_preserves_current_model_weights_and_unlisted_remainder() -> None:
    models = (CodexModelUsage("gpt-6.1-sol", total_tokens=900, weighted_credits=10),)
    breakdown = breakdown_codex_device_weight(
        CodexTokenUsage(total_tokens=1_000), models,
        fast_uses=0, standard_uses=1, weighted_credits=12.5,
        weighted_complete=True, weight_version=CODEX_USAGE_WEIGHT_VERSION,
    )

    assert breakdown.per_model == (10,)
    assert breakdown.other_weight == 2.5
    assert not breakdown.approximate


def test_no_priced_model_cannot_be_reconstructed() -> None:
    estimate = estimate_codex_device_weight(
        CodexTokenUsage(input_tokens=1_000, total_tokens=1_000),
        (CodexModelUsage("codex-auto-review", total_tokens=1_000, input_tokens=1_000),),
        fast_uses=0,
        standard_uses=1,
        weighted_credits=None,
        weighted_complete=False,
        weight_version=None,
    )

    assert estimate.value is None


def test_unreadable_session_marks_weight_as_incomplete(tmp_path: Path, monkeypatch) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    reset = now + timedelta(days=6)
    session = tmp_path / "rollout-44444444-4444-4444-4444-444444444444.jsonl"
    missing = tmp_path / "unreadable.jsonl"
    _write_model_context(session, timestamp=now - timedelta(minutes=1), model="gpt-6.1-terra")
    _write_token_event(
        session,
        timestamp=now - timedelta(seconds=30),
        reset=reset,
        used_percent=1,
        total_tokens=1_000,
        input_tokens=1_000,
    )
    monkeypatch.setattr(codex_usage_module, "_session_files", lambda *_args: (session, missing))

    usage = scan_local_codex_usage(tmp_path, _weekly_limit(reset), now=now)

    assert usage.tokens.total_tokens == 1_000
    assert usage.files_skipped == 1
    assert not usage.weighted_complete


def test_local_model_details_are_not_truncated_by_the_lan_limit(tmp_path: Path) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    reset = now + timedelta(days=6)
    session = tmp_path / "sessions/2026/11/10/rollout-77777777-7777-7777-7777-777777777777.jsonl"
    for index in range(25):
        when = now - timedelta(minutes=2) + timedelta(seconds=index * 2)
        _write_model_context(session, timestamp=when, model=f"model-{index:02}", turn_id=f"turn-{index}")
        _write_token_event(
            session, timestamp=when + timedelta(seconds=1), reset=reset,
            used_percent=1, total_tokens=1_000, input_tokens=1_000,
        )
    limit = _weekly_limit(reset)
    usage = scan_local_codex_usage(tmp_path, limit, now=now)
    assert len(usage.model_usage) == 25

    report = CodexUsageReport(
        account=CodexAccount("a" * 24, "te*****@example.com", "pro"),
        rate_limits=(limit,), primary_limit=limit, account_tokens=AccountTokenSummary(),
        daily_usage=(), local_usage=usage, fetched_at=now, codex_home=tmp_path,
    )
    history = CodexUsageHistoryStore(tmp_path / "history.json")
    history.save_report(report)
    assert len(history.load()[0].local_model_usage) == 25

    device = CodexDeviceUsageSnapshot.from_report(report, device_id="local", device_label="Local")
    assert len(device.model_usage) == 20
    device_store = CodexDeviceUsageStore(tmp_path / "devices.json")
    device_store.save(device)
    assert len(device_store.load()[0].model_usage) == 20


@pytest.mark.parametrize(
    ("model", "speed"),
    [
        ("gpt-6.1-terra", "future-speed"),
        ("unknown-model", "default"),
        ("gpt-5.3-codex", "fast"),
    ],
)
def test_unsupported_model_and_speed_do_not_receive_a_guessed_weight(
    tmp_path: Path, model: str, speed: str,
) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    reset = now + timedelta(days=6)
    session = tmp_path / "sessions/2026/11/10/rollout-33333333-3333-3333-3333-333333333333.jsonl"
    _write_speed_setting(session, timestamp=now - timedelta(minutes=2), service_tier=speed)
    _write_model_context(session, timestamp=now - timedelta(minutes=1), model=model)
    _write_token_event(
        session,
        timestamp=now - timedelta(seconds=30),
        reset=reset,
        used_percent=1,
        total_tokens=1_100,
        input_tokens=1_000,
        output_tokens=100,
    )

    usage = scan_local_codex_usage(tmp_path, _weekly_limit(reset), now=now)

    assert not usage.weighted_complete
    assert usage.model_usage[0].weighted_credits is None
    assert usage.fast_uses == (1 if speed == "fast" else 0)
    assert usage.standard_uses == (1 if speed == "default" else 0)


def test_explicit_model_keeps_foreign_limit_label_as_anomaly(tmp_path: Path) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    reset = now + timedelta(days=6)
    event_time = now - timedelta(minutes=10)
    session = (
        tmp_path
        / "sessions"
        / event_time.strftime("%Y/%m/%d")
        / f"rollout-{event_time:%Y-%m-%dT%H-%M-%S}-24242424-2424-2424-2424-242424242424.jsonl"
    )
    _write_model_context(
        session,
        timestamp=event_time - timedelta(seconds=1),
        model="gpt-5.6-sol",
    )
    _write_token_event(
        session,
        timestamp=event_time,
        reset=reset,
        used_percent=2,
        total_tokens=1_200,
        input_tokens=900,
        output_tokens=300,
        limit_id="chatgpt_other",
    )

    usage = scan_local_codex_usage(tmp_path, _weekly_limit(reset), now=now)

    assert usage.tokens.total_tokens == 1_200
    assert usage.anomaly_tokens.total_tokens == 1_200
    assert usage.pending_tokens.total_tokens == 0


def test_nested_thread_settings_supply_reasoning_effort_to_the_next_turn(tmp_path: Path) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    reset = now + timedelta(days=6)
    event_time = now - timedelta(minutes=10)
    session = (
        tmp_path
        / "sessions"
        / event_time.strftime("%Y/%m/%d")
        / f"rollout-{event_time:%Y-%m-%dT%H-%M-%S}-23232323-2323-2323-2323-232323232323.jsonl"
    )
    session.parent.mkdir(parents=True, exist_ok=True)
    settings_event = {
        "timestamp": (event_time - timedelta(seconds=2)).isoformat().replace("+00:00", "Z"),
        "type": "event_msg",
        "payload": {
            "type": "thread_settings_applied",
            "thread_settings": {
                "collaboration_mode": {"settings": {"reasoning_effort": "xhigh"}}
            },
        },
    }
    session.write_text(json.dumps(settings_event) + "\n", encoding="utf-8")
    _write_model_context(
        session,
        timestamp=event_time - timedelta(seconds=1),
        model="gpt-5.6-sol",
    )
    _write_token_event(
        session,
        timestamp=event_time,
        reset=reset,
        used_percent=2,
        total_tokens=1_000,
        input_tokens=800,
        output_tokens=200,
    )

    usage = scan_local_codex_usage(tmp_path, _weekly_limit(reset), now=now)

    assert usage.reasoning_usage == (CodexReasoningUsage("xhigh", uses=1),)


def test_replayed_token_event_is_deduplicated_across_session_files(tmp_path: Path) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    reset = now + timedelta(days=6)
    event_time = reset - timedelta(days=7, hours=1)
    first = tmp_path / "sessions/2026/07/01/rollout-2026-07-01T10-00-00-aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa.jsonl"
    replay = tmp_path / "sessions/2026/08/13/rollout-2026-08-13T11-00-00-bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb.jsonl"
    _write_session_meta(
        replay,
        timestamp=now - timedelta(minutes=6),
        parent_thread_id="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
    )
    for path, timestamp in ((first, event_time), (replay, now - timedelta(minutes=5))):
        _write_model_context(path, timestamp=timestamp - timedelta(seconds=1), model="gpt-5.6-luna")
        _write_token_event(
            path,
            timestamp=timestamp,
            reset=reset,
            used_percent=2,
            total_tokens=900,
            input_tokens=700,
            output_tokens=200,
            cumulative_tokens=12_345,
        )
    old_mtime = (reset - timedelta(days=20)).timestamp()
    os.utime(first, (old_mtime, old_mtime))

    usage = scan_local_codex_usage(tmp_path, _weekly_limit(reset), now=now)

    assert usage.tokens.total_tokens == 0
    assert usage.tokens.requests == 0
    assert usage.duplicate_events == 1


def test_historical_window_stops_at_reset_even_for_wrong_limit_label(tmp_path: Path) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    reset = now - timedelta(days=1)
    event_time = reset + timedelta(hours=1)
    session = tmp_path / "sessions/2026/08/13/rollout-2026-08-13T12-00-00-ffffffff-ffff-ffff-ffff-ffffffffffff.jsonl"
    _write_model_context(session, timestamp=event_time - timedelta(seconds=1), model="gpt-5.6-sol")
    _write_token_event(
        session,
        timestamp=event_time,
        reset=event_time + timedelta(days=7),
        used_percent=0,
        total_tokens=1_000,
        input_tokens=800,
        output_tokens=200,
        limit_id="codex_bengalfox",
    )

    usage = scan_local_codex_usage(tmp_path, _weekly_limit(reset), now=now)

    assert usage.tokens.total_tokens == 0
    assert usage.pending_tokens.total_tokens == 0


def test_missing_token_breakdown_marks_weighted_result_incomplete(tmp_path: Path) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    reset = now + timedelta(days=6)
    event_time = now - timedelta(minutes=10)
    session = tmp_path / "sessions/2026/08/13/rollout-2026-08-13T12-00-00-dddddddd-dddd-dddd-dddd-dddddddddddd.jsonl"
    _write_model_context(session, timestamp=event_time - timedelta(seconds=1), model="gpt-5.6-luna")
    _write_token_event(
        session,
        timestamp=event_time,
        reset=reset,
        used_percent=2,
        total_tokens=21_060,
        cumulative_tokens=21_060,
    )

    usage = scan_local_codex_usage(tmp_path, _weekly_limit(reset), now=now)

    assert usage.tokens.total_tokens == 21_060
    assert not usage.weighted_complete
    assert usage.weighted_credits == 0
    assert usage.model_usage[0].weighted_credits is None


def test_compaction_placeholder_is_not_counted_as_token_usage(tmp_path: Path) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    reset = now + timedelta(days=6)
    event_time = now - timedelta(minutes=10)
    session = tmp_path / "sessions/2026/08/13/rollout-2026-08-13T12-00-00-abababab-abab-abab-abab-abababababab.jsonl"
    _write_speed_setting(session, timestamp=event_time - timedelta(seconds=4), service_tier="default")
    _write_model_context(session, timestamp=event_time - timedelta(seconds=3), model="gpt-5.6-luna")
    _write_token_event(
        session,
        timestamp=event_time - timedelta(seconds=2),
        reset=reset,
        used_percent=2,
        total_tokens=1_000,
        input_tokens=800,
        output_tokens=200,
        cumulative_tokens=126_119_490,
    )
    _write_compaction_event(session, timestamp=event_time - timedelta(seconds=1))
    _write_token_event(
        session,
        timestamp=event_time,
        reset=reset,
        used_percent=0,
        total_tokens=21_060,
        cumulative_tokens=126_119_490,
        include_rate_limits=False,
    )

    usage = scan_local_codex_usage(tmp_path, _weekly_limit(reset), now=now)

    assert usage.tokens.total_tokens == 1_000
    assert usage.tokens.requests == 1
    assert usage.weighted_complete
    assert usage.weighted_credits > 0
    assert usage.model_usage[0].weighted_credits is not None


def test_compaction_placeholder_can_follow_replayed_metadata_and_rate_limits(tmp_path: Path) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    reset = now + timedelta(days=6)
    event_time = now - timedelta(minutes=10)
    session = tmp_path / "sessions/2026/08/13/rollout-2026-08-13T12-00-00-cdcdcdcd-cdcd-cdcd-cdcd-cdcdcdcdcdcd.jsonl"
    _write_speed_setting(session, timestamp=event_time - timedelta(seconds=5), service_tier="default")
    _write_model_context(
        session,
        timestamp=event_time - timedelta(seconds=4),
        model="gpt-5.6-sol",
    )
    _write_token_event(
        session,
        timestamp=event_time - timedelta(seconds=3),
        reset=reset,
        used_percent=2,
        total_tokens=1_000,
        input_tokens=800,
        output_tokens=200,
        cumulative_tokens=126_119_490,
    )
    _write_compaction_event(session, timestamp=event_time - timedelta(seconds=2))
    _write_model_context(
        session,
        timestamp=event_time - timedelta(seconds=1),
        model="gpt-5.6-sol",
    )
    _write_token_event(
        session,
        timestamp=event_time,
        reset=event_time + timedelta(days=7),
        used_percent=0,
        total_tokens=31_030,
        cumulative_tokens=126_119_490,
        limit_id="codex_bengalfox",
    )

    usage = scan_local_codex_usage(tmp_path, _weekly_limit(reset), now=now)

    assert usage.tokens.total_tokens == 1_000
    assert usage.tokens.requests == 1
    assert usage.weighted_complete
    assert usage.model_usage[0].weighted_credits is not None


def test_compaction_does_not_hide_real_usage_when_cumulative_total_grows(tmp_path: Path) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    reset = now + timedelta(days=6)
    event_time = now - timedelta(minutes=10)
    session = tmp_path / "sessions/2026/08/13/rollout-2026-08-13T12-00-00-dededede-dede-dede-dede-dededededede.jsonl"
    _write_model_context(session, timestamp=event_time - timedelta(seconds=3), model="gpt-5.6-sol")
    _write_token_event(
        session,
        timestamp=event_time - timedelta(seconds=2),
        reset=reset,
        used_percent=2,
        total_tokens=1_000,
        input_tokens=800,
        output_tokens=200,
        cumulative_tokens=5_000,
    )
    _write_compaction_event(session, timestamp=event_time - timedelta(seconds=1))
    _write_token_event(
        session,
        timestamp=event_time,
        reset=reset,
        used_percent=3,
        total_tokens=900,
        cumulative_tokens=5_900,
    )

    usage = scan_local_codex_usage(tmp_path, _weekly_limit(reset), now=now)

    assert usage.tokens.total_tokens == 1_900
    assert usage.tokens.requests == 2
    assert not usage.weighted_complete


def test_rollback_placeholder_with_unchanged_cumulative_usage_is_not_counted(tmp_path: Path) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    reset = now + timedelta(days=6)
    event_time = now - timedelta(minutes=10)
    session = tmp_path / "sessions/2026/08/13/rollout-2026-08-13T12-00-00-efefefef-efef-efef-efef-efefefefefef.jsonl"
    _write_speed_setting(session, timestamp=event_time - timedelta(seconds=3), service_tier="default")
    _write_model_context(session, timestamp=event_time - timedelta(seconds=2), model="gpt-5.6-sol")
    _write_token_event(
        session,
        timestamp=event_time - timedelta(seconds=1),
        reset=reset,
        used_percent=2,
        total_tokens=1_000,
        input_tokens=800,
        output_tokens=200,
        cumulative_tokens=5_000,
        limit_id="codex_bengalfox",
    )
    _write_token_event(
        session,
        timestamp=event_time,
        reset=reset,
        used_percent=2,
        total_tokens=175_704,
        cumulative_tokens=5_000,
        limit_id="codex_bengalfox",
    )

    usage = scan_local_codex_usage(tmp_path, _weekly_limit(reset), now=now)

    assert usage.tokens.total_tokens == 1_000
    assert usage.tokens.requests == 1
    assert usage.weighted_complete
    assert usage.model_usage[0].weighted_credits is not None


def test_equal_usage_in_distinct_turns_is_not_mistaken_for_replay(tmp_path: Path) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    reset = now + timedelta(days=6)
    session = tmp_path / "sessions/2026/08/13/rollout-2026-08-13T12-00-00-eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee.jsonl"
    for index, turn_id in enumerate(("turn-a", "turn-b")):
        timestamp = now - timedelta(minutes=10 - index)
        _write_model_context(
            session,
            timestamp=timestamp - timedelta(seconds=1),
            model="gpt-5.6-luna",
            turn_id=turn_id,
        )
        _write_token_event(
            session,
            timestamp=timestamp,
            reset=reset,
            used_percent=2,
            total_tokens=900,
            input_tokens=700,
            output_tokens=200,
            cumulative_tokens=12_345,
        )

    usage = scan_local_codex_usage(tmp_path, _weekly_limit(reset), now=now)

    assert usage.tokens.total_tokens == 1_800
    assert usage.tokens.requests == 2
    assert usage.duplicate_events == 0


def test_account_observation_gap_becomes_pending_instead_of_wrong_account(tmp_path: Path) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    reset = now + timedelta(days=6)
    start = reset - timedelta(days=7)
    account_a = "a" * 24
    account_b = "b" * 24
    store = CodexAccountObservationStore(tmp_path / "account-observations.json")
    store.observe(account_a, start + timedelta(hours=1), inferred_started_at=start)
    store.observe(account_a, start + timedelta(hours=2))
    store.observe(account_b, start + timedelta(hours=4))
    store.observe(account_b, now)
    intervals = store.load()
    assert intervals[0].account_key == account_a
    assert intervals[0].ended_at == start + timedelta(hours=2)
    assert intervals[1].account_key == account_b
    assert intervals[1].started_at == start + timedelta(hours=4)

    session = tmp_path / "sessions/2026/08/13/rollout-2026-08-13T12-00-00-cccccccc-cccc-cccc-cccc-cccccccccccc.jsonl"
    _write_model_context(session, timestamp=start + timedelta(hours=3), model="gpt-5.6-sol")
    _write_token_event(
        session,
        timestamp=start + timedelta(hours=3, seconds=1),
        reset=reset,
        used_percent=2,
        total_tokens=700,
        cumulative_tokens=1_000,
    )
    _write_model_context(session, timestamp=start + timedelta(hours=4, minutes=1), model="gpt-5.6-sol")
    _write_token_event(
        session,
        timestamp=start + timedelta(hours=4, minutes=1, seconds=1),
        reset=reset,
        used_percent=3,
        total_tokens=900,
        cumulative_tokens=2_000,
    )

    usage = scan_local_codex_usage(
        tmp_path,
        _weekly_limit(reset),
        account_key=account_b,
        account_intervals=intervals,
        now=now,
    )

    assert usage.tokens.total_tokens == 900
    assert usage.pending_tokens.total_tokens == 700

    store = CodexManualAttributionStore(tmp_path / "manual-attributions.json")
    assert len(usage.pending_event_ids) == 1
    assert store.claim(account_b, int(reset.timestamp()), usage.pending_event_ids) == 1
    assert store.claim(account_b, int(reset.timestamp()), usage.pending_event_ids) == 0

    claimed = scan_local_codex_usage(
        tmp_path,
        _weekly_limit(reset),
        account_key=account_b,
        account_intervals=intervals,
        now=now,
        claimed_event_ids=store.claimed_event_ids(account_b, int(reset.timestamp())),
    )

    assert claimed.tokens.total_tokens == 1_600
    assert claimed.pending_tokens.total_tokens == 0
    assert claimed.pending_event_ids == ()


def test_new_observer_does_not_claim_previous_process_offline_gap(tmp_path: Path) -> None:
    path = tmp_path / "account-observations.json"
    account = "a" * 24
    first_seen = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=2)
    first = CodexAccountObservationStore(path)
    first.observe(account, first_seen, inferred_started_at=first_seen - timedelta(hours=1))

    second = CodexAccountObservationStore(path)
    second.observe(account, first_seen + timedelta(hours=2))
    intervals = second.load()

    assert len(intervals) == 2
    assert intervals[0].last_seen_at == first_seen
    assert intervals[1].started_at == first_seen + timedelta(hours=2)


def test_history_keeps_distinct_masked_snapshots_for_switched_accounts(tmp_path: Path) -> None:
    first_responses, _reset = _responses(tmp_path, email="first.person@example.com")
    second_responses, _reset = _responses(tmp_path, email="second.person@example.com")

    first = CodexUsageClient(
        Path("/fake/codex"),
        transport=lambda *_args: first_responses,
    ).fetch_report()
    second = CodexUsageClient(
        Path("/fake/codex"),
        transport=lambda *_args: second_responses,
    ).fetch_report()
    second = replace(
        second,
        account=CodexAccount(
            key=second.account.key,
            label=second.account.label,
            plan_type="plus",
        ),
        fetched_at=first.fetched_at + timedelta(seconds=1),
    )
    store = CodexUsageHistoryStore(tmp_path / "petnest" / "codex-usage-history.json")

    store.save_report(first)
    store.save_report(second)

    snapshots = store.load()
    persisted = store.path.read_text(encoding="utf-8")
    assert len(snapshots) == 2
    assert snapshots[0].account_key != snapshots[1].account_key
    assert {item.plan_type for item in snapshots} == {"pro", "plus"}
    assert "first.person@example.com" not in persisted
    assert "second.person@example.com" not in persisted
    assert "fi*****@example.com" in persisted
    assert "se*****@example.com" in persisted


def test_device_store_separates_accounts_windows_and_replaces_each_device(tmp_path: Path) -> None:
    store = CodexDeviceUsageStore(tmp_path / "codex-usage-devices.json")
    first = CodexDeviceUsageSnapshot(
        account_key="a" * 24,
        device_id="laptop-a",
        device_label="MacBook",
        window_resets_at=2_000_000_000,
        window_duration_minutes=10_080,
        updated_at=datetime.now(UTC).isoformat(),
        input_tokens=700,
        cached_input_tokens=200,
        cache_write_input_tokens=0,
        output_tokens=300,
        reasoning_output_tokens=0,
        total_tokens=1_000,
        requests=2,
        model_usage=(CodexModelUsage("gpt-5.5", uses=2, total_tokens=1_000),),
        reasoning_usage=(CodexReasoningUsage("high", uses=2),),
    )
    replacement = replace(first, total_tokens=1_500, requests=3)
    other_account = replace(first, account_key="b" * 24, device_id="laptop-b")
    other_window = replace(first, device_id="laptop-c", window_resets_at=2_000_100_000)

    store.save(first)
    store.save(replacement)
    store.save(replace(replacement, window_resets_at=2_000_000_005, total_tokens=1_600))
    store.save(other_account)
    store.save(other_window)

    matching = store.load(
        account_key="a" * 24,
        window_resets_at=2_000_000_000,
    )
    assert len(matching) == 1
    assert matching[0].device_id == "laptop-a"
    assert matching[0].tokens.total_tokens == 1_600
    assert matching[0].tokens.requests == 3
    assert matching[0].model_usage[0].model == "gpt-5.5"
    assert matching[0].reasoning_usage == (CodexReasoningUsage("high", uses=2),)
    assert len(store.load()) == 3


def test_device_store_reuses_floating_empty_cycle_without_losing_real_history(tmp_path: Path) -> None:
    store = CodexDeviceUsageStore(tmp_path / "devices.json")
    now = datetime.now(UTC).replace(microsecond=0)
    earlier = now - timedelta(minutes=1)
    idle = CodexDeviceUsageSnapshot(
        account_key="a" * 24, device_id="laptop", device_label="Laptop",
        window_resets_at=int((earlier + timedelta(days=7)).timestamp()),
        window_duration_minutes=10_080, updated_at=earlier.isoformat(),
        input_tokens=0, cached_input_tokens=0, cache_write_input_tokens=0,
        output_tokens=0, reasoning_output_tokens=0, total_tokens=0, requests=0,
        account_used_percent=0,
    )
    active = replace(
        idle,
        window_resets_at=int((now - timedelta(days=1)).timestamp()),
        updated_at=(now - timedelta(days=2)).isoformat(),
        input_tokens=100, total_tokens=100, requests=1, account_used_percent=8,
    )
    latest = replace(
        idle,
        window_resets_at=int((now + timedelta(days=7)).timestamp()),
        updated_at=now.isoformat(),
    )
    store.save(active)
    store.save(idle)
    store.save(latest)
    store.save(idle)  # A delayed sync must not replace the newer observation.

    rows = store.load(account_key=idle.account_key)
    assert len(rows) == 2
    assert rows[0].window_resets_at == latest.window_resets_at
    assert any(item.total_tokens == 100 and item.account_used_percent == 8 for item in rows)


def test_history_treats_small_reset_jitter_as_one_cycle(tmp_path: Path) -> None:
    responses, _reset = _responses(tmp_path)
    report = CodexUsageClient(Path("/fake/codex"), transport=lambda *_args: responses).fetch_report()
    window = report.primary_limit.primary
    assert window is not None and window.resets_at is not None
    jittered_limit = replace(
        report.primary_limit,
        primary=replace(window, resets_at=window.resets_at + timedelta(seconds=1)),
    )
    jittered = replace(
        report,
        rate_limits=(jittered_limit,),
        primary_limit=jittered_limit,
        fetched_at=report.fetched_at + timedelta(seconds=1),
    )
    store = CodexUsageHistoryStore(tmp_path / "history.json")

    store.save_report(report)
    store.save_report(jittered)

    assert len(store.load_cycles(report.account.key)) == 1


def test_history_keeps_each_quota_cycle_and_finalizes_the_expired_local_total(tmp_path: Path) -> None:
    responses, current_reset = _responses(tmp_path)
    current = CodexUsageClient(
        Path("/fake/codex"),
        transport=lambda *_args: responses,
    ).fetch_report()
    previous_reset = current_reset - timedelta(days=7)
    previous_limit = replace(
        current.primary_limit,
        primary=CodexRateWindow(90, 10_080, previous_reset),
    )
    previous = replace(
        current,
        rate_limits=(previous_limit,),
        primary_limit=previous_limit,
        local_usage=LocalCodexUsage(tokens=CodexTokenUsage(total_tokens=111, requests=1)),
        fetched_at=previous_reset - timedelta(minutes=1),
    )
    current = replace(
        current,
        local_usage=LocalCodexUsage(tokens=CodexTokenUsage(total_tokens=222, requests=2)),
    )
    store = CodexUsageHistoryStore(tmp_path / "history.json")

    store.save_report(previous)
    store.save_report(current)

    cycles = store.load_cycles(current.account.key)
    assert len(cycles) == 2
    assert cycles[0].local_tokens == 222
    assert not cycles[0].finalized
    assert cycles[1].local_tokens == 111
    assert cycles[1].finalized
    assert store.load() == (cycles[0],)


@pytest.mark.parametrize("outcome", ["complete", "other_account", "other_workspace", "changed_count", "failure"])
def test_missing_reset_card_expiry_retries_once_for_same_account(tmp_path, outcome):
    original, _ = _responses(tmp_path)
    original[3]["accountId"] = "workspace-1"
    original[3]["rateLimitResetCredits"]["credits"] = []
    calls = []

    def transport(executable, messages, expected, timeout):
        calls.append(expected)
        if len(calls) == 1:
            return original
        assert all(m.get("method") != "account/usage/read" for m in messages)
        assert timeout <= 6
        if outcome == "failure":
            raise CodexUsageError("offline")
        response, _ = _responses(tmp_path, email="other@example.com" if outcome == "other_account" else "person@example.com")
        response[3]["accountId"] = "workspace-2" if outcome == "other_workspace" else "workspace-1"
        if outcome == "changed_count":
            response[3]["rateLimitResetCredits"]["availableCount"] = 2
        return response

    report = CodexUsageClient(Path("/fake/codex"), transport=transport).fetch_report()
    assert calls == [{1, 2, 3, 4}, {1, 2, 3}]
    summary = codex_usage_module.CodexCreditSummary.from_report(report)
    assert summary.reset_count == 1
    assert len(summary.reset_expiries) == (1 if outcome == "complete" else 0)


def test_device_claim_excludes_events_from_local_scan_and_survives_resync(tmp_path: Path) -> None:
    now = datetime.now(UTC).replace(microsecond=0)
    reset = now + timedelta(days=6)
    epoch = int(reset.timestamp())
    key = "a" * 24
    limit = _weekly_limit(reset)
    session = tmp_path / "sessions/rollout-claim.jsonl"
    when = now - timedelta(minutes=5)
    _write_speed_setting(session, timestamp=when, service_tier="default")
    _write_model_context(session, timestamp=when, model="gpt-6.2-sol", turn_id="first")
    for offset, amount in [(0, 1000), (12, 700), (20, 200)]:
        _write_token_event(
            session, timestamp=when + timedelta(seconds=offset), reset=reset + timedelta(seconds=offset),
            used_percent=1, total_tokens=amount, input_tokens=amount,
        )
    usage = scan_local_codex_usage(tmp_path, limit, now=now)
    assert usage.pending_tokens.total_tokens == 900
    assert usage.tokens.total_tokens == 1000
    report = CodexUsageReport(
        account=CodexAccount(key, "us*****@example.com", "pro"),
        rate_limits=(limit,), primary_limit=limit, account_tokens=AccountTokenSummary(),
        daily_usage=(), local_usage=usage, fetched_at=now, codex_home=tmp_path,
    )
    peer = CodexDeviceUsageSnapshot.from_report(report, device_id="peer", device_label="办公电脑")
    claim = codex_usage_module.pending_device_usage(report, peer)
    with pytest.raises(ValueError):
        codex_usage_module.pending_device_usage(report, replace(peer, account_key="b" * 24))
    with pytest.raises(ValueError):
        codex_usage_module.pending_device_usage(report, replace(peer, window_resets_at=epoch + 60))
    path = tmp_path / "claims.json"
    path.write_text(json.dumps({"schema_version": 1, "claims": {f"{key}:{epoch}": ["existing"]}}))
    store = CodexManualAttributionStore(path)
    assert store.claim(key, epoch, usage.pending_event_ids, device_usage=claim) == 2
    store = CodexManualAttributionStore(path)
    assert store.device_claims(key, epoch + 60) == ()
    assert store.device_claims("b" * 24, epoch) == ()
    with pytest.raises(ValueError):
        store.claim(key, epoch, usage.pending_event_ids, device_usage=claim)
    with pytest.raises(ValueError):
        store.claim(key, epoch, usage.pending_event_ids)
    assert store.claim(key, epoch, ["new"]) == 1
    local, assigned = store.event_sets(key, epoch)
    assert local == {"existing", "new"}
    assert assigned == set(usage.pending_event_ids)
    scanned = scan_local_codex_usage(
        tmp_path, limit, now=now, claimed_event_ids=local, assigned_event_ids=assigned,
    )
    assert scanned.tokens == usage.tokens
    assert not scanned.pending_event_ids
    assert scanned.pending_tokens.total_tokens == 0
    outgoing = CodexDeviceUsageSnapshot.from_report(
        replace(report, local_usage=scanned), device_id="local", device_label="本机",
    )
    assert outgoing.total_tokens == 1000 and not outgoing.pending_tokens
    batches = store.device_claims(key, epoch)
    assert batches == (claim,)
    assert codex_usage_module.apply_device_claims((), batches) == batches
    combined, = codex_usage_module.apply_device_claims((peer,), batches)
    assert combined.total_tokens == 1900
    assert combined.requests == 3 and combined.standard_uses == 2
    assert combined.model_usage[0].total_tokens == 1900
    assert combined.model_usage[0].api_pricing[0].requests == 3
    assert combined.weighted_credits == pytest.approx(peer.weighted_credits + claim.weighted_credits)
    assert combined.reasoning_usage[0].uses == 2
    newer = replace(peer, device_label="新名字", total_tokens=1300)
    refreshed, = codex_usage_module.apply_device_claims((newer,), batches)
    assert refreshed.total_tokens == 2200 and refreshed.device_label == "新名字"
    assert peer.total_tokens == 1000
    # Older clients can display a pre-corrected snapshot but will replace it on sync.
    raw = json.loads(path.read_bytes())
    raw["legacy_snapshots"] = {
        codex_usage_module._device_cycle_key(peer): {
            "original": asdict(peer),
            "display": asdict(combined),
        }
    }
    path.write_text(json.dumps(raw))
    assert store.display_devices((combined,), batches) == (combined,)
    assert store.display_devices((newer,), batches) == (refreshed,)
    store.undo_device_claim(claim)
    assert store.display_devices((combined,), ()) == (peer,)
    assert not store.device_claims(key, epoch)
    assert store.event_sets(key, epoch) == (local, frozenset())
