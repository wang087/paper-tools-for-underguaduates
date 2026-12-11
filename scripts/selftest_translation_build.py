# -*- coding: utf-8 -*-
"""translation_build.py 的可靠性与兼容性自检。

覆盖：正常构建、缺图、内容/结构异常、坏 JSON、MIME 注入、标题级别非法。
只校验本模块自身的产物与退出码，不依赖网络与浏览器。
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).with_name("translation_build.py")

CONTENT = {
    "meta": {"title_zh": "测试标题", "title_en": "Test <Title> & Co",
             "authors_zh": "甲, 乙", "affiliation": "某大学",
             "journal": "J. Test", "year": 2024, "vol": "1", "issue": "2",
             "pages": "3-4", "doi": "10.1/test", "oa_note": "（开放获取）"},
    "abstract_zh": "摘要 <b>不是标签</b>",
    "sections": [
        {"level": 2, "title": "1 引言",
         "blocks": [{"t": "p", "v": "段落 & <script>alert(1)</script>"},
                    {"t": "fig", "ref": "#1", "v": "图注 <i>斜体</i>"},
                    {"t": "note", "v": "译者注：示例"}]},
        {"level": "3", "title": "2 方法",
         "blocks": [{"t": "h3", "v": "2.1 小节"}]},
    ],
    "refs_note": "参考文献略",
}
FIGS = [{"page": 1, "label": "Figure 1", "mime": "image/png", "b64": "iVBORw0KGgo="}]


def run(tmp: Path, content, figs, out_name="out.html"):
    cpath = tmp / "content.json"
    fpath = tmp / "figs.json"
    opath = tmp / out_name
    cpath.write_text(json.dumps(content, ensure_ascii=False), encoding="utf-8")
    if figs is not None:
        fpath.write_text(json.dumps(figs, ensure_ascii=False), encoding="utf-8")
    proc = subprocess.run([sys.executable, str(SCRIPT), str(cpath), str(fpath), str(opath)],
                          text=True, encoding="utf-8", capture_output=True)
    html = opath.read_text(encoding="utf-8") if opath.exists() else ""
    return proc, html


class TranslationBuildTests(unittest.TestCase):
    def test_happy_path_escapes_and_embeds_figure(self):
        with tempfile.TemporaryDirectory() as root:
            proc, html = run(Path(root), CONTENT, FIGS)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("测试标题", html)
            self.assertIn("Test &lt;Title&gt; &amp; Co", html)          # 标题转义
            self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html)  # 正文转义
            self.assertNotIn("<script>alert(1)</script>", html)
            self.assertIn("data:image/png;base64,iVBORw0KGgo=", html)
            self.assertIn("图注 &lt;i&gt;斜体&lt;/i&gt;", html)
            self.assertIn("<h3>2 方法</h3>", html)                     # 字符串级别被接受
            self.assertIn("嵌入图 1/1", proc.stdout)

    def test_missing_figures_file_is_not_fatal(self):
        with tempfile.TemporaryDirectory() as root:
            proc, html = run(Path(root), CONTENT, None)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("嵌入图 0/0", proc.stdout)
            self.assertIn("图注", html)                                # 无图也保留图注

    def test_non_object_content_exits_2_with_message(self):
        with tempfile.TemporaryDirectory() as root:
            proc, _ = run(Path(root), [1, 2, 3], FIGS)
            self.assertEqual(proc.returncode, 2)
            self.assertIn("顶层必须是对象", proc.stdout)
            self.assertNotIn("Traceback", proc.stdout + proc.stderr)

    def test_broken_json_exits_2_with_message(self):
        with tempfile.TemporaryDirectory() as root:
            tmp = Path(root)
            (tmp / "c.json").write_text("{oops", encoding="utf-8")
            (tmp / "f.json").write_text("[]", encoding="utf-8")
            proc = subprocess.run([sys.executable, str(SCRIPT), str(tmp / "c.json"),
                                   str(tmp / "f.json"), str(tmp / "o.html")],
                                  text=True, encoding="utf-8", capture_output=True)
            self.assertEqual(proc.returncode, 2)
            self.assertIn("JSON 解析失败", proc.stdout)
            self.assertNotIn("Traceback", proc.stdout + proc.stderr)

    def test_sections_not_a_list_warns_but_succeeds(self):
        with tempfile.TemporaryDirectory() as root:
            bad = dict(CONTENT, sections={"1": "不是数组"})
            proc, html = run(Path(root), bad, FIGS)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("sections 应为数组", proc.stdout)
            self.assertIn("测试标题", html)

    def test_figure_without_b64_is_skipped(self):
        with tempfile.TemporaryDirectory() as root:
            proc, html = run(Path(root), CONTENT,
                             [{"page": 1, "label": "Figure 1", "mime": "image/png"}])
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("缺少 base64", proc.stdout)
            self.assertNotIn("base64,", html)
            self.assertIn("图注", html)                                # 退化保留图注

    def test_mime_is_sanitized(self):
        with tempfile.TemporaryDirectory() as root:
            evil = [{"page": 1, "label": "Figure 1",
                     "mime": "image/png' onerror='alert(1)",
                     "b64": "AAAA"}]
            proc, html = run(Path(root), CONTENT, evil)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertNotIn("onerror", html)
            self.assertIn("data:image/jpeg;base64,AAAA", html)

    def test_invalid_level_falls_back_to_h2(self):
        with tempfile.TemporaryDirectory() as root:
            bad = {"meta": {}, "sections": [{"level": 9, "title": "越界级别",
                                             "blocks": [{"t": "p", "v": "x"}]}]}
            proc, html = run(Path(root), bad, [])
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("<h2>越界级别</h2>", html)


if __name__ == "__main__":
    unittest.main()
