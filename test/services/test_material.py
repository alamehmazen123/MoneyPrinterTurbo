import io
import os
import random
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import requests
from PIL import Image

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from app.config import config
from app.services import material, twelvelabs


class TestDeliberateOpeningShot(unittest.TestCase):
    """_reorder_with_deliberate_opening_shot() — video-quality roadmap Phase 9."""

    def _item(self, url, search_term=None):
        item = material.MaterialInfo()
        item.url = url
        item.source_info = {"search_term": search_term} if search_term else {}
        return item

    def test_pins_the_first_term_match_to_slot_zero(self):
        items = [
            self._item("a", "beach"),
            self._item("b", "sunset"),
            self._item("c", "sunset"),
            self._item("d", "beach"),
        ]
        for seed in range(20):
            result = material._reorder_with_deliberate_opening_shot(
                list(items), ["sunset", "beach"], rng=random.Random(seed)
            )
            self.assertEqual(result[0].source_info["search_term"], "sunset")

    def test_preserves_the_full_candidate_set(self):
        items = [self._item(str(i), "beach") for i in range(5)]
        result = material._reorder_with_deliberate_opening_shot(
            list(items), ["beach"], rng=random.Random(1)
        )
        self.assertEqual(
            sorted(item.url for item in result), sorted(item.url for item in items)
        )

    def test_falls_back_to_plain_shuffle_with_no_search_terms(self):
        items = [self._item(str(i)) for i in range(5)]
        result = material._reorder_with_deliberate_opening_shot(
            list(items), [], rng=random.Random(2)
        )
        self.assertEqual(len(result), 5)

    def test_falls_back_to_plain_shuffle_when_no_candidate_matches_first_term(self):
        # The first term's own results were all filtered out upstream (e.g. aspect mismatch) —
        # nothing to prefer, so this must not raise and must still return every candidate.
        items = [self._item(str(i), "beach") for i in range(4)]
        result = material._reorder_with_deliberate_opening_shot(
            list(items), ["nonexistent-term", "beach"], rng=random.Random(3)
        )
        self.assertEqual(len(result), 4)

    def test_ignores_items_with_non_dict_source_info(self):
        # A test double or third-party extension might leave source_info as None/a non-dict —
        # must be treated as "no known search term" rather than raising.
        odd_item = self._item("odd")
        odd_item.source_info = None
        items = [odd_item, self._item("normal", "beach")]
        result = material._reorder_with_deliberate_opening_shot(
            list(items), ["beach"], rng=random.Random(4)
        )
        self.assertEqual(result[0].url, "normal")


class TestMaterialTlsVerification(unittest.TestCase):
    def setUp(self):
        self.original_app_config = dict(config.app)
        self.original_proxy_config = dict(config.proxy)

    def tearDown(self):
        config.app.clear()
        config.app.update(self.original_app_config)
        config.proxy.clear()
        config.proxy.update(self.original_proxy_config)

    def test_search_pexels_uses_tls_verification_by_default(self):
        """
        默认路径必须开启 TLS 校验，避免素材 API key 和返回的素材 URL
        在公共网络或不可信代理环境中被中间人攻击截获或篡改。
        """
        config.app["pexels_api_keys"] = ["pexels-key"]
        config.app.pop("tls_verify", None)
        config.proxy.clear()

        fake_response = SimpleNamespace(
            json=lambda: {
                "videos": [
                    {
                        "id": 321,
                        "url": "https://www.pexels.com/video/example-321/?token=drop",
                        "duration": 8,
                        "user": {
                            "id": 654,
                            "name": "Pexels Creator",
                            "url": "https://www.pexels.com/@creator/?key=drop",
                        },
                        "video_files": [
                            {
                                "id": 987,
                                "width": 1080,
                                "height": 1920,
                                "link": "https://example.com/video.mp4",
                            }
                        ],
                    }
                ]
            }
        )

        with patch("app.services.material.requests.get", return_value=fake_response) as get:
            results = material.search_videos_pexels("cat", minimum_duration=1)

        self.assertEqual(len(results), 1)
        self.assertTrue(get.call_args.kwargs["verify"])
        self.assertEqual(results[0].source_info["asset_id"], "321")
        self.assertEqual(
            results[0].source_info["source_page"],
            "https://www.pexels.com/video/example-321/",
        )
        self.assertEqual(
            results[0].source_info["creator"]["profile_page"],
            "https://www.pexels.com/@creator/",
        )
        self.assertEqual(results[0].source_info["rendition"]["id"], "987")

    def test_search_pixabay_allows_explicit_tls_disable_for_proxy(self):
        """
        少数企业代理会使用自签证书。该场景必须显式配置关闭 TLS 校验，
        不能再由代码硬编码默认关闭。
        """
        config.app["pixabay_api_keys"] = ["pixabay-key"]
        config.app["tls_verify"] = False
        config.proxy.clear()

        fake_response = SimpleNamespace(
            status_code=200,
            headers={"content-type": "application/json"},
            text="",
            json=lambda: {
                "hits": [
                    {
                        "duration": 8,
                        "videos": {
                            "large": {
                                "width": 1920,
                                "height": 1080,
                                "url": "https://example.com/video.mp4",
                            }
                        },
                    }
                ]
            }
        )

        with patch("app.services.material.requests.get", return_value=fake_response) as get:
            results = material.search_videos_pixabay(
                "cat",
                minimum_duration=1,
                video_aspect=material.VideoAspect.landscape,
            )

        self.assertEqual(len(results), 1)
        self.assertFalse(get.call_args.kwargs["verify"])

    def test_remote_searches_only_return_requested_orientation(self):
        """
        三个素材源都必须只返回目标方向的素材，避免竖屏任务混入横屏素材后
        通过 letterbox 产生明显黑边。Pexels 使用远端参数并在本地校验，
        Pixabay 和 Coverr 使用响应尺寸做本地过滤。
        """
        config.app["pexels_api_keys"] = ["pexels-key"]
        config.app["pixabay_api_keys"] = ["pixabay-key"]
        config.app["coverr_api_keys"] = ["coverr-key"]
        config.proxy.clear()

        pexels_response = SimpleNamespace(
            json=lambda: {
                "videos": [
                    {
                        "id": 1,
                        "duration": 8,
                        "video_files": [
                            {
                                "id": 11,
                                "width": 1920,
                                "height": 1080,
                                "link": "https://example.com/landscape.mp4",
                            }
                        ],
                    },
                    {
                        "id": 2,
                        "duration": 8,
                        "video_files": [
                            {
                                "id": 22,
                                "width": 1080,
                                "height": 1920,
                                "link": "https://example.com/portrait.mp4",
                            }
                        ],
                    },
                ]
            }
        )
        pixabay_response = SimpleNamespace(
            status_code=200,
            headers={"content-type": "application/json"},
            text="",
            json=lambda: {
                "hits": [
                    {
                        "id": 1,
                        "duration": 8,
                        "videos": {
                            "large": {
                                "width": 1920,
                                "height": 1080,
                                "url": "https://example.com/landscape.mp4",
                            }
                        },
                    },
                    {
                        "id": 2,
                        "duration": 8,
                        "videos": {
                            "large": {
                                "width": 1080,
                                "height": 1920,
                                "url": "https://example.com/portrait.mp4",
                            }
                        },
                    },
                ]
            },
        )
        coverr_response = SimpleNamespace(
            json=lambda: {
                "hits": [
                    {
                        "id": "landscape",
                        "duration": 8,
                        "max_width": 1920,
                        "max_height": 1080,
                        "urls": {
                            "mp4_download": "https://example.com/landscape.mp4"
                        },
                    },
                    {
                        "id": "portrait",
                        "duration": 8,
                        "max_width": 1080,
                        "max_height": 1920,
                        "urls": {
                            "mp4_download": "https://example.com/portrait.mp4"
                        },
                    },
                    {
                        "id": "unknown",
                        "duration": 8,
                        "urls": {"mp4_download": "https://example.com/unknown.mp4"},
                    },
                ]
            }
        )

        with patch(
            "app.services.material.requests.get",
            return_value=pexels_response,
        ) as get:
            pexels_results = material.search_videos_pexels(
                "city",
                minimum_duration=1,
                video_aspect=material.VideoAspect.portrait,
            )
            pexels_url = get.call_args.args[0]
        with patch(
            "app.services.material.requests.get",
            return_value=pixabay_response,
        ):
            pixabay_results = material.search_videos_pixabay(
                "city",
                minimum_duration=1,
                video_aspect=material.VideoAspect.portrait,
            )
        with patch(
            "app.services.material.requests.get",
            return_value=coverr_response,
        ) as get:
            coverr_results = material.search_videos_coverr(
                "city",
                minimum_duration=1,
                video_aspect=material.VideoAspect.portrait,
            )
            coverr_url = get.call_args.args[0]

        self.assertIn("/v1/videos/search?", pexels_url)
        self.assertIn("orientation=portrait", pexels_url)
        self.assertIn("page_size=20", coverr_url)
        self.assertIn("filter=is_vertical%3Atrue", coverr_url)
        for results in (pexels_results, pixabay_results, coverr_results):
            self.assertEqual(
                [item.url for item in results],
                ["https://example.com/portrait.mp4"],
            )

    def test_video_aspect_matching_rejects_unknown_dimensions(self):
        """无法确认方向的素材不能进入严格的横竖屏候选列表。"""
        self.assertTrue(
            material._matches_video_aspect(
                1080,
                1920,
                material.VideoAspect.portrait,
            )
        )
        self.assertFalse(
            material._matches_video_aspect(
                1920,
                1080,
                material.VideoAspect.portrait,
            )
        )
        self.assertTrue(
            material._matches_video_aspect(
                None,
                None,
                material.VideoAspect.portrait,
                is_vertical=True,
            )
        )
        self.assertFalse(
            material._matches_video_aspect(
                None,
                None,
                material.VideoAspect.portrait,
            )
        )
        self.assertTrue(
            material._matches_video_aspect(
                1080,
                1080,
                material.VideoAspect.square,
            )
        )
        self.assertFalse(
            material._matches_video_aspect(
                1080,
                1920,
                material.VideoAspect.square,
            )
        )

    def test_coverr_passes_orientation_filter_to_remote_search(self):
        """Coverr 横竖屏搜索应在服务端筛选，方形素材继续使用本地尺寸校验。"""
        config.app["coverr_api_keys"] = ["coverr-key"]
        config.proxy.clear()
        fake_response = SimpleNamespace(json=lambda: {"hits": []})
        cases = (
            (material.VideoAspect.portrait, "filter=is_vertical%3Atrue"),
            (material.VideoAspect.landscape, "filter=is_vertical%3Afalse"),
            (material.VideoAspect.square, None),
        )

        for aspect, expected_filter in cases:
            with self.subTest(aspect=aspect), patch(
                "app.services.material.requests.get",
                return_value=fake_response,
            ) as get:
                material.search_videos_coverr(
                    "city",
                    minimum_duration=1,
                    video_aspect=aspect,
                )
                request_url = get.call_args.args[0]

            self.assertIn("page_size=20", request_url)
            if expected_filter:
                self.assertIn(expected_filter, request_url)
            else:
                self.assertNotIn("filter=", request_url)

    def test_square_search_preserves_crop_compatible_materials(self):
        """
        Pixabay 和 Coverr 很少提供原生方形视频。方形输出必须继续接受可裁剪的
        横屏素材，否则选择这两个来源时会在搜索阶段直接得到空列表。
        """
        config.app["pixabay_api_keys"] = ["pixabay-key"]
        config.app["coverr_api_keys"] = ["coverr-key"]
        config.proxy.clear()
        pixabay_response = SimpleNamespace(
            status_code=200,
            headers={"content-type": "application/json"},
            text="",
            json=lambda: {
                "hits": [
                    {
                        "id": 1,
                        "duration": 8,
                        "videos": {
                            "large": {
                                "width": 1920,
                                "height": 1080,
                                "url": "https://example.com/pixabay-landscape.mp4",
                            }
                        },
                    }
                ]
            },
        )
        coverr_response = SimpleNamespace(
            json=lambda: {
                "hits": [
                    {
                        "id": "landscape",
                        "duration": 8,
                        "max_width": 1920,
                        "max_height": 1080,
                        "urls": {
                            "mp4_download": "https://example.com/coverr-landscape.mp4"
                        },
                    }
                ]
            }
        )

        with patch(
            "app.services.material.requests.get",
            return_value=pixabay_response,
        ):
            pixabay_results = material.search_videos_pixabay(
                "city",
                minimum_duration=1,
                video_aspect=material.VideoAspect.square,
            )
        with patch(
            "app.services.material.requests.get",
            return_value=coverr_response,
        ):
            coverr_results = material.search_videos_coverr(
                "city",
                minimum_duration=1,
                video_aspect=material.VideoAspect.square,
            )

        self.assertEqual(
            [item.url for item in pixabay_results],
            ["https://example.com/pixabay-landscape.mp4"],
        )
        self.assertEqual(
            [item.url for item in coverr_results],
            ["https://example.com/coverr-landscape.mp4"],
        )

    def test_search_pixabay_does_not_log_api_key(self):
        config.app["pixabay_api_keys"] = ["pixabay-secret-key"]
        config.proxy.clear()

        fake_response = SimpleNamespace(
            status_code=200,
            headers={"content-type": "application/json"},
            text="",
            json=lambda: {"hits": []},
        )

        with patch(
            "app.services.material.requests.get", return_value=fake_response
        ), patch("app.services.material.logger.info") as log:
            material.search_videos_pixabay("cat", minimum_duration=1)

        logged_messages = " ".join(str(call.args[0]) for call in log.call_args_list)
        self.assertNotIn("pixabay-secret-key", logged_messages)

    def test_search_pixabay_reports_cloudflare_challenge(self):
        """
        Cloudflare Challenge 返回的是 HTML，不是 Pixabay API 的 JSON。
        应直接说明服务端拦截原因，避免用户只看到没有上下文的 JSON 解析错误。
        """
        config.app["pixabay_api_keys"] = ["pixabay-secret-key"]
        config.proxy.clear()

        fake_response = SimpleNamespace(
            status_code=429,
            headers={
                "content-type": "text/html; charset=UTF-8",
                "cf-mitigated": "challenge",
                "cf-ray": "test-ray",
            },
            text="<html><title>Just a moment...</title></html>",
        )

        with patch(
            "app.services.material.requests.get", return_value=fake_response
        ), patch("app.services.material.logger.error") as log:
            results = material.search_videos_pixabay("nature", minimum_duration=1)

        logged_messages = " ".join(str(call.args[0]) for call in log.call_args_list)
        self.assertEqual(results, [])
        self.assertIn("Cloudflare challenge", logged_messages)
        self.assertIn("cf_ray=test-ray", logged_messages)
        self.assertNotIn("pixabay-secret-key", logged_messages)
        self.assertNotIn("Just a moment", logged_messages)

    def test_search_pixabay_reports_api_rate_limit(self):
        """
        Pixabay 自身的 429 限流与 Cloudflare HTML Challenge 是不同问题。
        保留 Retry-After 可以帮助用户判断何时重试，同时不记录响应正文。
        """
        config.app["pixabay_api_keys"] = ["pixabay-key"]
        config.proxy.clear()

        fake_response = SimpleNamespace(
            status_code=429,
            headers={
                "content-type": "text/plain; charset=UTF-8",
                "retry-after": "60",
            },
            text="API rate limit exceeded",
        )

        with patch(
            "app.services.material.requests.get", return_value=fake_response
        ), patch("app.services.material.logger.error") as log:
            results = material.search_videos_pixabay("nature", minimum_duration=1)

        logged_messages = " ".join(str(call.args[0]) for call in log.call_args_list)
        self.assertEqual(results, [])
        self.assertIn("API rate limit exceeded", logged_messages)
        self.assertIn("retry_after=60", logged_messages)

    def test_search_pixabay_reports_non_json_response(self):
        """
        即使状态码为 200，上游代理也可能返回登录页或其他非 JSON 内容。
        该场景应记录响应类型，而不是向外暴露底层 JSONDecodeError。
        """
        config.app["pixabay_api_keys"] = ["pixabay-key"]
        config.proxy.clear()

        def raise_invalid_json():
            raise ValueError("Expecting value: line 1 column 1")

        fake_response = SimpleNamespace(
            status_code=200,
            headers={"content-type": "text/plain"},
            text="unexpected response",
            json=raise_invalid_json,
        )

        with patch(
            "app.services.material.requests.get", return_value=fake_response
        ), patch("app.services.material.logger.error") as log:
            results = material.search_videos_pixabay("nature", minimum_duration=1)

        logged_messages = " ".join(str(call.args[0]) for call in log.call_args_list)
        self.assertEqual(results, [])
        self.assertIn("unexpected non-JSON response", logged_messages)
        self.assertNotIn("Expecting value", logged_messages)

    def test_search_pixabay_redacts_api_key_from_network_error(self):
        """
        requests 的连接异常可能回显完整请求 URL。异常详情仍应保留用于排查，
        但 URL 查询参数中的 Pixabay API Key 必须在写入日志前脱敏。
        """
        api_key = "pixabay-secret-key"
        config.app["pixabay_api_keys"] = [api_key]
        config.proxy.clear()
        error = requests.ConnectionError(
            "request failed for "
            f"https://pixabay.com/api/videos/?q=nature&key={api_key}"
        )

        with patch(
            "app.services.material.requests.get", side_effect=error
        ), patch("app.services.material.logger.error") as log:
            results = material.search_videos_pixabay("nature", minimum_duration=1)

        logged_messages = " ".join(str(call.args[0]) for call in log.call_args_list)
        self.assertEqual(results, [])
        self.assertIn("ConnectionError", logged_messages)
        self.assertIn("key=***", logged_messages)
        self.assertNotIn(api_key, logged_messages)

    def test_search_pixabay_redacts_proxy_credentials_from_network_error(self):
        """
        代理连接异常可能回显含认证信息的完整代理 URL。日志应保留异常类型，
        但不能把代理用户名和密码持久化到日志文件。
        """
        proxy_url = "http://proxy-user:proxy-password@proxy.example.com:8080"
        config.app["pixabay_api_keys"] = ["pixabay-key"]
        config.proxy.clear()
        config.proxy["http"] = proxy_url
        error = requests.exceptions.ProxyError(
            f"failed to connect to proxy {proxy_url}"
        )

        with patch(
            "app.services.material.requests.get", side_effect=error
        ), patch("app.services.material.logger.error") as log:
            results = material.search_videos_pixabay("nature", minimum_duration=1)

        logged_messages = " ".join(str(call.args[0]) for call in log.call_args_list)
        self.assertEqual(results, [])
        self.assertIn("ProxyError", logged_messages)
        self.assertNotIn("proxy-user", logged_messages)
        self.assertNotIn("proxy-password", logged_messages)

    def test_save_video_uses_tls_verification_by_default(self):
        config.app.pop("tls_verify", None)
        config.proxy.clear()

        fake_response = SimpleNamespace(content=b"fake-video")

        class FakeVideoFileClip:
            duration = 1
            fps = 24

            def __init__(self, path):
                self.path = path

            def close(self):
                return None

        with tempfile.TemporaryDirectory() as temp_dir:
            with patch(
                "app.services.material.requests.get", return_value=fake_response
            ) as get, patch("app.services.material.VideoFileClip", FakeVideoFileClip):
                video_path = material.save_video(
                    "https://example.com/video.mp4?token=abc", save_dir=temp_dir
                )

            self.assertTrue(os.path.exists(video_path))
            self.assertTrue(get.call_args.kwargs["verify"])

    def test_download_videos_accepts_plain_string_concat_mode(self):
        """
        download_videos 可能被服务层或测试直接传入字符串模式，而不是
        VideoConcatMode 枚举。这里用空搜索词避免真实网络请求，只验证
        字符串 "random" 不会再因为访问 `.value` 抛 AttributeError。
        """
        result = material.download_videos(
            task_id="string-concat-mode",
            search_terms=[],
            video_concat_mode="random",
        )

        self.assertEqual(result, [])

    def test_material_source_record_uses_public_whitelist(self):
        """
        任务清单只应包含可追溯的公开字段，不能写入签名参数、下载地址、
        调用方传入的额外字段或本机绝对路径。
        """
        item = material.MaterialInfo(
            provider="pixabay",
            url="https://cdn.example.com/video.mp4?token=secret",
            duration=12,
            source_info={
                "provider": "pixabay",
                "search_term": "city",
                "asset_id": 123,
                "source_page": "https://pixabay.com/videos/city-123/?key=secret",
                "creator": {
                    "id": 456,
                    "name": "Creator",
                    "profile_page": "https://pixabay.com/users/creator/?token=secret",
                    "email": "private@example.com",
                },
                "rendition": {
                    "id": "large",
                    "width": 1920,
                    "height": 1080,
                    "download_url": "https://cdn.example.com/private",
                },
                "api_key": "must-not-persist",
            },
        )

        record = material._material_source_record(
            item,
            "/Users/example/private/task/vid-123.mp4",
        )
        serialized = str(record)

        self.assertEqual(record["local_file"], "vid-123.mp4")
        self.assertEqual(
            record["source_page"],
            "https://pixabay.com/videos/city-123/",
        )
        self.assertEqual(
            record["creator"]["profile_page"],
            "https://pixabay.com/users/creator/",
        )
        self.assertEqual(
            record["rendition"],
            {"id": "large", "width": 1920, "height": 1080},
        )
        self.assertNotIn("secret", serialized)
        self.assertNotIn("/Users/example", serialized)
        self.assertNotIn("private@example.com", serialized)

    def test_material_source_record_carries_shot_plan_scene_fields(self):
        """video-quality roadmap Phase 14: emotion/visual_description/transition_hint set by
        _download_videos_by_shot_plan must flow through into the persisted record, purely
        additively — every other selection path simply never sets these keys."""
        item = material.MaterialInfo(
            provider="pexels",
            url="https://cdn.example.com/video.mp4",
            duration=5,
            source_info={
                "search_term": "worried mother kitchen",
                "emotion": "concern",
                "visual_description": "a mother looking worriedly at food",
                "transition_hint": "cut",
            },
        )

        record = material._material_source_record(item, "/tmp/vid.mp4")

        self.assertEqual(record["emotion"], "concern")
        self.assertEqual(record["visual_description"], "a mother looking worriedly at food")
        self.assertEqual(record["transition_hint"], "cut")

    def test_material_source_record_omits_scene_fields_when_absent(self):
        item = material.MaterialInfo(
            provider="pexels",
            url="https://cdn.example.com/video.mp4",
            duration=5,
            source_info={"search_term": "city"},
        )

        record = material._material_source_record(item, "/tmp/vid.mp4")

        for field in ("emotion", "visual_description", "transition_hint"):
            self.assertNotIn(field, record)

    def test_download_videos_can_round_robin_terms_in_script_order(self):
        """
        开启按文案顺序匹配素材后，不能让第一个关键词的多个候选先把
        音频时长填满。这里模拟两个关键词各有多个候选，验证下载顺序是
        term1-第1个、term2-第1个、term1-第2个，贴近脚本叙事顺序。
        """
        search_results = {
            "opening city": [
                material.MaterialInfo(
                    provider="pexels",
                    url="https://v.example/a1.mp4",
                    duration=3,
                    source_info={
                        "provider": "pexels",
                        "search_term": "opening city",
                        "asset_id": "a1",
                    },
                ),
                material.MaterialInfo(
                    provider="pexels",
                    url="https://v.example/a2.mp4",
                    duration=3,
                    source_info={
                        "provider": "pexels",
                        "search_term": "opening city",
                        "asset_id": "a2",
                    },
                ),
            ],
            "middle office": [
                material.MaterialInfo(
                    provider="pexels",
                    url="https://v.example/b1.mp4",
                    duration=3,
                    source_info={
                        "provider": "pexels",
                        "search_term": "middle office",
                        "asset_id": "b1",
                    },
                ),
                material.MaterialInfo(
                    provider="pexels",
                    url="https://v.example/b2.mp4",
                    duration=3,
                    source_info={
                        "provider": "pexels",
                        "search_term": "middle office",
                        "asset_id": "b2",
                    },
                ),
            ],
        }
        downloaded_urls = []

        def fake_search(search_term, minimum_duration, video_aspect):
            return search_results[search_term]

        def fake_save_video(video_url, save_dir=""):
            downloaded_urls.append(video_url)
            return f"/tmp/{video_url.rsplit('/', 1)[-1]}"

        with (
            patch.dict(config.app, {"material_directory": ""}),
            patch.object(material, "search_videos_pexels", side_effect=fake_search),
            patch.object(material, "save_video", side_effect=fake_save_video),
            patch.object(
                material.material_cache,
                "load_material_search_cache",
                return_value=None,
            ),
            patch.object(material.material_cache, "save_material_search_cache"),
            patch.object(
                material.task_artifacts,
                "patch_script_data",
                return_value=True,
            ) as patch_script,
        ):
            result = material.download_videos(
                task_id="ordered-materials",
                search_terms=["opening city", "middle office"],
                source="pexels",
                audio_duration=7,
                max_clip_duration=3,
                match_script_order=True,
            )

        self.assertEqual(
            downloaded_urls,
            [
                "https://v.example/a1.mp4",
                "https://v.example/b1.mp4",
                "https://v.example/a2.mp4",
            ],
        )
        self.assertEqual(result, ["/tmp/a1.mp4", "/tmp/b1.mp4", "/tmp/a2.mp4"])
        recorded_sources = patch_script.call_args.kwargs["material_sources"]
        self.assertEqual(
            [source["asset_id"] for source in recorded_sources],
            ["a1", "b1", "a2"],
        )
        self.assertEqual(
            [source["local_file"] for source in recorded_sources],
            ["a1.mp4", "b1.mp4", "a2.mp4"],
        )

    def test_download_videos_follows_shot_plan_scene_order_and_tags_metadata(self):
        """video-quality roadmap Phase 14: a shot plan downloads round-robin by SCENE (not by
        term), and every downloaded item's material_source record carries that scene's
        emotion/visual_description/transition_hint."""
        shot_plan = [
            {
                "id": 1,
                "search_terms": ["worried mother kitchen"],
                "emotion": "concern",
                "visual_description": "a mother looking worriedly at food",
                "transition_hint": "cut",
            },
            {
                "id": 2,
                "search_terms": ["doctor explaining"],
                "emotion": "trust",
                "visual_description": "a doctor calmly explaining prevention",
                "transition_hint": "dissolve",
            },
        ]
        search_results = {
            "worried mother kitchen": [
                material.MaterialInfo(
                    provider="pexels", url="https://v.example/a1.mp4", duration=3,
                    source_info={"asset_id": "a1"},
                ),
                material.MaterialInfo(
                    provider="pexels", url="https://v.example/a2.mp4", duration=3,
                    source_info={"asset_id": "a2"},
                ),
            ],
            "doctor explaining": [
                material.MaterialInfo(
                    provider="pexels", url="https://v.example/b1.mp4", duration=3,
                    source_info={"asset_id": "b1"},
                ),
            ],
        }
        downloaded_urls = []

        def fake_search(search_term, minimum_duration, video_aspect):
            return search_results[search_term]

        def fake_save_video(video_url, save_dir=""):
            downloaded_urls.append(video_url)
            return f"/tmp/{video_url.rsplit('/', 1)[-1]}"

        with (
            patch.dict(config.app, {"material_directory": ""}),
            patch.object(material, "search_videos_pexels", side_effect=fake_search),
            patch.object(material, "save_video", side_effect=fake_save_video),
            patch.object(
                material.material_cache, "load_material_search_cache", return_value=None
            ),
            patch.object(material.material_cache, "save_material_search_cache"),
            patch.object(
                material.task_artifacts, "patch_script_data", return_value=True
            ) as patch_script,
        ):
            result = material.download_videos(
                task_id="shot-plan-materials",
                search_terms=[],
                source="pexels",
                audio_duration=7,
                max_clip_duration=3,
                shot_plan=shot_plan,
            )

        # Round-robin by scene: scene 1's first candidate, then scene 2's only candidate, then
        # scene 1's second candidate — not scene 1's whole pool before scene 2 gets a turn.
        self.assertEqual(
            downloaded_urls,
            ["https://v.example/a1.mp4", "https://v.example/b1.mp4", "https://v.example/a2.mp4"],
        )
        self.assertEqual(result, ["/tmp/a1.mp4", "/tmp/b1.mp4", "/tmp/a2.mp4"])

        recorded_sources = patch_script.call_args.kwargs["material_sources"]
        by_asset_id = {source["asset_id"]: source for source in recorded_sources}
        self.assertEqual(by_asset_id["a1"]["emotion"], "concern")
        self.assertEqual(by_asset_id["a1"]["search_term"], "worried mother kitchen")
        self.assertEqual(by_asset_id["b1"]["emotion"], "trust")
        self.assertEqual(by_asset_id["b1"]["transition_hint"], "dissolve")
        self.assertEqual(by_asset_id["a2"]["visual_description"], "a mother looking worriedly at food")

    def test_download_videos_shot_plan_falls_back_to_second_term_when_first_draws_a_blank(self):
        shot_plan = [
            {
                "id": 1,
                "search_terms": ["nonexistent term", "backup term"],
                "emotion": "neutral",
            },
        ]

        def fake_search(search_term, minimum_duration, video_aspect):
            if search_term == "backup term":
                return [
                    material.MaterialInfo(
                        provider="pexels", url="https://v.example/c1.mp4", duration=3,
                        source_info={"asset_id": "c1"},
                    ),
                ]
            return []

        with (
            patch.dict(config.app, {"material_directory": ""}),
            patch.object(material, "search_videos_pexels", side_effect=fake_search),
            patch.object(
                material, "save_video",
                side_effect=lambda video_url, save_dir="": "/tmp/c1.mp4",
            ),
            patch.object(
                material.material_cache, "load_material_search_cache", return_value=None
            ),
            patch.object(material.material_cache, "save_material_search_cache"),
            patch.object(material.task_artifacts, "patch_script_data", return_value=True),
        ):
            result = material.download_videos(
                task_id="shot-plan-fallback",
                search_terms=[],
                source="pexels",
                audio_duration=3,
                max_clip_duration=3,
                shot_plan=shot_plan,
            )

        self.assertEqual(result, ["/tmp/c1.mp4"])

    def test_material_source_persistence_failure_does_not_break_download(self):
        """辅助任务记录失败时，已经下载成功的素材仍应正常返回给成片主流程。"""
        item = material.MaterialInfo(
            provider="pexels",
            url="https://v.example/a1.mp4",
            duration=5,
            source_info={"provider": "pexels", "asset_id": "a1"},
        )

        with (
            patch.dict(config.app, {"material_directory": ""}),
            patch.object(material, "search_videos_pexels", return_value=[item]),
            patch.object(material, "save_video", return_value="/tmp/a1.mp4"),
            patch.object(
                material.material_cache,
                "load_material_search_cache",
                return_value=None,
            ),
            patch.object(material.material_cache, "save_material_search_cache"),
            patch.object(
                material.task_artifacts,
                "patch_script_data",
                side_effect=OSError("disk unavailable"),
            ),
            patch.object(material.logger, "warning") as warning,
        ):
            result = material.download_videos(
                task_id="persist-failure",
                search_terms=["city"],
                source="pexels",
                audio_duration=1,
                max_clip_duration=5,
            )

        self.assertEqual(result, ["/tmp/a1.mp4"])
        self.assertTrue(warning.called)


class TestCoverrProvider(unittest.TestCase):
    """
    Coverr 视频素材源(spec: 2026-06-09-coverr-video-provider-design.md)。
    全部用 unittest.mock 替换 requests，确保 CI 不依赖真实网络和真实 API key。
    """

    def setUp(self):
        self.original_app_config = dict(config.app)
        self.original_proxy_config = dict(config.proxy)

    def tearDown(self):
        config.app.clear()
        config.app.update(self.original_app_config)
        config.proxy.clear()
        config.proxy.update(self.original_proxy_config)

    # ---------------- Tests for search_videos_coverr ----------------

    def test_search_coverr_uses_mp4_download_url(self):
        """
        search_videos_coverr 应把每个 hit 转成 MaterialInfo，并把 urls.mp4_download
        直接作为 MaterialInfo.url。
        按 Coverr 官方文档 (api.coverr.co/docs/videos/#download-a-video),
        GET mp4_download 本身就被 Coverr 计入下载统计,无需额外 PATCH ping。
        同时验证 Authorization header 使用 Bearer scheme。
        """
        config.app["coverr_api_keys"] = ["coverr-key"]
        config.app.pop("tls_verify", None)
        config.proxy.clear()

        fake_response = SimpleNamespace(
            json=lambda: {
                "page": 0,
                "pages": 50,
                "page_size": 20,
                "total": 1,
                "hits": [
                    {
                        "id": "S1YbPl1NfI",
                        "duration": 11.625,
                        "aspect_ratio": "16:9",
                        "canonical_url": "https://coverr.co/videos/example?token=drop",
                        "creator": {
                            "id": "creator-1",
                            "name": "Coverr Creator",
                            "profile_url": "https://coverr.co/creators/example?key=drop",
                        },
                        "max_width": 3840,
                        "max_height": 2160,
                        "urls": {
                            "mp4": "https://storage.coverr.co/videos/abc?token=xyz",
                            "mp4_preview": "https://storage.coverr.co/videos/abc/preview?token=xyz",
                            "mp4_download": "https://storage.coverr.co/videos/abc/download?token=xyz",
                        },
                    }
                ],
            }
        )

        with patch(
            "app.services.material.requests.get", return_value=fake_response
        ) as get:
            results = material.search_videos_coverr(
                "nature",
                minimum_duration=5,
                video_aspect=material.VideoAspect.landscape,
            )

        self.assertEqual(len(results), 1)
        item = results[0]
        self.assertEqual(item.provider, "coverr")
        self.assertEqual(item.duration, 11)
        # url 字段就是 mp4_download URL,不再做 coverr://id|url 编码
        self.assertEqual(
            item.url, "https://storage.coverr.co/videos/abc/download?token=xyz"
        )
        self.assertEqual(item.source_info["asset_id"], "S1YbPl1NfI")
        self.assertEqual(
            item.source_info["source_page"],
            "https://coverr.co/videos/example",
        )
        self.assertEqual(
            item.source_info["creator"]["profile_page"],
            "https://coverr.co/creators/example",
        )
        # Bearer auth + TLS verify on by default
        self.assertEqual(
            get.call_args.kwargs["headers"]["Authorization"], "Bearer coverr-key"
        )
        self.assertTrue(get.call_args.kwargs["verify"])

    def test_search_coverr_uses_tls_verification_by_default(self):
        """与 pexels/pixabay 一致:未显式配置时 TLS 校验默认开启。"""
        config.app["coverr_api_keys"] = ["coverr-key"]
        config.app.pop("tls_verify", None)
        config.proxy.clear()

        fake_response = SimpleNamespace(json=lambda: {"hits": []})

        with patch(
            "app.services.material.requests.get", return_value=fake_response
        ) as get:
            material.search_videos_coverr("nature", minimum_duration=1)

        self.assertTrue(get.call_args.kwargs["verify"])

    def test_search_coverr_allows_explicit_tls_disable_for_proxy(self):
        """企业自签证书代理场景必须能显式关闭 TLS 校验。"""
        config.app["coverr_api_keys"] = ["coverr-key"]
        config.app["tls_verify"] = False
        config.proxy.clear()

        fake_response = SimpleNamespace(json=lambda: {"hits": []})

        with patch(
            "app.services.material.requests.get", return_value=fake_response
        ) as get:
            material.search_videos_coverr("nature", minimum_duration=1)

        self.assertFalse(get.call_args.kwargs["verify"])

    def test_search_coverr_filters_by_min_duration_and_accepts_string(self):
        """
        Coverr duration 字段在不同响应里可能是 number 或 string,
        两种格式都要接受;低于 minimum_duration 的应被过滤。
        """
        config.app["coverr_api_keys"] = ["coverr-key"]
        config.app.pop("tls_verify", None)
        config.proxy.clear()

        fake_response = SimpleNamespace(
            json=lambda: {
                "hits": [
                    {
                        "id": "shortvid",
                        "duration": 3,  # below minimum
                        "urls": {"mp4_download": "https://example.com/a.mp4"},
                    },
                    {
                        "id": "stringdur",
                        "duration": "10.500000",  # string accepted
                        "max_width": 1080,
                        "max_height": 1920,
                        "urls": {"mp4_download": "https://example.com/b.mp4"},
                    },
                ]
            }
        )

        with patch(
            "app.services.material.requests.get", return_value=fake_response
        ):
            results = material.search_videos_coverr("x", minimum_duration=5)

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].duration, 10)
        self.assertEqual(results[0].url, "https://example.com/b.mp4")

    def test_search_coverr_skips_invalid_items(self):
        """缺 id 或缺 urls.mp4_download 的条目应被跳过,不应抛异常。"""
        config.app["coverr_api_keys"] = ["coverr-key"]
        config.app.pop("tls_verify", None)
        config.proxy.clear()

        fake_response = SimpleNamespace(
            json=lambda: {
                "hits": [
                    {  # missing urls.mp4_download
                        "id": "no-download",
                        "duration": 10,
                        "urls": {"mp4_preview": "https://example.com/preview.mp4"},
                    },
                    {  # missing id
                        "duration": 10,
                        "urls": {"mp4_download": "https://example.com/x.mp4"},
                    },
                    {  # valid baseline
                        "id": "good",
                        "duration": 10,
                        "max_width": 1080,
                        "max_height": 1920,
                        "urls": {"mp4_download": "https://example.com/good.mp4"},
                    },
                ]
            }
        )

        with patch(
            "app.services.material.requests.get", return_value=fake_response
        ):
            results = material.search_videos_coverr("x", minimum_duration=1)

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].url, "https://example.com/good.mp4")

    def test_search_coverr_returns_empty_on_failure(self):
        """
        响应结构异常 / 网络异常时,函数必须返回 [] 而不是抛异常,
        与 pexels/pixabay 行为保持一致。
        """
        config.app["coverr_api_keys"] = ["coverr-key"]
        config.app.pop("tls_verify", None)
        config.proxy.clear()

        # Subtest A: malformed response (no "hits" key)
        with self.subTest("malformed response"):
            fake_response = SimpleNamespace(
                json=lambda: {"error": "rate limited"}
            )
            with patch(
                "app.services.material.requests.get", return_value=fake_response
            ):
                results = material.search_videos_coverr("x", minimum_duration=1)
            self.assertEqual(results, [])

        # Subtest B: network exception bubbles up from requests.get
        with self.subTest("network exception"):
            with patch(
                "app.services.material.requests.get",
                side_effect=requests.ConnectionError("boom"),
            ):
                results = material.search_videos_coverr("x", minimum_duration=1)
            self.assertEqual(results, [])

    # ---------------- Tests for download_videos coverr branch ----------------

    def test_download_videos_passes_mp4_download_url_to_save_video(self):
        """
        在 source="coverr" 时:
          1. dispatch 到 search_videos_coverr
          2. coverr item 走通用下载路径:save_video 收到的就是 mp4_download URL
             (不再有 coverr://id|url 编码,也不再调用 PATCH ping)
          3. 返回保存路径
        """
        config.app["coverr_api_keys"] = ["coverr-key"]
        config.app.pop("tls_verify", None)
        config.app.pop("material_directory", None)
        config.proxy.clear()

        fake_item = material.MaterialInfo()
        fake_item.provider = "coverr"
        fake_item.url = "https://storage.coverr.co/videos/abc/download?token=xyz"
        fake_item.duration = 10

        with patch(
            "app.services.material.search_videos_coverr",
            return_value=[fake_item],
        ) as search, patch(
            "app.services.material.save_video",
            return_value="/tmp/coverr-saved.mp4",
        ) as save, patch(
            "app.services.material.material_cache.load_material_search_cache",
            return_value=None,
        ), patch(
            "app.services.material.material_cache.save_material_search_cache",
        ):
            result = material.download_videos(
                task_id="t-coverr",
                search_terms=["nature"],
                source="coverr",
                audio_duration=5,
                max_clip_duration=5,
            )

        # 1. dispatch
        self.assertEqual(search.call_count, 1)

        # 2. save_video 收到的就是 mp4_download URL,原样传入
        save_url = save.call_args.kwargs.get("video_url") or save.call_args.args[0]
        self.assertEqual(
            save_url, "https://storage.coverr.co/videos/abc/download?token=xyz"
        )

        # 3. 返回值正确
        self.assertEqual(result, ["/tmp/coverr-saved.mp4"])

    def test_download_videos_skips_near_duplicate_candidates(self):
        """video-quality roadmap Phase 8: a candidate whose representative-frame hash is a
        near-duplicate of one already accepted for this video is skipped in favor of the next
        candidate, so the same shot doesn't fill two slots in one render."""
        config.app.pop("material_directory", None)
        config.proxy.clear()

        items = []
        for i in range(3):
            item = material.MaterialInfo()
            item.provider = "pexels"
            item.url = f"https://example.com/video-{i}.mp4"
            item.duration = 5
            items.append(item)

        saved_paths = ["/tmp/vid-0.mp4", "/tmp/vid-1.mp4", "/tmp/vid-2.mp4"]
        # vid-1's hash is a near-duplicate of vid-0's (distance 2, well under the default
        # threshold of 8); vid-2's hash is unrelated (large distance) and must be accepted.
        hashes = {
            "/tmp/vid-0.mp4": 0b0000_0000,
            "/tmp/vid-1.mp4": 0b0000_0011,
            "/tmp/vid-2.mp4": 0xFFFF_FFFF_FFFF_0000,
        }

        with patch(
            "app.services.material.search_videos_pexels",
            return_value=items,
        ), patch(
            "app.services.material.save_video",
            side_effect=saved_paths,
        ), patch(
            "app.services.material.material_cache.load_material_search_cache",
            return_value=None,
        ), patch(
            "app.services.material.material_cache.save_material_search_cache",
        ), patch(
            "app.services.material._compute_video_representative_hash",
            side_effect=lambda path: hashes[path],
        ):
            result = material.download_videos(
                task_id="t-dedup",
                search_terms=["nature"],
                source="pexels",
                video_concat_mode="sequential",
                audio_duration=100,
                max_clip_duration=5,
            )

        self.assertEqual(result, ["/tmp/vid-0.mp4", "/tmp/vid-2.mp4"])

    def test_download_videos_reports_duplicate_count_via_quality_stats(self):
        """video-quality roadmap Phase 10: when a caller passes a quality_stats dict, each
        skipped near-duplicate increments duplicates_filtered — the Render Quality Report's
        raw material for later warning thresholds. Callers that don't care (quality_stats=None,
        the default) see no behavior change, per test_download_videos_skips_near_duplicate_
        candidates above."""
        config.app.pop("material_directory", None)
        config.proxy.clear()

        items = []
        for i in range(3):
            item = material.MaterialInfo()
            item.provider = "pexels"
            item.url = f"https://example.com/video-{i}.mp4"
            item.duration = 5
            items.append(item)

        saved_paths = ["/tmp/vid-0.mp4", "/tmp/vid-1.mp4", "/tmp/vid-2.mp4"]
        hashes = {
            "/tmp/vid-0.mp4": 0b0000_0000,
            "/tmp/vid-1.mp4": 0b0000_0011,
            "/tmp/vid-2.mp4": 0xFFFF_FFFF_FFFF_0000,
        }
        quality_stats = {}

        with patch(
            "app.services.material.search_videos_pexels",
            return_value=items,
        ), patch(
            "app.services.material.save_video",
            side_effect=saved_paths,
        ), patch(
            "app.services.material.material_cache.load_material_search_cache",
            return_value=None,
        ), patch(
            "app.services.material.material_cache.save_material_search_cache",
        ), patch(
            "app.services.material._compute_video_representative_hash",
            side_effect=lambda path: hashes[path],
        ):
            material.download_videos(
                task_id="t-dedup-stats",
                search_terms=["nature"],
                source="pexels",
                video_concat_mode="sequential",
                audio_duration=100,
                max_clip_duration=5,
                quality_stats=quality_stats,
            )

        self.assertEqual(quality_stats["duplicates_filtered"], 1)

    def test_download_videos_prefers_first_search_term_as_opening_shot(self):
        """video-quality roadmap Phase 9: with concat_mode=random, the first downloaded clip
        should always match the first (most salient) search term, regardless of how the rest of
        the candidates shuffle — the opening shot shouldn't be left to chance like every other
        slot."""
        config.app.pop("material_directory", None)
        config.proxy.clear()

        def fake_search(search_term, minimum_duration, video_aspect):
            items = []
            for i in range(3):
                item = material.MaterialInfo()
                item.provider = "pexels"
                item.url = f"https://example.com/{search_term}-{i}.mp4"
                item.duration = 5
                item.source_info = {}
                items.append(item)
            return items

        def fake_save(video_url, save_dir=""):
            return f"/tmp/{video_url.rsplit('/', 1)[-1]}"

        with patch(
            "app.services.material.search_videos_pexels",
            side_effect=fake_search,
        ), patch(
            "app.services.material.save_video",
            side_effect=fake_save,
        ), patch(
            "app.services.material.material_cache.load_material_search_cache",
            return_value=None,
        ), patch(
            "app.services.material.material_cache.save_material_search_cache",
        ):
            result = material.download_videos(
                task_id="t-opening-shot",
                search_terms=["sunset", "beach"],
                source="pexels",
                video_concat_mode="random",
                audio_duration=100,
                max_clip_duration=5,
            )

        self.assertTrue(
            result[0].startswith("/tmp/sunset-"),
            f"expected the opening shot to match the first search term, got: {result[0]}",
        )

    def test_download_videos_opening_shot_falls_back_gracefully_when_first_term_has_no_hits(
        self,
    ):
        """The first search term returning nothing (or all filtered out) must not break the
        rest of the download — it just falls back to a plain shuffle."""
        config.app.pop("material_directory", None)
        config.proxy.clear()

        def fake_search(search_term, minimum_duration, video_aspect):
            if search_term == "sunset":
                return []
            item = material.MaterialInfo()
            item.provider = "pexels"
            item.url = f"https://example.com/{search_term}.mp4"
            item.duration = 5
            item.source_info = {}
            return [item]

        def fake_save(video_url, save_dir=""):
            return f"/tmp/{video_url.rsplit('/', 1)[-1]}"

        with patch(
            "app.services.material.search_videos_pexels",
            side_effect=fake_search,
        ), patch(
            "app.services.material.save_video",
            side_effect=fake_save,
        ), patch(
            "app.services.material.material_cache.load_material_search_cache",
            return_value=None,
        ), patch(
            "app.services.material.material_cache.save_material_search_cache",
        ):
            result = material.download_videos(
                task_id="t-opening-shot-fallback",
                search_terms=["sunset", "beach"],
                source="pexels",
                video_concat_mode="random",
                audio_duration=100,
                max_clip_duration=5,
            )

        self.assertEqual(result, ["/tmp/beach.mp4"])


class TestDownloadVideosTriggersAutoCacheCleanup(unittest.TestCase):
    """download_videos() must trigger the throttled automatic video-cache eviction
    (cache_manager.maybe_auto_clean_video_cache) on every call — the throttle itself lives in
    cache_manager and is tested there; this only checks the trigger wiring."""

    def test_calls_auto_cleanup_once_per_invocation(self):
        with patch.object(
            material.cache_manager, "maybe_auto_clean_video_cache"
        ) as auto_cleanup:
            # Empty search_terms short-circuits the whole search/download loop, so this
            # exercises only the cleanup trigger — no network or filesystem I/O.
            result = material.download_videos(
                task_id="cleanup-trigger-test", search_terms=[], source="pexels",
            )

        auto_cleanup.assert_called_once_with()
        self.assertEqual(result, [])

    def test_auto_cleanup_failure_does_not_break_material_download(self):
        with patch.object(
            material.cache_manager,
            "maybe_auto_clean_video_cache",
            side_effect=RuntimeError("disk error"),
        ):
            result = material.download_videos(
                task_id="cleanup-trigger-failure-test", search_terms=[], source="pexels",
            )

        self.assertEqual(result, [])


class TestWaveSpeedProvider(unittest.TestCase):
    """
    WaveSpeed AI 文生视频素材源。与其它素材源测试一致,全部用 unittest.mock
    替换 requests 和 time.sleep,CI 不依赖真实网络、真实 API key 和真实计费。
    """

    def setUp(self):
        self.original_app_config = dict(config.app)
        self.original_proxy_config = dict(config.proxy)
        config.app["wavespeed_api_keys"] = ["wavespeed-key"]
        config.app.pop("tls_verify", None)
        config.proxy.clear()

    def tearDown(self):
        config.app.clear()
        config.app.update(self.original_app_config)
        config.proxy.clear()
        config.proxy.update(self.original_proxy_config)

    @staticmethod
    def _json_response(payload):
        return SimpleNamespace(json=lambda: payload)

    def test_generate_wavespeed_submits_and_polls_to_completion(self):
        """
        提交请求必须携带 Bearer 鉴权、模型 ID 路径和 prompt/aspect_ratio/duration
        三个生成参数;轮询到 completed 后把 outputs 转成 MaterialInfo。
        """
        submit_response = self._json_response(
            {"code": 200, "message": "success", "data": {"id": "pred-123"}}
        )
        poll_responses = [
            self._json_response(
                {"code": 200, "data": {"id": "pred-123", "status": "processing"}}
            ),
            self._json_response(
                {
                    "code": 200,
                    "data": {
                        "id": "pred-123",
                        "status": "completed",
                        "outputs": ["https://cdn.example.com/out.mp4?sig=abc"],
                    },
                }
            ),
        ]

        with (
            patch(
                "app.services.material.requests.post", return_value=submit_response
            ) as post,
            patch(
                "app.services.material.requests.get", side_effect=poll_responses
            ) as get,
            patch("app.services.material.time.sleep") as sleep,
        ):
            results = material.generate_videos_wavespeed(
                "sunrise over mountains",
                minimum_duration=5,
                video_aspect=material.VideoAspect.portrait,
            )

        self.assertEqual(len(results), 1)
        item = results[0]
        self.assertEqual(item.provider, "wavespeed")
        # 签名 URL 必须原样保留,查询参数不能被剥离,否则下载会 403
        self.assertEqual(item.url, "https://cdn.example.com/out.mp4?sig=abc")
        self.assertEqual(item.duration, 5)
        self.assertEqual(item.source_info["asset_id"], "pred-123")
        self.assertEqual(item.source_info["search_term"], "sunrise over mountains")
        # 生成产物地址是临时签名 URL,不允许写入来源记录
        self.assertNotIn("source_page", item.source_info)

        self.assertIn(
            "/api/v3/bytedance/seedance-2.0-fast/text-to-video",
            post.call_args.args[0],
        )
        self.assertEqual(
            post.call_args.kwargs["headers"]["Authorization"],
            "Bearer wavespeed-key",
        )
        self.assertEqual(
            post.call_args.kwargs["json"],
            {
                "prompt": "sunrise over mountains",
                "aspect_ratio": "9:16",
                "duration": 5,
            },
        )
        self.assertTrue(post.call_args.kwargs["verify"])
        self.assertIn("/api/v3/predictions/pred-123/result", get.call_args.args[0])
        # processing 状态下必须等待轮询间隔,不能空转打满远端接口
        self.assertEqual(sleep.call_count, 1)

    def test_generate_wavespeed_uses_configured_model_id(self):
        """用户可以在配置中切换任意 WaveSpeed 文生视频模型。"""
        config.app["wavespeed_text_to_video_model"] = "wavespeed-ai/custom-t2v"
        submit_response = self._json_response({"code": 200, "data": {"id": "pred-9"}})
        poll_response = self._json_response(
            {
                "code": 200,
                "data": {
                    "id": "pred-9",
                    "status": "completed",
                    "outputs": ["https://cdn.example.com/a.mp4"],
                },
            }
        )

        with (
            patch(
                "app.services.material.requests.post", return_value=submit_response
            ) as post,
            patch("app.services.material.requests.get", return_value=poll_response),
        ):
            results = material.generate_videos_wavespeed(
                "city timelapse",
                minimum_duration=3,
                video_aspect=material.VideoAspect.landscape,
            )

        self.assertEqual(len(results), 1)
        self.assertIn("/api/v3/wavespeed-ai/custom-t2v", post.call_args.args[0])
        self.assertEqual(post.call_args.kwargs["json"]["aspect_ratio"], "16:9")

    def test_generate_wavespeed_returns_empty_on_failed_prediction(self):
        """failed/cancelled/timeout 都按空结果返回,让上层跳过该关键词继续。"""
        submit_response = self._json_response({"code": 200, "data": {"id": "pred-fail"}})
        poll_response = self._json_response(
            {
                "code": 200,
                "data": {
                    "id": "pred-fail",
                    "status": "failed",
                    "error": "content policy",
                },
            }
        )

        with (
            patch("app.services.material.requests.post", return_value=submit_response),
            patch("app.services.material.requests.get", return_value=poll_response),
        ):
            results = material.generate_videos_wavespeed("sunrise", minimum_duration=5)

        self.assertEqual(results, [])

    def test_generate_wavespeed_returns_empty_on_rejected_submission(self):
        """非 200 envelope(如 key 无效)不能进入轮询,直接返回空结果。"""
        submit_response = self._json_response({"code": 401, "message": "invalid api key"})

        with (
            patch("app.services.material.requests.post", return_value=submit_response),
            patch("app.services.material.requests.get") as get,
        ):
            results = material.generate_videos_wavespeed("sunrise", minimum_duration=5)

        self.assertEqual(results, [])
        get.assert_not_called()

    def test_generate_wavespeed_never_retries_submission_on_network_error(self):
        """
        提交没有收到响应不代表任务没有创建,重发 POST 会重复生成、重复扣费。
        因此提交绝不自动重试,并按"状态不明"上抛,让上层停止继续下单。
        """
        with patch(
            "app.services.material.requests.post",
            side_effect=requests.exceptions.ConnectionError("boom"),
        ) as post:
            with self.assertRaises(material.WaveSpeedUnconfirmedTaskError):
                material.generate_videos_wavespeed("sunrise", minimum_duration=5)

        self.assertEqual(post.call_count, 1)

    def test_generate_wavespeed_treats_server_error_submission_as_unconfirmed(self):
        """5xx 可能发生在任务创建之后,状态不明,不能当作"没扣费"继续。"""
        submit_response = SimpleNamespace(
            status_code=502, json=lambda: {"code": 502, "message": "bad gateway"}
        )

        with patch("app.services.material.requests.post", return_value=submit_response):
            with self.assertRaises(material.WaveSpeedUnconfirmedTaskError):
                material.generate_videos_wavespeed("sunrise", minimum_duration=5)

    def test_generate_wavespeed_retries_transient_poll_failures_on_same_task(self):
        """
        轮询遇到 429/5xx 或网络异常时,必须带着原来的 prediction id 退避重试,
        绝不能重新提交一次付费生成任务。
        """
        submit_response = self._json_response({"code": 200, "data": {"id": "pred-r1"}})
        rate_limited = SimpleNamespace(status_code=429, json=lambda: {"code": 429})
        completed = self._json_response(
            {
                "code": 200,
                "data": {
                    "id": "pred-r1",
                    "status": "completed",
                    "outputs": ["https://cdn.example.com/r1.mp4"],
                },
            }
        )

        with (
            patch(
                "app.services.material.requests.post", return_value=submit_response
            ) as post,
            patch(
                "app.services.material.requests.get",
                side_effect=[
                    rate_limited,
                    requests.exceptions.ConnectionError("boom"),
                    completed,
                ],
            ) as get,
            patch("app.services.material.time.sleep") as sleep,
        ):
            results = material.generate_videos_wavespeed("sunrise", minimum_duration=5)

        self.assertEqual(len(results), 1)
        # 只提交一次;三次 GET 全部指向同一个 prediction id
        self.assertEqual(post.call_count, 1)
        self.assertEqual(get.call_count, 3)
        for call in get.call_args_list:
            self.assertIn("/api/v3/predictions/pred-r1/result", call.args[0])
        # 线性退避:第 n 次重试等待 base * n
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [1.0, 2.0])

    def test_generate_wavespeed_raises_unconfirmed_after_poll_retries_exhausted(self):
        """
        连续临时失败超过上限后,任务状态仍然不明:任务可能还在远端运行。
        必须上抛并带上 prediction id,而不是当作失败让流程继续下单。
        """
        submit_response = self._json_response({"code": 200, "data": {"id": "pred-r2"}})

        with (
            patch("app.services.material.requests.post", return_value=submit_response),
            patch(
                "app.services.material.requests.get",
                side_effect=requests.exceptions.ConnectionError("boom"),
            ) as get,
            patch("app.services.material.time.sleep"),
        ):
            with self.assertRaises(material.WaveSpeedUnconfirmedTaskError) as ctx:
                material.generate_videos_wavespeed("sunrise", minimum_duration=5)

        self.assertEqual(ctx.exception.prediction_id, "pred-r2")
        self.assertEqual(get.call_count, material.WAVESPEED_MAX_POLL_RETRIES + 1)

    def test_generate_wavespeed_raises_unconfirmed_on_local_wait_timeout(self):
        """本地等待超时,远端任务仍在运行,状态不明,不能继续提交新任务。"""
        submit_response = self._json_response({"code": 200, "data": {"id": "pred-r3"}})
        processing = self._json_response(
            {"code": 200, "data": {"id": "pred-r3", "status": "processing"}}
        )
        clock = iter([0.0, 0.0, material.WAVESPEED_RUN_TIMEOUT_SECONDS + 1])

        with (
            patch("app.services.material.requests.post", return_value=submit_response),
            patch("app.services.material.requests.get", return_value=processing),
            patch(
                "app.services.material.time.monotonic", side_effect=lambda: next(clock)
            ),
            patch("app.services.material.time.sleep"),
        ):
            with self.assertRaises(material.WaveSpeedUnconfirmedTaskError) as ctx:
                material.generate_videos_wavespeed("sunrise", minimum_duration=5)

        self.assertEqual(ctx.exception.prediction_id, "pred-r3")

    def test_download_videos_wavespeed_stops_submitting_after_unconfirmed_task(self):
        """
        回归:某个片段的任务状态不明时,后续关键词绝不能再触发新的付费生成
        请求——否则第一个任务可能仍在运行/已完成,造成重复生成和额外扣费。
        已经下载成功的素材照常返回。
        """
        first_item = self._generated_item("term-1", "https://cdn.example.com/1.mp4")

        def fake_generate(search_term, minimum_duration, video_aspect):
            if search_term == "term-1":
                return [first_item]
            raise material.WaveSpeedUnconfirmedTaskError(
                "state unknown", prediction_id="pred-stuck"
            )

        with (
            patch(
                "app.services.material.generate_videos_wavespeed",
                side_effect=fake_generate,
            ) as generate,
            patch(
                "app.services.material.save_video",
                return_value="/tmp/1.mp4",
            ),
        ):
            result = material.download_videos(
                task_id="test-wavespeed-unconfirmed",
                search_terms=["term-1", "term-2", "term-3"],
                source="wavespeed",
                audio_duration=100,
                max_clip_duration=5,
            )

        # term-2 抛出状态不明后立即停止,term-3 不能再产生生成请求
        self.assertEqual(generate.call_count, 2)
        self.assertEqual(result, ["/tmp/1.mp4"])

    def test_download_videos_wavespeed_retries_original_download_url(self):
        """
        产物已经付费生成,下载抖动必须优先重试同一个签名地址,而不是重新
        提交一次付费生成任务。
        """
        item = self._generated_item("term-1", "https://cdn.example.com/1.mp4")

        with (
            patch(
                "app.services.material.generate_videos_wavespeed",
                return_value=[item],
            ) as generate,
            patch(
                "app.services.material.save_video",
                side_effect=[
                    requests.exceptions.ConnectionError("boom"),
                    "/tmp/1.mp4",
                ],
            ) as save,
            patch("app.services.material.time.sleep"),
        ):
            result = material.download_videos(
                task_id="test-wavespeed-download-retry",
                search_terms=["term-1"],
                source="wavespeed",
                audio_duration=5,
                max_clip_duration=5,
            )

        self.assertEqual(result, ["/tmp/1.mp4"])
        # 重试打在同一个地址上,且没有触发第二次付费生成
        self.assertEqual(save.call_count, 2)
        self.assertEqual(generate.call_count, 1)
        for call in save.call_args_list:
            self.assertEqual(
                call.kwargs.get("video_url") or call.args[0],
                "https://cdn.example.com/1.mp4",
            )

    def test_download_videos_wavespeed_bypasses_search_cache(self):
        """
        生成源不参与 24 小时搜索缓存:签名 URL 会过期,复用缓存还会让不同
        任务反复拿到同一段生成视频。download_videos 必须直接调用生成函数。
        """
        generated_item = material.MaterialInfo()
        generated_item.provider = "wavespeed"
        generated_item.url = "https://cdn.example.com/out.mp4?sig=abc"
        generated_item.duration = 5
        generated_item.source_info = {
            "provider": "wavespeed",
            "search_term": "sunrise",
            "asset_id": "pred-123",
        }

        with (
            patch(
                "app.services.material.generate_videos_wavespeed",
                return_value=[generated_item],
            ) as generate,
            patch("app.services.material._search_videos_with_cache") as cached_search,
            patch(
                "app.services.material.save_video",
                return_value="/tmp/wavespeed-saved.mp4",
            ) as save,
        ):
            result = material.download_videos(
                task_id="test-wavespeed",
                search_terms=["sunrise"],
                source="wavespeed",
                audio_duration=5,
                max_clip_duration=5,
            )

        self.assertEqual(generate.call_count, 1)
        cached_search.assert_not_called()
        save_url = save.call_args.kwargs.get("video_url") or save.call_args.args[0]
        self.assertEqual(save_url, "https://cdn.example.com/out.mp4?sig=abc")
        self.assertEqual(result, ["/tmp/wavespeed-saved.mp4"])

    def test_generate_wavespeed_clamps_duration_to_model_minimum(self):
        """
        WebUI 默认片段时长 3 秒,而默认模型只接受 4-15 秒;直接透传会被 API
        拒绝。请求必须收敛到模型下限,多出的时长由现有剪辑流程按片段时长裁掉。
        """
        submit_response = self._json_response({"code": 200, "data": {"id": "pred-c1"}})
        poll_response = self._json_response(
            {
                "code": 200,
                "data": {
                    "id": "pred-c1",
                    "status": "completed",
                    "outputs": ["https://cdn.example.com/c1.mp4"],
                },
            }
        )

        with (
            patch(
                "app.services.material.requests.post", return_value=submit_response
            ) as post,
            patch("app.services.material.requests.get", return_value=poll_response),
        ):
            results = material.generate_videos_wavespeed("sunrise", minimum_duration=3)

        self.assertEqual(post.call_args.kwargs["json"]["duration"], 4)
        # MaterialInfo 记录实际生成时长,时长核算和剪辑按真实素材长度进行
        self.assertEqual(results[0].duration, 4)

    def test_generate_wavespeed_clamps_duration_to_model_maximum(self):
        """超过模型上限的请求收敛到上限,不能提交必然失败的远端请求。"""
        submit_response = self._json_response({"code": 200, "data": {"id": "pred-c2"}})
        poll_response = self._json_response(
            {
                "code": 200,
                "data": {
                    "id": "pred-c2",
                    "status": "completed",
                    "outputs": ["https://cdn.example.com/c2.mp4"],
                },
            }
        )

        with (
            patch(
                "app.services.material.requests.post", return_value=submit_response
            ) as post,
            patch("app.services.material.requests.get", return_value=poll_response),
        ):
            results = material.generate_videos_wavespeed("sunrise", minimum_duration=20)

        self.assertEqual(post.call_args.kwargs["json"]["duration"], 15)
        self.assertEqual(results[0].duration, 15)

    def test_generate_wavespeed_duration_bounds_are_configurable(self):
        """切换到其它模型时,用户可以在配置中同步调整支持的时长区间。"""
        config.app["wavespeed_min_duration"] = 2
        config.app["wavespeed_max_duration"] = 8
        submit_response = self._json_response({"code": 200, "data": {"id": "pred-c3"}})
        poll_response = self._json_response(
            {
                "code": 200,
                "data": {
                    "id": "pred-c3",
                    "status": "completed",
                    "outputs": ["https://cdn.example.com/c3.mp4"],
                },
            }
        )

        with (
            patch(
                "app.services.material.requests.post", return_value=submit_response
            ) as post,
            patch("app.services.material.requests.get", return_value=poll_response),
        ):
            material.generate_videos_wavespeed("sunrise", minimum_duration=3)

        self.assertEqual(post.call_args.kwargs["json"]["duration"], 3)

    @staticmethod
    def _generated_item(term, url, duration=5):
        item = material.MaterialInfo()
        item.provider = "wavespeed"
        item.url = url
        item.duration = duration
        item.source_info = {
            "provider": "wavespeed",
            "search_term": term,
            "asset_id": f"pred-{term}",
        }
        return item

    def test_download_videos_wavespeed_generates_on_demand_and_stops(self):
        """
        生成按条计费,不能先为全部关键词生成再挑选。素材必须逐段按需生成,
        累计有效时长(按片段时长封顶)超过所需配音时长后,后续关键词不再
        触发任何生成请求。
        """
        generated = {
            "term-1": [self._generated_item("term-1", "https://cdn.example.com/1.mp4")],
            "term-2": [self._generated_item("term-2", "https://cdn.example.com/2.mp4")],
            "term-3": [self._generated_item("term-3", "https://cdn.example.com/3.mp4")],
        }

        def fake_generate(search_term, minimum_duration, video_aspect):
            return generated[search_term]

        with (
            patch(
                "app.services.material.generate_videos_wavespeed",
                side_effect=fake_generate,
            ) as generate,
            patch(
                "app.services.material.save_video",
                side_effect=lambda video_url, save_dir="": f"/tmp/{video_url.rsplit('/', 1)[-1]}",
            ),
        ):
            result = material.download_videos(
                task_id="test-wavespeed-lazy",
                search_terms=["term-1", "term-2", "term-3"],
                source="wavespeed",
                audio_duration=8,
                max_clip_duration=5,
            )

        # 5s + 5s > 8s,第三个关键词不能再产生付费生成请求
        self.assertEqual(generate.call_count, 2)
        self.assertEqual(
            [call.kwargs["search_term"] for call in generate.call_args_list],
            ["term-1", "term-2"],
        )
        self.assertEqual(result, ["/tmp/1.mp4", "/tmp/2.mp4"])

    def test_download_videos_wavespeed_stops_when_duration_exactly_covered(self):
        """
        边界回归:配音 10 秒、每段 5 秒时,累计恰好等于所需时长即已够用,
        第 3 个关键词不能再触发付费生成请求(停止判断必须是 >= 而不是 >)。
        """
        generated = {
            "term-1": [self._generated_item("term-1", "https://cdn.example.com/1.mp4")],
            "term-2": [self._generated_item("term-2", "https://cdn.example.com/2.mp4")],
            "term-3": [self._generated_item("term-3", "https://cdn.example.com/3.mp4")],
        }

        def fake_generate(search_term, minimum_duration, video_aspect):
            return generated[search_term]

        with (
            patch(
                "app.services.material.generate_videos_wavespeed",
                side_effect=fake_generate,
            ) as generate,
            patch(
                "app.services.material.save_video",
                side_effect=lambda video_url, save_dir="": f"/tmp/{video_url.rsplit('/', 1)[-1]}",
            ),
        ):
            result = material.download_videos(
                task_id="test-wavespeed-exact",
                search_terms=["term-1", "term-2", "term-3"],
                source="wavespeed",
                audio_duration=10,
                max_clip_duration=5,
            )

        # 5s + 5s == 10s,恰好覆盖,第 3 段绝不能生成
        self.assertEqual(generate.call_count, 2)
        self.assertEqual(result, ["/tmp/1.mp4", "/tmp/2.mp4"])

    def test_download_videos_wavespeed_skips_failed_segment_and_continues(self):
        """单个片段生成失败(空结果)时跳过该关键词,继续为后续片段生成。"""
        generated = {
            "term-1": [],
            "term-2": [self._generated_item("term-2", "https://cdn.example.com/2.mp4")],
        }

        def fake_generate(search_term, minimum_duration, video_aspect):
            return generated[search_term]

        with (
            patch(
                "app.services.material.generate_videos_wavespeed",
                side_effect=fake_generate,
            ) as generate,
            patch(
                "app.services.material.save_video",
                return_value="/tmp/wavespeed-2.mp4",
            ),
        ):
            result = material.download_videos(
                task_id="test-wavespeed-skip",
                search_terms=["term-1", "term-2"],
                source="wavespeed",
                audio_duration=4,
                max_clip_duration=5,
            )

        self.assertEqual(generate.call_count, 2)
        self.assertEqual(result, ["/tmp/wavespeed-2.mp4"])


class TestFetchCanvaImages(unittest.TestCase):
    """fetch_canva_images() — the Canva video_source's material fetcher. Mocks
    material.canva_service directly (its own interface, not requests) since canva.py's HTTP
    behavior is already covered by its own tests."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp(prefix="mpt-canva-materials-")
        self.addCleanup(
            lambda: __import__("shutil").rmtree(self.temp_dir, ignore_errors=True)
        )

    def _image_item(self, asset_id, name="Photo"):
        return {
            "type": "image",
            "image": {
                "id": asset_id,
                "name": name,
                "thumbnail": {"url": f"https://canva.example/thumb/{asset_id}"},
            },
        }

    def test_raises_when_not_connected(self):
        with patch.object(material.canva_service, "is_connected", return_value=False):
            with self.assertRaises(material.canva_service.CanvaNotConnectedError):
                material.fetch_canva_images("task-1", count=3)

    def test_downloads_up_to_count_images_and_saves_them_locally(self):
        with (
            patch.object(material.canva_service, "is_connected", return_value=True),
            patch.object(material.utils, "storage_dir", return_value=self.temp_dir),
            patch.object(
                material.canva_service,
                "list_folder_items",
                return_value={
                    "items": [self._image_item("a1"), self._image_item("a2"), self._image_item("a3")],
                },
            ),
            patch.object(
                material.canva_service,
                "export_asset_full_resolution",
                return_value=b"fake-bytes",
            ) as export,
        ):
            result = material.fetch_canva_images("task-1", count=2)

        # count 起限流作用：即使一次列表返回了 3 张图片，也只下载并保存前 2 张。
        self.assertEqual(len(result), 2)
        self.assertEqual(export.call_count, 2)
        for material_info in result:
            self.assertEqual(material_info.provider, "canva")
            self.assertTrue(os.path.isfile(os.path.join(self.temp_dir, material_info.url)))

    def test_skips_images_named_as_logos(self):
        """canva.md: no deliberate logo placement in generated video content — a logo sitting
        in the source material folder must not get pulled in as ordinary B-roll."""
        with (
            patch.object(material.canva_service, "is_connected", return_value=True),
            patch.object(material.utils, "storage_dir", return_value=self.temp_dir),
            patch.object(
                material.canva_service,
                "list_folder_items",
                return_value={
                    "items": [
                        self._image_item("logo1", name="Hospital Logo"),
                        self._image_item("good1", name="Waiting Room"),
                    ],
                },
            ),
            patch.object(
                material.canva_service,
                "export_asset_full_resolution",
                return_value=b"fake-bytes",
            ) as export,
        ):
            result = material.fetch_canva_images("task-1", count=5)

        self.assertEqual(len(result), 1)
        self.assertEqual(result[0].source_info["asset_id"], "good1")
        export.assert_called_once_with("good1", 1080, 1920)

    def test_skips_images_that_fail_to_export_without_raising(self):
        def _export_full_resolution(asset_id, width, height):
            if asset_id == "bad1":
                raise material.canva_service.CanvaError("boom")
            return b"fake-bytes"

        with (
            patch.object(material.canva_service, "is_connected", return_value=True),
            patch.object(material.utils, "storage_dir", return_value=self.temp_dir),
            patch.object(
                material.canva_service,
                "list_folder_items",
                return_value={
                    "items": [self._image_item("bad1"), self._image_item("good1")],
                },
            ),
            patch.object(
                material.canva_service,
                "export_asset_full_resolution",
                side_effect=_export_full_resolution,
            ),
        ):
            result = material.fetch_canva_images("task-1", count=5)

        self.assertEqual(len(result), 1)
        self.assertEqual(result[0].source_info["asset_id"], "good1")

    def test_follows_continuation_token_until_count_is_met(self):
        pages = [
            {"items": [self._image_item("a1")], "continuation": "page-2"},
            {"items": [self._image_item("a2")]},
        ]

        with (
            patch.object(material.canva_service, "is_connected", return_value=True),
            patch.object(material.utils, "storage_dir", return_value=self.temp_dir),
            patch.object(
                material.canva_service, "list_folder_items", side_effect=pages
            ) as list_items,
            patch.object(
                material.canva_service,
                "export_asset_full_resolution",
                return_value=b"fake-bytes",
            ),
        ):
            result = material.fetch_canva_images("task-1", count=2)

        self.assertEqual(len(result), 2)
        self.assertEqual(list_items.call_count, 2)
        self.assertEqual(list_items.call_args_list[1].kwargs["continuation"], "page-2")

    def test_exports_at_the_requested_video_aspect_resolution(self):
        with (
            patch.object(material.canva_service, "is_connected", return_value=True),
            patch.object(material.utils, "storage_dir", return_value=self.temp_dir),
            patch.object(
                material.canva_service,
                "list_folder_items",
                return_value={"items": [self._image_item("a1")]},
            ),
            patch.object(
                material.canva_service,
                "export_asset_full_resolution",
                return_value=b"fake-bytes",
            ) as export,
        ):
            material.fetch_canva_images(
                "task-1", count=1, video_aspect=material.VideoAspect.landscape
            )

        export.assert_called_once_with("a1", 1920, 1080)


class TestClipScoring(unittest.TestCase):
    """Composite clip_score — video-quality roadmap Release 4, Phase 15."""

    def _item_with(self, *, creator_id=None, preview_image=None):
        item = material.MaterialInfo(
            provider="pexels", url="https://v.example/x.mp4", duration=5
        )
        source = {}
        if creator_id:
            source["creator"] = {"id": creator_id}
        if preview_image:
            source["preview_image"] = preview_image
        item.source_info = source
        return item

    def _jpeg_response(self, image_array):
        image = Image.fromarray(image_array.astype("uint8"))
        buf = io.BytesIO()
        image.save(buf, format="JPEG")
        response = SimpleNamespace(content=buf.getvalue())
        response.raise_for_status = lambda: None
        return response

    # ---------------- _fetch_preview_image_frame ----------------

    def test_fetch_preview_image_frame_returns_none_for_empty_url(self):
        self.assertIsNone(material._fetch_preview_image_frame(None))
        self.assertIsNone(material._fetch_preview_image_frame(""))

    def test_fetch_preview_image_frame_decodes_image(self):
        image_array = np.full((10, 10, 3), 128, dtype=np.uint8)
        with patch.object(
            material.requests, "get", return_value=self._jpeg_response(image_array)
        ):
            frame = material._fetch_preview_image_frame("https://example.com/preview.jpg")
        self.assertIsNotNone(frame)
        self.assertEqual(frame.shape[-1], 3)

    def test_fetch_preview_image_frame_returns_none_on_network_error(self):
        with patch.object(
            material.requests, "get", side_effect=RuntimeError("network down")
        ):
            frame = material._fetch_preview_image_frame("https://example.com/preview.jpg")
        self.assertIsNone(frame)

    # ---------------- _compute_video_representative_signature ----------------

    def test_compute_video_representative_signature_returns_none_on_failure(self):
        result = material._compute_video_representative_signature("/nonexistent/file.mp4")
        self.assertIsNone(result)

    # ---------------- _score_semantic_relevance ----------------

    def test_score_semantic_relevance_zero_when_disabled(self):
        with patch.object(twelvelabs, "is_score_clips_enabled", return_value=False):
            result = material._score_semantic_relevance(
                "a mother in a kitchen", np.zeros((4, 4, 3), dtype=np.uint8)
            )
        self.assertEqual(result, 0.0)

    def test_score_semantic_relevance_returns_value_when_enabled(self):
        with (
            patch.object(twelvelabs, "is_score_clips_enabled", return_value=True),
            patch.object(twelvelabs, "score_relevance", return_value=0.42),
        ):
            result = material._score_semantic_relevance(
                "a mother in a kitchen", np.zeros((4, 4, 3), dtype=np.uint8)
            )
        self.assertEqual(result, 0.42)

    def test_score_semantic_relevance_zero_on_failure(self):
        with (
            patch.object(twelvelabs, "is_score_clips_enabled", return_value=True),
            patch.object(
                twelvelabs, "score_relevance", side_effect=RuntimeError("boom")
            ),
        ):
            result = material._score_semantic_relevance(
                "text", np.zeros((4, 4, 3), dtype=np.uint8)
            )
        self.assertEqual(result, 0.0)

    # ---------------- _clip_score_components ----------------

    def test_clip_score_zero_when_no_preview_and_no_context(self):
        item = self._item_with()
        score = material._clip_score_components(
            item, relevance_text="", last_accepted=None
        )
        self.assertEqual(score, 0.0)

    def test_clip_score_rewards_creator_match_without_preview(self):
        item = self._item_with(creator_id="creator-1")
        score = material._clip_score_components(
            item,
            relevance_text="",
            last_accepted={"creator_id": "creator-1", "mean_rgb": None, "hash": None},
        )
        self.assertEqual(score, 1.0)

    def test_clip_score_no_reward_for_different_creator(self):
        item = self._item_with(creator_id="creator-2")
        score = material._clip_score_components(
            item,
            relevance_text="",
            last_accepted={"creator_id": "creator-1", "mean_rgb": None, "hash": None},
        )
        self.assertEqual(score, 0.0)

    def test_clip_score_rewards_color_continuity(self):
        item = self._item_with(preview_image="https://example.com/p.jpg")
        frame = np.full((10, 10, 3), 100, dtype=np.uint8)
        with patch.object(material, "_fetch_preview_image_frame", return_value=frame):
            score_close = material._clip_score_components(
                item,
                relevance_text="",
                last_accepted={
                    "creator_id": None, "mean_rgb": (100.0, 100.0, 100.0), "hash": None,
                },
            )
            score_far = material._clip_score_components(
                item,
                relevance_text="",
                last_accepted={
                    "creator_id": None, "mean_rgb": (255.0, 0.0, 0.0), "hash": None,
                },
            )
        self.assertAlmostEqual(score_close, 1.0)
        self.assertGreater(score_close, score_far)

    def test_clip_score_penalizes_near_duplicate_hash(self):
        item = self._item_with(preview_image="https://example.com/p.jpg")
        frame = np.zeros((10, 10, 3), dtype=np.uint8)
        with (
            patch.object(material, "_fetch_preview_image_frame", return_value=frame),
            patch.object(material.frame_hash, "compute_frame_hash", return_value=0),
        ):
            score = material._clip_score_components(
                item,
                relevance_text="",
                last_accepted={"creator_id": None, "mean_rgb": None, "hash": 0},
            )
        # Identical hash -> hamming distance 0 -> duplicate_penalty = 20/20 = 1.0.
        self.assertEqual(score, -1.0)

    # ---------------- _pop_best_scoring_candidate ----------------

    def test_pop_best_scoring_candidate_returns_none_for_empty_list(self):
        self.assertIsNone(
            material._pop_best_scoring_candidate(
                [], relevance_text="", last_accepted=None
            )
        )

    def test_pop_best_scoring_candidate_picks_highest_score_and_removes_it(self):
        low = self._item_with(creator_id="other")
        high = self._item_with(creator_id="match")
        remaining = [low, high]

        winner = material._pop_best_scoring_candidate(
            remaining,
            relevance_text="",
            last_accepted={"creator_id": "match", "mean_rgb": None, "hash": None},
        )

        self.assertIs(winner, high)
        self.assertEqual(remaining, [low])
        self.assertEqual(winner.source_info["clip_score"], 1.0)

    def test_pop_best_scoring_candidate_ties_keep_earliest(self):
        first = self._item_with()
        second = self._item_with()
        remaining = [first, second]

        winner = material._pop_best_scoring_candidate(
            remaining, relevance_text="", last_accepted=None
        )

        self.assertIs(winner, first)
        self.assertEqual(remaining, [second])

    # ---------------- end-to-end: round-robin actually uses the score ----------------

    def test_download_videos_by_script_order_prefers_matching_creator_over_api_order(self):
        """video-quality roadmap Phase 15: once a clip from one term has been accepted, a later
        round must prefer a same-creator candidate from another term's pool over the next
        candidate in that pool's raw API order."""
        term1_items = [
            material.MaterialInfo(
                provider="pexels", url="https://v.example/nomatch1.mp4", duration=3,
                source_info={"asset_id": "nomatch1", "creator": {"id": "creator-x"}},
            ),
            material.MaterialInfo(
                provider="pexels", url="https://v.example/nomatch2.mp4", duration=3,
                source_info={"asset_id": "nomatch2", "creator": {"id": "creator-y"}},
            ),
            material.MaterialInfo(
                provider="pexels", url="https://v.example/match.mp4", duration=3,
                source_info={"asset_id": "match", "creator": {"id": "creator-shared"}},
            ),
        ]
        term2_items = [
            material.MaterialInfo(
                provider="pexels", url="https://v.example/b1.mp4", duration=3,
                source_info={"asset_id": "b1", "creator": {"id": "creator-shared"}},
            ),
        ]
        search_results = {"term1": term1_items, "term2": term2_items}
        downloaded_urls = []

        def fake_search(search_term, minimum_duration, video_aspect):
            return search_results[search_term]

        def fake_save_video(video_url, save_dir=""):
            downloaded_urls.append(video_url)
            return f"/tmp/{video_url.rsplit('/', 1)[-1]}"

        signatures = {"/tmp/b1.mp4": (0, (0.0, 0.0, 0.0))}

        with (
            patch.dict(config.app, {"material_directory": ""}),
            patch.object(material, "search_videos_pexels", side_effect=fake_search),
            patch.object(material, "save_video", side_effect=fake_save_video),
            patch.object(
                material.material_cache, "load_material_search_cache", return_value=None
            ),
            patch.object(material.material_cache, "save_material_search_cache"),
            patch.object(
                material,
                "_compute_video_representative_signature",
                side_effect=lambda path: signatures.get(path),
            ),
        ):
            material.download_videos(
                task_id="t-creator-match",
                search_terms=["term1", "term2"],
                source="pexels",
                video_concat_mode="sequential",
                match_script_order=True,
                audio_duration=100,
                max_clip_duration=3,
            )

        # Round 1: term1 has no context yet, so the tie-break keeps API order -> nomatch1.
        # term2's only candidate (creator-shared) downloads next and becomes last_accepted.
        # Round 2: term1's remaining pool is [nomatch2, match] — plain leftover-API-order would
        # pick nomatch2 next, but creator_match makes "match" (same creator as last_accepted)
        # score higher, so it's picked instead, ahead of nomatch2.
        self.assertEqual(
            downloaded_urls,
            [
                "https://v.example/nomatch1.mp4",
                "https://v.example/b1.mp4",
                "https://v.example/match.mp4",
                "https://v.example/nomatch2.mp4",
            ],
        )

    def test_download_videos_by_shot_plan_prefers_matching_creator_over_api_order(self):
        """Same Phase 15 wiring as the script-order test above, exercised through
        _download_videos_by_shot_plan's separate code path instead."""
        shot_plan = [
            {
                "id": 1,
                "search_terms": ["scene1"],
                "visual_description": "a mother in a kitchen",
            },
            {"id": 2, "search_terms": ["scene2"], "visual_description": "a doctor"},
        ]
        scene1_items = [
            material.MaterialInfo(
                provider="pexels", url="https://v.example/nomatch1.mp4", duration=3,
                source_info={"asset_id": "nomatch1", "creator": {"id": "creator-x"}},
            ),
            material.MaterialInfo(
                provider="pexels", url="https://v.example/nomatch2.mp4", duration=3,
                source_info={"asset_id": "nomatch2", "creator": {"id": "creator-y"}},
            ),
            material.MaterialInfo(
                provider="pexels", url="https://v.example/match.mp4", duration=3,
                source_info={"asset_id": "match", "creator": {"id": "creator-shared"}},
            ),
        ]
        scene2_items = [
            material.MaterialInfo(
                provider="pexels", url="https://v.example/b1.mp4", duration=3,
                source_info={"asset_id": "b1", "creator": {"id": "creator-shared"}},
            ),
        ]
        search_results = {"scene1": scene1_items, "scene2": scene2_items}
        downloaded_urls = []

        def fake_search(search_term, minimum_duration, video_aspect):
            return search_results[search_term]

        def fake_save_video(video_url, save_dir=""):
            downloaded_urls.append(video_url)
            return f"/tmp/{video_url.rsplit('/', 1)[-1]}"

        signatures = {"/tmp/b1.mp4": (0, (0.0, 0.0, 0.0))}

        with (
            patch.dict(config.app, {"material_directory": ""}),
            patch.object(material, "search_videos_pexels", side_effect=fake_search),
            patch.object(material, "save_video", side_effect=fake_save_video),
            patch.object(
                material.material_cache, "load_material_search_cache", return_value=None
            ),
            patch.object(material.material_cache, "save_material_search_cache"),
            patch.object(
                material,
                "_compute_video_representative_signature",
                side_effect=lambda path: signatures.get(path),
            ),
            patch.object(material.task_artifacts, "patch_script_data", return_value=True),
        ):
            material.download_videos(
                task_id="t-shot-plan-creator-match",
                search_terms=[],
                source="pexels",
                audio_duration=100,
                max_clip_duration=3,
                shot_plan=shot_plan,
            )

        self.assertEqual(
            downloaded_urls,
            [
                "https://v.example/nomatch1.mp4",
                "https://v.example/b1.mp4",
                "https://v.example/match.mp4",
                "https://v.example/nomatch2.mp4",
            ],
        )


if __name__ == "__main__":
    unittest.main()
