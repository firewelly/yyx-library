#!/usr/bin/env python3
"""在 Flutter Web 壳（index.html）注入常驻「隐私政策」页脚入口。

背景（2026-12-02 绿联二轮安全测试·中危-3 未通过）：
  一轮修复只在服务端 /consent 同意页与登录页放了 /privacy 链接，
  测试方登录后进入主界面判定「应用内没有易于访问隐私政策的途径」。
  Flutter 页面由 main.dart.js 渲染，改 UI 需重编 Flutter 工程；采用与
  NasOC 相同的做法——在 HTML 壳底部注入常驻链接，任何 Flutter 路由
  （登录/书架/阅读器）下都可见、可点击，新窗口打开 /privacy 全文。

幂等：已注入（含 privacy-footer-guard 标记）则跳过。
用法：python3 patch_web_privacy_footer.py <web_dir|index.html>
"""
import sys
from pathlib import Path

MARKER = "privacy-footer-guard"

FOOTER = """
<!-- privacy-footer-guard：应用内常驻隐私政策入口（绿联安全测试 中危-3 要求）。
     固定在视口右下角，任何 Flutter 路由下可见；/privacy 由 novel_server 渲染全文。 -->
<div id="privacy-footer-guard" style="position:fixed;right:84px;bottom:12px;z-index:2147483647;font:12px/1.6 -apple-system,'Segoe UI','PingFang SC','Microsoft YaHei',sans-serif;">
  <a href="/privacy" target="_blank" rel="noopener"
     style="display:inline-block;padding:5px 14px;border-radius:999px;background:rgba(17,24,39,.62);color:#fff;text-decoration:none;opacity:.9;box-shadow:0 1px 4px rgba(0,0,0,.25);">隐私政策 / Privacy Policy</a>
</div>
"""


def patch(index_html: Path) -> bool:
    html = index_html.read_text(encoding="utf-8")
    if MARKER in html:
        print(f"already patched: {index_html}")
        return False
    if "</body>" not in html:
        raise SystemExit(f"no </body> in {index_html}")
    html = html.replace("</body>", FOOTER + "\n</body>", 1)
    index_html.write_text(html, encoding="utf-8")
    print(f"patched: {index_html}")
    return True


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    target = Path(sys.argv[1])
    index_html = target / "index.html" if target.is_dir() else target
    if not index_html.is_file():
        raise SystemExit(f"not found: {index_html}")
    patch(index_html)


if __name__ == "__main__":
    main()
