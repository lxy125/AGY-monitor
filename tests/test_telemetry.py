import json
import os
import tempfile
import time
import unittest
from pathlib import Path

from agy_monitor.daemon import discover_live_hubs
from agy_monitor.telemetry import (
    collapse_quota_pools,
    format_reset_countdown,
    format_tokens,
    parse_duration_sec,
    summarize_generator_call,
    summarize_quotas,
)


class TelemetryTests(unittest.TestCase):
    def test_parse_duration_sec(self) -> None:
        self.assertAlmostEqual(parse_duration_sec("4.112708s"), 4.112708, places=6)
        self.assertAlmostEqual(parse_duration_sec("850ms"), 0.85, places=6)
        self.assertAlmostEqual(parse_duration_sec("1m2.5s"), 62.5, places=6)
        self.assertIsNone(parse_duration_sec(""))
        self.assertIsNone(parse_duration_sec(None))

    def test_summarize_generator_call_settled_tps_and_context(self) -> None:
        meta = {
            "chatModel": {
                "modelDisplayName": "Gemini 4 Hydrogen (High)",
                "model": "MODEL_PLACEHOLDER_M525",
                "timeToFirstToken": "2.0s",
                "streamingDuration": "5.0s",
                "usage": {
                    "model": "MODEL_PLACEHOLDER_M525",
                    "inputTokens": "5000",
                    "cacheReadTokens": "95000",
                    "outputTokens": "1000",
                    "thinkingOutputTokens": "400",
                    "responseOutputTokens": "600",
                },
                "chatStartMetadata": {
                    "contextWindowMetadata": {
                        "estimatedTokensUsed": 99000,
                        "maxContextTokens": 512000,
                        "tokenBreakdown": {
                            "groups": [
                                {"name": "Chat Messages", "numTokens": 80000},
                                {"name": "Tools", "numTokens": 9000},
                            ]
                        },
                    }
                },
            }
        }
        res = summarize_generator_call(meta)
        self.assertIsNotNone(res)
        self.assertEqual(res.phase, "settled")
        self.assertAlmostEqual(res.streaming_tps, 200.0)
        self.assertAlmostEqual(res.display_tps, 200.0)
        self.assertAlmostEqual(res.tps, 142.9)
        self.assertAlmostEqual(res.cache_hit_pct, 95.0)
        self.assertEqual(res.context_used, 101000)
        self.assertAlmostEqual(res.context_pct, 19.7)
        self.assertEqual(len(res.breakdown_groups), 2)

    def test_summarize_generator_call_warming_phase(self) -> None:
        meta = {
            "chatModel": {
                "modelDisplayName": "Gemini 4",
                "timeToFirstToken": "1.2s",
                "streamingDuration": "0.1s",
                "usage": {"outputTokens": "5"},
            }
        }
        res = summarize_generator_call(meta)
        self.assertIsNotNone(res)
        self.assertEqual(res.phase, "warming")
        self.assertIsNone(res.display_tps)

    def test_summarize_quotas_and_collapse(self) -> None:
        now_ts = 1700000000.0
        payload = {
            "userStatus": {
                "cascadeModelConfigData": {
                    "clientModelConfigs": [
                        {
                            "label": "Gemini 4 Hydrogen (High)",
                            "modelOrAlias": {"model": "MODEL_A"},
                            "maxTokens": 512000,
                            "quotaInfo": {
                                "remainingFraction": 0.95,
                                "resetTime": "2023-11-15T00:13:20Z",
                            },
                        },
                        {
                            "label": "Gemini 4 Neon (High)",
                            "modelOrAlias": {"model": "MODEL_B"},
                            "maxTokens": 512000,
                            "quotaInfo": {
                                "remainingFraction": 0.95,
                                "resetTime": "2023-11-15T00:13:20Z",
                            },
                        },
                        {
                            "label": "Claude Sonnet",
                            "modelOrAlias": {"model": "MODEL_C"},
                            "quotaInfo": {
                                "remainingFraction": 1.0,
                                "resetTime": "2023-11-14T23:13:20Z",
                            },
                        },
                    ]
                }
            }
        }
        items, caps = summarize_quotas(payload, active_model_id="MODEL_A", now_ts=now_ts)
        self.assertEqual(caps["MODEL_A"], 512000)
        self.assertEqual(len(items), 3)
        pools = collapse_quota_pools(items)
        self.assertEqual(len(pools), 2)
        self.assertTrue(pools[0]["is_active"])
        self.assertEqual(pools[0]["label"], "Gemini 4 Hydrogen (High)")
        self.assertEqual(format_reset_countdown("2023-11-14T23:13:20Z", now_ts=now_ts), "1h 00m")
        self.assertEqual(format_tokens(133115), "133.1k")

    def test_discover_live_hubs_filters_dead_pids(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            old_hub = Path(tmp) / "hub_old.json"
            new_hub = Path(tmp) / "hub_new.json"
            dead_hub = Path(tmp) / "hub_dead.json"

            old_hub.write_text(json.dumps({"pid": 101, "httpsPort": 50001, "csrfToken": "t1"}), encoding="utf-8")
            time.sleep(0.02)
            new_hub.write_text(json.dumps({"pid": 102, "httpsPort": 50002, "csrfToken": "t2"}), encoding="utf-8")
            dead_hub.write_text(json.dumps({"pid": 999, "httpsPort": 50003, "csrfToken": "t3"}), encoding="utf-8")

            os.utime(old_hub, (1000, 1000))
            os.utime(new_hub, (2000, 2000))

            hubs = discover_live_hubs(daemon_dir=tmp, pid_alive_fn=lambda p: p in (101, 102))
            self.assertEqual([h.pid for h in hubs], [102, 101])
            self.assertEqual(hubs[0].origin, "https://127.0.0.1:50002")


if __name__ == "__main__":
    unittest.main()
