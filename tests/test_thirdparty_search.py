"""B站/小红书前缀语音搜索命令解析测试。"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.commands.thirdparty_search import (  # noqa: E402
    MAX_KEYWORD_LEN,
    parse_back_command,
    parse_control_command,
    parse_search_command,
)


class ParseSearchCommandTest(unittest.TestCase):
    def test_prefix_form_bili(self):
        self.assertEqual(("b站", "天气"), parse_search_command("搜B站天气"))
        self.assertEqual(("b站", "天气"), parse_search_command("搜索B站天气"))
        self.assertEqual(("b站", "天气"), parse_search_command("找B站天气"))

    def test_postfix_form_bili(self):
        self.assertEqual(("b站", "天气"), parse_search_command("B站搜天气"))
        self.assertEqual(("b站", "天气"), parse_search_command("B站搜索天气"))
        self.assertEqual(("b站", "天气"), parse_search_command("哔哩哔哩找天气"))

    def test_asr_noise_aliases_for_bili(self):
        self.assertEqual(("b站", "launch"), parse_control_command("哔哩哔哩启动"))
        self.assertEqual(("b站", "launch"), parse_control_command("BB站启动"))
        self.assertEqual(("b站", "close"), parse_control_command("第一站退出"))
        self.assertEqual(("b站", "天气"), parse_search_command("搜索哔哩哔哩天气"))

    def test_xhs_and_aliases(self):
        self.assertEqual(("小红书", "美食"), parse_search_command("搜索小红书美食"))
        self.assertEqual(("小红书", "美食"), parse_search_command("小红书找美食"))
        self.assertEqual(("b站", "天气"), parse_search_command("搜索bilibili天气"))
        self.assertEqual(("b站", "天气"), parse_search_command("找哔哩哔哩天气"))
        self.assertEqual(("小红书", "美食"), parse_search_command("xhs找美食"))

    def test_punctuation_and_case_noise(self):
        self.assertEqual(("b站", "天气"), parse_search_command("搜索B站，天气。"))
        self.assertEqual(("b站", "天气"), parse_search_command("找b站 天气"))

    def test_reject_no_verb(self):
        self.assertIsNone(parse_search_command("B站天气"))
        self.assertIsNone(parse_search_command("小红书美食"))

    def test_reject_empty_keyword(self):
        self.assertIsNone(parse_search_command("搜索B站"))
        self.assertIsNone(parse_search_command("B站搜索"))

    def test_reject_overlong_keyword(self):
        self.assertIsNone(parse_search_command("搜索B站" + "天" * (MAX_KEYWORD_LEN + 1)))

    def test_reject_embedded_app_name(self):
        self.assertIsNone(parse_search_command("搜索B站小红书搜天气"))

    def test_reject_other_commands(self):
        self.assertIsNone(parse_search_command("今天天气怎么样"))
        self.assertIsNone(parse_search_command("播放任素汐的歌"))
        self.assertIsNone(parse_search_command("打开相册"))


class ParseControlCommandTest(unittest.TestCase):
    def test_launch_and_close(self):
        self.assertEqual(("b站", "launch"), parse_control_command("打开B站"))
        self.assertEqual(("小红书", "launch"), parse_control_command("启动小红书"))
        self.assertEqual(("b站", "close"), parse_control_command("关闭B站"))
        self.assertEqual(("b站", "close"), parse_control_command("退出B站"))

    def test_media_keys(self):
        self.assertEqual(("b站", "play_pause"), parse_control_command("B站暂停"))
        self.assertEqual(("b站", "play_pause"), parse_control_command("B站继续播放"))
        self.assertEqual(("b站", "next"), parse_control_command("B站下一个"))
        self.assertEqual(("b站", "prev"), parse_control_command("B站上一个"))
        self.assertEqual(("小红书", "play_pause"), parse_control_command("小红书暂停"))

    def test_favorites_and_following(self):
        self.assertEqual(("b站", "favorites"), parse_control_command("打开B站收藏"))
        self.assertEqual(("b站", "favorites"), parse_control_command("B站收藏夹"))
        self.assertEqual(("b站", "following"), parse_control_command("B站关注列表"))
        self.assertEqual(("小红书", "favorites"), parse_control_command("小红书收藏"))

    def test_filler_and_noise(self):
        self.assertEqual(("b站", "launch"), parse_control_command("请帮我打开B站"))
        self.assertEqual(("b站", "play_pause"), parse_control_command("B站，暂停一下"))

    def test_search_not_treated_as_control(self):
        self.assertIsNone(parse_control_command("搜B站天气"))
        self.assertIsNone(parse_control_command("B站搜天气"))
        self.assertIsNone(parse_control_command("今天天气怎么样"))


class ParseBackCommandTest(unittest.TestCase):
    def test_plain_back(self):
        self.assertTrue(parse_back_command("返回"))
        self.assertTrue(parse_back_command("返回一下"))
        self.assertTrue(parse_back_command("后退"))

    def test_app_prefixed_back_goes_to_control_parser(self):
        self.assertFalse(parse_back_command("哔哩哔哩返回"))
        self.assertEqual(("b站", "back"), parse_control_command("哔哩哔哩返回"))
        self.assertEqual(("小红书", "back"), parse_control_command("小红书返回"))

    def test_other_text_rejected(self):
        self.assertFalse(parse_back_command("返回天气"))
        self.assertFalse(parse_back_command("打开相册"))


if __name__ == "__main__":
    unittest.main()
