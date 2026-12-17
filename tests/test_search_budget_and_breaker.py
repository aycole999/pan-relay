"""搜索总时长预算与 Telegram 通道断网快速熔断测试。"""

import time
import unittest
from unittest.mock import patch

import requests

from src.services import search_service


class TestSearchCircuitBreakerAndBudget(unittest.TestCase):
    @patch("src.services.search_service.plugin_manager.get_enabled_plugins", return_value=[])
    @patch("src.services.search_service.read_all_api_configs_from_db", return_value=[])
    @patch("src.services.search_service.search_telegram_channel")
    @patch("src.services.search_service.get_enabled_channel_names")
    @patch("src.services.system_config_service.get_search_scheduler_config")
    def test_tg_circuit_breaker_trips_quickly(
        self,
        mock_sched,
        mock_channels,
        mock_tg_search,
        _mock_apis,
        _mock_plugins,
    ):
        mock_sched.return_value = {
            "total_timeout": 20,
            "api": {"proxy": "", "timeout": 5, "max_workers": 4},
            "tg": {"enabled": True, "proxy": "", "timeout": 5, "max_workers": 2},
            "plugin": {"timeout": 5, "max_workers": 4},
        }
        mock_channels.return_value = [f"ch_{i}" for i in range(30)]
        call_count = 0

        def _always_unreachable(*_args, **_kwargs):
            nonlocal call_count
            call_count += 1
            raise requests.exceptions.ConnectionError("Network is unreachable")

        mock_tg_search.side_effect = _always_unreachable

        list(search_service.iter_upstream_search_results("庆余年"))
        self.assertLessEqual(call_count, 8)

    @patch("src.services.search_service.plugin_manager.get_enabled_plugins", return_value=[])
    @patch("src.services.search_service.read_all_api_configs_from_db", return_value=[])
    @patch("src.services.search_service.search_telegram_channel")
    @patch("src.services.search_service.get_enabled_channel_names", return_value=["slow1", "slow2"])
    @patch("src.services.system_config_service.get_search_scheduler_config")
    def test_total_timeout_budget_stops_slow_sources(
        self,
        mock_sched,
        _mock_channels,
        mock_tg_search,
        _mock_apis,
        _mock_plugins,
    ):
        mock_sched.return_value = {
            "total_timeout": 3,
            "api": {"proxy": "", "timeout": 10, "max_workers": 4},
            "tg": {"enabled": True, "proxy": "", "timeout": 10, "max_workers": 2},
            "plugin": {"timeout": 10, "max_workers": 4},
        }

        def _very_slow(*_args, **_kwargs):
            time.sleep(8)
            return []

        mock_tg_search.side_effect = _very_slow
        t0 = time.monotonic()
        list(search_service.iter_upstream_search_results("三体", total_timeout=3))
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 4.5)


if __name__ == "__main__":
    unittest.main()
