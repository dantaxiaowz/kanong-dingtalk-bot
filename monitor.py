#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
51kanong 论坛（羊毛交流）新帖监控 -> 钉钉群机器人推送（含图片和链接）
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import html
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import random
import re
import signal
import sys
import time
import urllib.parse
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import requests

# 确保 Windows 控制台输出 UTF-8 不乱码（pythonw 无控制台时 stdout/stderr 可能为 None）
if sys.stdout is not None and hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
if sys.stderr is not None and hasattr(sys.stderr, "reconfigure"):
    try:
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

BASE_URL = "https://www.51kanong.com/"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

# 需要过滤掉的表情/图标/头像图片 URL 特征
IGNORED_IMAGE_PATTERNS = (
    "/emotion/",
    "/smiley",
    "/smilies/",
    "face_",
    "none.gif",
    "avatar.php",
    "static/image/common/",
    "static/image/filetype/",
    "source/plugin/magmobileapi/static/imgs/",
    "online_member.gif",
    "online_admin.gif",
    "magapp_qrcode",
)

STOP_REQUESTED = False


def _handle_signal(signum: int, _frame: Any) -> None:
    global STOP_REQUESTED
    STOP_REQUESTED = True
    logging.info("收到退出信号 (%s)，将在当前步骤结束后安全退出...", signum)


def _sleep_interruptible(seconds: float) -> None:
    """可响应退出信号的分段休眠。"""
    end = time.monotonic() + max(0.0, float(seconds))
    while not STOP_REQUESTED:
        rem = end - time.monotonic()
        if rem <= 0:
            break
        time.sleep(min(0.5, rem))


class HttpStatusError(RuntimeError):
    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code


@dataclass
class ThreadItem:
    tid: str
    title: str
    url: str
    author: str = ""
    post_time: str = ""
    last_poster: str = ""
    last_post_time: str = ""
    views: str = "0"
    replies: str = "0"
    is_pinned: bool = False
    is_reply_update: bool = False
    body: str = ""
    images: List[str] = field(default_factory=list)


def setup_logging(log_file: Optional[Path] = None, verbose: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    handlers: List[logging.Handler] = []
    if sys.stdout is not None:
        handlers.append(logging.StreamHandler(sys.stdout))
    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(
            RotatingFileHandler(
                log_file,
                maxBytes=5 * 1024 * 1024,
                backupCount=3,
                encoding="utf-8",
            )
        )
    if not handlers:
        handlers.append(logging.NullHandler())
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=handlers,
        force=True,
    )


_INSTANCE_MUTEX_HANDLE: Any = None


def acquire_single_instance_lock(mutex_name: str = "Global\\KanongDingTalkMonitorMutex") -> bool:
    """在 Windows 下通过系统级互斥锁防止同时运行多个监控进程导致重复推送。"""
    global _INSTANCE_MUTEX_HANDLE
    if os.name != "nt":
        return True
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        ERROR_ACCESS_DENIED = 5
        ERROR_ALREADY_EXISTS = 183
        handle = kernel32.CreateMutexW(None, False, mutex_name)
        if not handle and mutex_name.startswith("Global\\"):
            if kernel32.GetLastError() == ERROR_ACCESS_DENIED:
                return False
            handle = kernel32.CreateMutexW(None, False, "Local\\KanongDingTalkMonitorMutex")
        if not handle:
            return True
        last_err = kernel32.GetLastError()
        if last_err == ERROR_ALREADY_EXISTS:
            kernel32.CloseHandle(handle)
            return False
        _INSTANCE_MUTEX_HANDLE = handle
        return True
    except Exception:
        return True


def load_config(config_path: Path) -> Dict[str, Any]:
    if not config_path.exists():
        raise FileNotFoundError(f"配置文件不存在: {config_path}")
    with config_path.open("r", encoding="utf-8") as f:
        return json.load(f)


def decode_html_bytes(raw: bytes, fallback_encoding: Optional[str] = None) -> str:
    candidates = []
    if fallback_encoding:
        candidates.append(fallback_encoding)
    candidates.extend(["utf-8", "gb18030", "gbk"])
    for enc in candidates:
        try:
            return raw.decode(enc)
        except Exception:
            continue
    return raw.decode("utf-8", errors="replace")


def clean_html_text(fragment: str) -> str:
    """将 HTML 片段清理为可读的纯文本，保留合理换行。"""
    text = fragment
    # 移除 script / style 块
    text = re.sub(r"<script\b[^>]*>.*?</script>", "", text, flags=re.I | re.S)
    text = re.sub(r"<style\b[^>]*>.*?</style>", "", text, flags=re.I | re.S)
    # 移除 Discuz 编辑状态与图片上传悬浮提示
    text = re.sub(r'<i\s+class="pstatus"[^>]*>.*?</i>', "", text, flags=re.I | re.S)
    text = re.sub(
        r'<div\s+class="tip[^"]*"[^>]*>.*?</div>\s*</div>',
        "",
        text,
        flags=re.I | re.S,
    )
    text = re.sub(
        r'<div\s+class="tip[^"]*"[^>]*>.*?</div>',
        "",
        text,
        flags=re.I | re.S,
    )
    text = re.sub(r"<ignore_js_op\b[^>]*>.*?</ignore_js_op>", "\n", text, flags=re.I | re.S)
    # 换行标签转为 \n
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"</(?:p|div|li|tr|h[1-6])>", "\n", text, flags=re.I)
    # 去除剩余标签
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    # 清理空白字符
    lines = [re.sub(r"[ \t\r\f\v]+", " ", line).strip() for line in text.splitlines()]
    cleaned_lines = [line for line in lines if line]
    return "\n".join(cleaned_lines)


def is_valid_content_image(img_url: str) -> bool:
    if not img_url:
        return False
    lower = img_url.lower().strip()
    if not (lower.startswith("http://") or lower.startswith("https://")):
        return False
    for pat in IGNORED_IMAGE_PATTERNS:
        if pat in lower:
            return False
    return True


def extract_images_from_html(fragment: str, base_url: str = BASE_URL) -> List[str]:
    """提取 HTML 片段中的有效正文图片 URL，按出现顺序去重。"""
    images: List[str] = []
    seen = set()
    for match in re.finditer(r"<img\b([^>]+)>", fragment, flags=re.I):
        attrs = match.group(1)
        chosen: Optional[str] = None
        for attr in ("zoomfile", "file", "data-original", "src"):
            am = re.search(rf'\b{attr}\s*=\s*"([^"]+)"', attrs, flags=re.I)
            if not am:
                am = re.search(rf"\b{attr}\s*=\s*'([^']+)'", attrs, flags=re.I)
            if am:
                candidate = html.unescape(am.group(1)).strip()
                if candidate and "none.gif" not in candidate.lower():
                    chosen = candidate
                    break
        if not chosen:
            continue
        full_url = urllib.parse.urljoin(base_url, chosen)
        if not is_valid_content_image(full_url):
            continue
        if full_url not in seen:
            seen.add(full_url)
            images.append(full_url)
    return images


def extract_div_by_class(html_text: str, class_name: str) -> str:
    """提取指定 class 的完整 <div>...</div> 内容（支持嵌套 div，避免非贪婪正则提前截断）。"""
    m = re.search(
        rf'<div\b[^>]*\bclass="[^"]*\b{re.escape(class_name)}\b[^"]*"[^>]*>',
        html_text,
        flags=re.I,
    )
    if not m:
        return ""
    start = m.end()
    depth = 1
    for tag in re.finditer(r"<(/?)div\b[^>]*>", html_text[start:], flags=re.I):
        if tag.group(1) == "/":
            depth -= 1
            if depth == 0:
                return html_text[start : start + tag.start()]
        else:
            depth += 1
    return html_text[start:]


class AdaptivePollController:
    """根据近期 429 限流频率自动在快速间隔（如 30s）与稳态间隔（如 45s）之间切换。"""

    def __init__(
        self,
        base_interval: int,
        fallback_interval: int = 0,
        threshold: int = 2,
        window_seconds: int = 1800,
        recover_seconds: int = 7200,
    ):
        self.base_interval = max(10, int(base_interval))
        self.fallback_interval = int(fallback_interval)
        self.enabled = self.fallback_interval > self.base_interval
        self.threshold = max(1, int(threshold))
        self.window_seconds = max(60, int(window_seconds))
        self.recover_seconds = max(300, int(recover_seconds))
        self.current_interval = self.base_interval
        self._episodes: deque[float] = deque()
        self._last_episode_ts: Optional[float] = None

    def record_rate_limit(self, now: Optional[float] = None, dedupe_seconds: float = 60.0) -> None:
        ts = time.monotonic() if now is None else float(now)
        if self._last_episode_ts is None or (ts - self._last_episode_ts) >= dedupe_seconds:
            self._episodes.append(ts)
            self._last_episode_ts = ts

    def evaluate(self, now: Optional[float] = None) -> int:
        if not self.enabled:
            return self.current_interval
        ts = time.monotonic() if now is None else float(now)
        while self._episodes and (ts - self._episodes[0]) > self.window_seconds:
            self._episodes.popleft()

        if self.current_interval < self.fallback_interval and len(self._episodes) >= self.threshold:
            self.current_interval = self.fallback_interval
            logging.warning(
                "检测到 %d 分钟内触发 %d 次 429 限流，自动将刷新间隔从 %d 秒调整为 %d 秒。",
                self.window_seconds // 60,
                len(self._episodes),
                self.base_interval,
                self.current_interval,
            )
        elif (
            self.current_interval > self.base_interval
            and len(self._episodes) == 0
            and self._last_episode_ts is not None
            and (ts - self._last_episode_ts) >= self.recover_seconds
        ):
            self.current_interval = self.base_interval
            logging.info(
                "连续 %d 分钟无 429 限流，自动恢复刷新间隔为 %d 秒。",
                self.recover_seconds // 60,
                self.current_interval,
            )
        return self.current_interval


class KanongScraper:
    def __init__(
        self,
        forum_url: str,
        timeout: int = 15,
        min_request_interval: float = 1.5,
        on_rate_limit: Optional[Callable[[], None]] = None,
    ):
        self.forum_url = forum_url
        self.timeout = timeout
        self.min_request_interval = max(0.0, float(min_request_interval))
        self.on_rate_limit = on_rate_limit
        self._last_request_ts: float = 0.0
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": DEFAULT_USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                "Connection": "keep-alive",
            }
        )

    def _throttle_request(self) -> None:
        if self.min_request_interval <= 0 or self._last_request_ts <= 0:
            return
        elapsed = time.monotonic() - self._last_request_ts
        if elapsed < self.min_request_interval:
            _sleep_interruptible(self.min_request_interval - elapsed)

    @staticmethod
    def _parse_retry_after(header_value: Optional[str]) -> Optional[float]:
        if not header_value:
            return None
        val = header_value.strip()
        try:
            sec = float(val)
            if sec > 0:
                return min(max(sec, 5.0), 60.0)
        except ValueError:
            pass
        return None

    def _build_page_url(self, page: int) -> str:
        if page <= 1:
            return self.forum_url
        parts = urllib.parse.urlsplit(self.forum_url)
        if parts.query or parts.path.endswith(".php"):
            params = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True) if k != "page"]
            params.append(("page", str(page)))
            return urllib.parse.urlunsplit(
                (parts.scheme, parts.netloc, parts.path, urllib.parse.urlencode(params), parts.fragment)
            )
        new_path, count = re.subn(r"-\d+(\.html?)$", f"-{page}\\1", parts.path, count=1, flags=re.I)
        if count:
            return urllib.parse.urlunsplit((parts.scheme, parts.netloc, new_path, parts.query, parts.fragment))
        return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, f"page={page}", parts.fragment))

    def _get_html(self, url: str, retries: int = 3) -> str:
        last_err: Optional[Exception] = None
        last_status: Optional[int] = None
        for attempt in range(1, retries + 1):
            if STOP_REQUESTED:
                raise RuntimeError(f"收到退出信号，中止请求: {url}")
            self._throttle_request()
            try:
                resp = self.session.get(url, timeout=self.timeout)
                self._last_request_ts = time.monotonic()

                if resp.status_code == 404:
                    raise HttpStatusError(404, f"页面不存在 (404): {url}")

                if resp.status_code in (429, 503):
                    if resp.status_code == 429 and self.on_rate_limit is not None:
                        self.on_rate_limit()
                    last_status = resp.status_code
                    last_err = HttpStatusError(
                        resp.status_code,
                        f"{resp.status_code} {resp.reason or 'Rate Limited'} for url: {url}",
                    )
                    if attempt < retries and not STOP_REQUESTED:
                        retry_after = self._parse_retry_after(resp.headers.get("Retry-After"))
                        wait = (
                            retry_after
                            if retry_after is not None
                            else min(60.0, 8.0 * (2 ** (attempt - 1)) + random.uniform(0.5, 3.0))
                        )
                        logging.warning(
                            "请求被限流 (%s/%s, HTTP %d) %s，%.1f秒后退避重试",
                            attempt,
                            retries,
                            resp.status_code,
                            url,
                            wait,
                        )
                        _sleep_interruptible(wait)
                        self._last_request_ts = time.monotonic()
                        continue
                    raise last_err

                resp.raise_for_status()
                return decode_html_bytes(resp.content, resp.encoding)
            except HttpStatusError:
                raise
            except Exception as exc:
                self._last_request_ts = time.monotonic()
                last_err = exc
                if attempt < retries and not STOP_REQUESTED:
                    wait = attempt * 2.0 + random.uniform(0.2, 1.0)
                    logging.warning("请求失败 (%s/%s) %s: %s，%.1f秒后重试", attempt, retries, url, exc, wait)
                    _sleep_interruptible(wait)
        if last_status is not None:
            raise HttpStatusError(last_status, f"请求失败: {url} -> {last_err}")
        raise RuntimeError(f"请求失败: {url} -> {last_err}")

    def fetch_thread_list(self, include_pinned: bool = False, page: int = 1) -> List[ThreadItem]:
        page_url = self._build_page_url(page)
        page_html = self._get_html(page_url)
        return self.parse_forum_list(page_html, include_pinned=include_pinned)

    def fetch_thread_list_pages(
        self,
        include_pinned: bool = False,
        max_pages: int = 1,
        should_continue: Optional[Callable[[List[ThreadItem]], bool]] = None,
    ) -> List[ThreadItem]:
        """按页抓取帖子列表；仅当上一页全为未读新帖且未达上限时继续翻页补抓，并自动按 tid 去重。"""
        pages_limit = max(1, int(max_pages))
        combined: List[ThreadItem] = []
        seen_tids = set()

        for page in range(1, pages_limit + 1):
            if STOP_REQUESTED:
                break
            try:
                page_items = self.fetch_thread_list(include_pinned=include_pinned, page=page)
            except Exception as exc:
                if page == 1:
                    raise
                logging.warning("翻页补抓第 %d 页失败，将先处理已获取的 %d 条帖子: %s", page, len(combined), exc)
                break

            if not page_items:
                break

            added_this_page = 0
            for item in page_items:
                if item.tid not in seen_tids:
                    seen_tids.add(item.tid)
                    combined.append(item)
                    added_this_page += 1

            if page > 1:
                logging.info("翻页补抓第 %d 页成功，新增 %d 条帖子（累计 %d 条）", page, added_this_page, len(combined))

            if added_this_page == 0:
                break
            if page >= pages_limit:
                break
            if should_continue is None or not should_continue(page_items):
                break

        return combined

    @staticmethod
    def parse_forum_list(page_html: str, include_pinned: bool = False) -> List[ThreadItem]:
        items: List[ThreadItem] = []
        pattern = r'<tbody\s+id="((?:normal|stick)thread)_(\d+)"[^>]*>(.*?)</tbody>'
        for kind, tid, content in re.findall(pattern, page_html, flags=re.S):
            is_pinned = kind == "stickthread"
            if is_pinned and not include_pinned:
                continue

            # 标题与链接
            title_m = re.search(
                r'<a[^>]+class="[^"]*\bxst\b[^"]*"[^>]*>(.*?)</a>',
                content,
                flags=re.S,
            )
            if not title_m:
                title_m = re.search(
                    r'<a[^>]+href="[^"]*(?:viewthread|thread-)[^"]*"[^>]*>(.*?)</a>',
                    content,
                    flags=re.S,
                )
            title = clean_html_text(title_m.group(1)) if title_m else f"帖子 {tid}"
            title = re.sub(r"\s+", " ", title).strip()
            url = f"{BASE_URL}forum.php?mod=viewthread&tid={tid}"

            # 作者、发帖时间、最后回复人、最后回复时间、浏览/回复数
            author = ""
            post_time = ""
            last_poster = ""
            last_post_time = ""
            views = "0"
            replies = "0"

            info_m = re.search(
                r'<div\s+class="subject_info[^"]*"[^>]*>(.*?)</div>\s*</th>',
                content,
                flags=re.S,
            )
            if info_m:
                info_html = info_m.group(1)
                author_m = re.search(
                    r'<a[^>]+href="s-uid-\d+\.htm"[^>]*>(.*?)</a>',
                    info_html,
                    flags=re.S,
                )
                if author_m:
                    author = clean_html_text(author_m.group(1))

                # 发帖时间在第一个 pipe 之后、bull 之前
                pt_m = re.search(
                    r'<span\s+class="pipe">\|</span>\s*<span[^>]*>(.*?)</span>\s*<span\s+class="bull">',
                    info_html,
                    flags=re.S,
                )
                if pt_m:
                    post_time = clean_html_text(pt_m.group(1))

                lp_m = re.search(
                    r'<a[^>]+href="s-username-[^"]*"[^>]*>(.*?)</a>',
                    info_html,
                    flags=re.S,
                )
                if lp_m:
                    last_poster = clean_html_text(lp_m.group(1))

                lpt_m = re.search(
                    r'<a[^>]+goto=lastpost#lastpost"[^>]*>(.*?)</a>',
                    info_html,
                    flags=re.S,
                )
                if lpt_m:
                    last_post_time = clean_html_text(lpt_m.group(1))

                views_m = re.search(r'<span\s+class="view"[^>]*>.*?</i>\s*(\d+)', info_html, flags=re.S)
                if views_m:
                    views = views_m.group(1)

                replies_m = re.search(
                    r'<span\s+class="reply"[^>]*>.*?<a[^>]*>(\d+)</a>',
                    info_html,
                    flags=re.S,
                )
                if replies_m:
                    replies = replies_m.group(1)

            items.append(
                ThreadItem(
                    tid=tid,
                    title=title,
                    url=url,
                    author=author,
                    post_time=post_time,
                    last_poster=last_poster,
                    last_post_time=last_post_time,
                    views=views,
                    replies=replies,
                    is_pinned=is_pinned,
                )
            )
        return items

    def enrich_thread_detail(
        self,
        item: ThreadItem,
        max_images: int = 4,
        max_body_chars: int = 300,
    ) -> ThreadItem:
        detail_html = self._get_html(item.url)
        return self.parse_thread_detail(
            item,
            detail_html,
            max_images=max_images,
            max_body_chars=max_body_chars,
        )

    @staticmethod
    def parse_thread_detail(
        item: ThreadItem,
        detail_html: str,
        max_images: int = 4,
        max_body_chars: int = 300,
    ) -> ThreadItem:
        # 完整标题
        subj_m = re.search(r'id="thread_subject"[^>]*>(.*?)</span>', detail_html, flags=re.S)
        if subj_m:
            full_title = re.sub(r"\s+", " ", clean_html_text(subj_m.group(1))).strip()
            if full_title:
                item.title = full_title

        # 定位一楼区域（从第一个 post_ 到下一个 post_ 或 postlistreply）
        first_post_m = re.search(
            r'(<div\s+id="post_\d+"[^>]*>.*?)(?:<div\s+id="post_\d+"|<div\s+id="postlistreply")',
            detail_html,
            flags=re.S,
        )
        first_post_html = first_post_m.group(1) if first_post_m else detail_html

        # 补全作者和发帖时间（若列表页未抓到）
        if not item.author:
            au_m = re.search(
                r'href="home\.php\?mod=space&(?:amp;)?uid=\d+"[^>]*>\s*<span[^>]*>(.*?)</span>',
                first_post_html,
                flags=re.S,
            )
            if au_m:
                item.author = clean_html_text(au_m.group(1))
        if not item.post_time:
            pt_m = re.search(r'<em\s+id="authorposton\d+"[^>]*>(.*?)</em>', first_post_html, flags=re.S)
            if pt_m:
                item.post_time = clean_html_text(pt_m.group(1)).replace("发表于", "").strip()

        # 一楼正文
        pm_m = re.search(
            r'<td\s+class="t_f"\s+id="postmessage_\d+"[^>]*>(.*?)</td>',
            first_post_html,
            flags=re.S,
        )
        images: List[str] = []
        body_text = ""
        if pm_m:
            raw_post = pm_m.group(1)
            # 截断底部“更多帖子推荐”和“来自APP客户端”模块
            raw_post = re.split(
                r'<style\b|<div\s+class="suggestlog"|<div\s+class="mag_viewthread"|<div\s+class="a_pt"',
                raw_post,
                maxsplit=1,
                flags=re.I,
            )[0]
            images.extend(extract_images_from_html(raw_post, base_url=BASE_URL))
            body_text = clean_html_text(raw_post)

        # 附件图区 (<div class="pattl">)，使用嵌套 div 平衡提取避免多图时被提前截断
        pattl_html = extract_div_by_class(first_post_html, "pattl")
        if pattl_html:
            for img in extract_images_from_html(pattl_html, base_url=BASE_URL):
                if img not in images:
                    images.append(img)

        if max_body_chars > 0 and len(body_text) > max_body_chars:
            body_text = body_text[:max_body_chars].rstrip() + "..."

        item.body = body_text
        item.images = images[:max_images] if max_images > 0 else []
        return item


def escape_md_url(url: str) -> str:
    """避免 URL 中的括号和空格截断钉钉 Markdown 图片/链接语法。"""
    return url.replace(" ", "%20").replace("(", "%28").replace(")", "%29")


def escape_md_label(text: str) -> str:
    return text.replace("[", "【").replace("]", "】").replace("\n", " ").strip()


def build_dingtalk_payload(
    item: ThreadItem,
    msg_type: str = "actionCard",
    keyword: str = "",
    at_all: bool = False,
) -> Dict[str, Any]:
    prefix = "[有新回复] " if item.is_reply_update else "[羊毛交流新帖] "
    if keyword and keyword not in prefix and keyword not in item.title:
        prefix = f"[{keyword}] " + prefix

    safe_title = escape_md_label(item.title)
    card_title = f"{prefix}{safe_title}"
    if len(card_title) > 80:
        card_title = card_title[:77] + "..."

    safe_url = escape_md_url(item.url)

    meta_parts: List[str] = []
    if item.author:
        meta_parts.append(f"作者：{item.author}")
    if item.post_time:
        meta_parts.append(f"发帖：{item.post_time}")
    if item.is_reply_update and item.last_post_time:
        reply_info = f"最新回复：{item.last_post_time}"
        if item.last_poster:
            reply_info += f"（{item.last_poster}）"
        meta_parts.append(reply_info)
    meta_parts.append(f"浏览 {item.views} / 回复 {item.replies}")

    lines: List[str] = [
        f"### [{safe_title}]({safe_url})",
        "",
        f"> {' | '.join(meta_parts)}",
    ]

    # 如果正文和标题实质不同，则附加正文内容
    norm_title = re.sub(r"\s+", "", item.title)
    norm_body = re.sub(r"\s+", "", item.body)
    if item.body and norm_body != norm_title:
        lines.append("")
        lines.append(item.body)

    # 附加图片（钉钉 Markdown 与 ActionCard 均原生支持 ![alt](url)）
    for idx, img_url in enumerate(item.images, start=1):
        lines.append("")
        lines.append(f"![图片{idx}]({escape_md_url(img_url)})")

    # actionCard 不支持 @所有人；若开启 at_all 自动切为 markdown
    effective_type = "markdown" if (at_all or msg_type.lower() == "markdown") else "actionCard"

    if keyword and keyword not in "\n".join(lines):
        lines.append("")
        lines.append(f"标签：{keyword}")

    # actionCard 底部已有 singleTitle「查看原帖」按钮，仅在 markdown 模式下附加正文末尾链接
    if effective_type == "markdown":
        lines.append("")
        lines.append(f"[点击查看原帖]({safe_url})")

    md_text = "\n".join(lines)

    if effective_type == "markdown":
        return {
            "msgtype": "markdown",
            "markdown": {
                "title": card_title,
                "text": md_text,
            },
            "at": {
                "isAtAll": bool(at_all),
            },
        }

    return {
        "msgtype": "actionCard",
        "actionCard": {
            "title": card_title,
            "text": md_text,
            "btnOrientation": "0",
            "singleTitle": "查看原帖",
            "singleURL": item.url,
        },
    }


class DingTalkNotifier:
    MAX_PER_MINUTE = 18  # 钉钉自定义机器人上限为 20 条/分钟，预留安全余量

    def __init__(
        self,
        webhook: str,
        secret: str = "",
        keyword: str = "",
        msg_type: str = "actionCard",
        at_all: bool = False,
        send_delay_seconds: float = 3.5,
        timeout: int = 15,
    ):
        self.webhook = webhook.strip()
        self.secret = secret.strip()
        self.keyword = keyword.strip()
        self.msg_type = msg_type
        self.at_all = at_all
        self.send_delay_seconds = max(0.0, float(send_delay_seconds))
        self.timeout = timeout
        self._sent_timestamps: deque[float] = deque()
        self.session = requests.Session()
        self.last_error_should_stop_cycle: bool = False

    def build_signed_url(self, timestamp_ms: Optional[int] = None) -> str:
        if not self.secret:
            return self.webhook
        ts = str(timestamp_ms if timestamp_ms is not None else int(time.time() * 1000))
        string_to_sign = f"{ts}\n{self.secret}".encode("utf-8")
        hmac_code = hmac.new(self.secret.encode("utf-8"), string_to_sign, digestmod=hashlib.sha256).digest()
        sign = urllib.parse.quote_plus(base64.b64encode(hmac_code))
        sep = "&" if "?" in self.webhook else "?"
        return f"{self.webhook}{sep}timestamp={ts}&sign={sign}"

    def _respect_rate_limit(self) -> None:
        now = time.monotonic()
        while self._sent_timestamps and now - self._sent_timestamps[0] >= 60.0:
            self._sent_timestamps.popleft()

        if len(self._sent_timestamps) >= self.MAX_PER_MINUTE:
            wait = 60.5 - (now - self._sent_timestamps[0])
            if wait > 0:
                logging.info("触发钉钉频控保护（每分钟最多%d条），等待 %.1f 秒...", self.MAX_PER_MINUTE, wait)
                _sleep_interruptible(wait)

        if self._sent_timestamps and self.send_delay_seconds > 0:
            elapsed = time.monotonic() - self._sent_timestamps[-1]
            if elapsed < self.send_delay_seconds:
                _sleep_interruptible(self.send_delay_seconds - elapsed)

    def send_thread(self, item: ThreadItem) -> bool:
        if not self.webhook:
            raise ValueError("钉钉 Webhook 未配置！请在 config.json 中填写 dingtalk.webhook。")

        self.last_error_should_stop_cycle = False
        payload = build_dingtalk_payload(
            item=item,
            msg_type=self.msg_type,
            keyword=self.keyword,
            at_all=self.at_all,
        )
        self._respect_rate_limit()

        data: Optional[Dict[str, Any]] = None
        for attempt in range(1, 3):
            try:
                url = self.build_signed_url()
                resp = self.session.post(url, json=payload, timeout=self.timeout)
                resp.raise_for_status()
                data = resp.json()
                break
            except Exception as exc:
                if attempt < 2 and not STOP_REQUESTED:
                    logging.warning("钉钉推送请求异常 [%s] (%d/2): %s，2秒后重试", item.tid, attempt, exc)
                    _sleep_interruptible(2.0)
                    continue
                logging.error("钉钉推送请求失败 [%s]: %s", item.tid, exc)
                self.last_error_should_stop_cycle = True
                return False

        assert data is not None
        self._sent_timestamps.append(time.monotonic())

        errcode = data.get("errcode", -1)
        if errcode == 0:
            logging.info("已推送到钉钉: [%s] %s（图片 %d 张）", item.tid, item.title[:40], len(item.images))
            return True

        errmsg = data.get("errmsg", "unknown error")
        hint = ""
        if errcode == 310000:
            hint = "（提示：请检查钉钉机器人安全设置中的“加签 Secret”或“自定义关键词”是否与 config.json 一致）"
            self.last_error_should_stop_cycle = True
        elif errcode == 300001:
            hint = "（提示：Webhook access_token 无效或已失效）"
            self.last_error_should_stop_cycle = True
        elif errcode == 130101:
            hint = "（提示：触发钉钉每分钟20条限流）"
            self.last_error_should_stop_cycle = True
        logging.error("钉钉推送失败 [%s]: errcode=%s errmsg=%s %s", item.tid, errcode, errmsg, hint)
        return False


class StateStore:
    MAX_HISTORY = 5000

    def __init__(self, path: Path):
        self.path = path
        self.initialized: bool = False
        self.max_tid: int = 0
        self.seen_tids: Dict[str, str] = {}  # tid -> last_post_time
        self.load()

    def load(self) -> None:
        if not self.path.exists():
            self.initialized = False
            self.max_tid = 0
            self.seen_tids = {}
            return
        try:
            with self.path.open("r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError("state.json 根节点不是 JSON 对象")
            self.initialized = bool(data.get("initialized", True))
            self.max_tid = int(data.get("max_tid", 0))
            raw_seen = data.get("seen_tids", {})
            if not isinstance(raw_seen, dict):
                raise ValueError("state.json 中 seen_tids 不是字典")
            self.seen_tids = {str(k): str(v) for k, v in raw_seen.items()}
        except Exception as exc:
            backup = self.path.with_name(f"{self.path.name}.corrupt.{datetime.now().strftime('%Y%m%d%H%M%S')}")
            try:
                os.replace(self.path, backup)
                logging.error("状态文件 %s 已损坏 (%s)，已备份至 %s 并重置状态。", self.path, exc, backup)
            except Exception:
                logging.error("状态文件 %s 已损坏 (%s)，将以空状态重新初始化。", self.path, exc)
            self.initialized = False
            self.max_tid = 0
            self.seen_tids = {}

    def save(self) -> None:
        # 控制历史体积，仅保留最新的 MAX_HISTORY 条
        if len(self.seen_tids) > self.MAX_HISTORY:
            sorted_keys = sorted(self.seen_tids.keys(), key=lambda x: int(x) if x.isdigit() else 0)
            for old_key in sorted_keys[: len(self.seen_tids) - self.MAX_HISTORY]:
                self.seen_tids.pop(old_key, None)

        payload = {
            "initialized": self.initialized,
            "max_tid": self.max_tid,
            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "seen_tids": self.seen_tids,
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        for attempt in range(3):
            try:
                os.replace(tmp, self.path)
                break
            except PermissionError:
                if attempt == 2:
                    raise
                time.sleep(0.1)

    def mark_seen(self, item: ThreadItem, advance_max_tid: bool = True) -> None:
        self.seen_tids[item.tid] = item.last_post_time or item.post_time
        if advance_max_tid and item.tid.isdigit():
            self.max_tid = max(self.max_tid, int(item.tid))


def matches_filters(
    item: ThreadItem,
    include_keywords: List[str],
    exclude_keywords: List[str],
    only_with_images: bool,
) -> bool:
    if only_with_images and not item.images:
        return False
    combined = f"{item.title}\n{item.body}".lower()
    if include_keywords:
        if not any(kw.lower() in combined for kw in include_keywords if kw):
            return False
    if exclude_keywords:
        if any(kw.lower() in combined for kw in exclude_keywords if kw):
            return False
    return True


def select_candidates(
    threads: List[ThreadItem],
    state: StateStore,
    mode: str,
    initial_send_count: int,
) -> tuple[List[ThreadItem], List[ThreadItem]]:
    """
    返回 (需要推送的候选列表, 仅需标记已读无需推送的列表)。
    列表页默认按最新活跃降序排列，推送列表会反转为从旧到新，确保最新帖子在钉钉群最底部。
    """
    if not state.initialized:
        to_send = threads[: max(0, initial_send_count)]
        to_skip = threads[max(0, initial_send_count) :]
        return list(reversed(to_send)), to_skip

    candidates: List[ThreadItem] = []
    for item in threads:
        tid_int = int(item.tid) if item.tid.isdigit() else 0
        if mode == "new_post_only":
            if tid_int > state.max_tid and item.tid not in state.seen_tids:
                candidates.append(item)
        elif mode == "lastpost_update":
            prev_lpt = state.seen_tids.get(item.tid)
            if prev_lpt is None:
                candidates.append(item)
            elif item.last_post_time and item.last_post_time != prev_lpt:
                item.is_reply_update = True
                candidates.append(item)
        else:  # 默认 new_appear
            if item.tid not in state.seen_tids:
                candidates.append(item)

    if mode == "new_post_only":
        candidates.sort(key=lambda x: int(x.tid) if x.tid.isdigit() else 0)
        return candidates, []

    return list(reversed(candidates)), []


def run_cycle(
    scraper: KanongScraper,
    notifier: Optional[DingTalkNotifier],
    state: StateStore,
    cfg: Dict[str, Any],
    dry_run: bool = False,
    limit: Optional[int] = None,
) -> int:
    mon = cfg.get("monitor", {})
    dt_cfg = cfg.get("dingtalk", {})

    mode = str(mon.get("mode", "new_appear"))
    include_pinned = bool(mon.get("include_pinned", False))
    initial_send_count = int(mon.get("initial_send_count", 3))
    max_images = int(mon.get("max_images_per_post", 4))
    max_body_chars = int(mon.get("max_body_chars", 300))
    only_with_images = bool(mon.get("only_with_images", False))
    include_keywords = list(mon.get("include_keywords", []))
    exclude_keywords = list(mon.get("exclude_keywords", []))
    max_pages = max(1, int(mon.get("max_pages", 3)))

    def _need_next_page(page_items: List[ThreadItem]) -> bool:
        regular = [t for t in page_items if not t.is_pinned]
        if not regular:
            return False
        if mode == "new_post_only":
            return all(
                (int(t.tid) if t.tid.isdigit() else 0) > state.max_tid and t.tid not in state.seen_tids
                for t in regular
            )
        if mode == "lastpost_update":
            return all(
                (t.tid not in state.seen_tids)
                or (bool(t.last_post_time) and t.last_post_time != state.seen_tids.get(t.tid))
                for t in regular
            )
        return all(t.tid not in state.seen_tids for t in regular)

    if dry_run or not state.initialized:
        threads = scraper.fetch_thread_list_pages(include_pinned=include_pinned, max_pages=1)
    else:
        threads = scraper.fetch_thread_list_pages(
            include_pinned=include_pinned,
            max_pages=max_pages,
            should_continue=_need_next_page,
        )

    logging.info("抓取列表成功，共获取 %d 条帖子（置顶=%s）", len(threads), include_pinned)

    # 防止站点维护/反爬返回空页面时误初始化或污染状态
    if not threads:
        logging.warning("本轮未解析到任何帖子（可能遭遇站点维护、反爬拦截或页面结构变更），跳过状态更新。")
        if dry_run:
            return 0
        if not state.initialized:
            raise RuntimeError("首次运行未抓取到任何帖子，拒绝初始化 state.json。")
        return 0

    if dry_run:
        sample = threads[: (max(0, limit) if limit is not None else max(0, initial_send_count))]
        for idx, item in enumerate(sample, start=1):
            scraper.enrich_thread_detail(item, max_images=max_images, max_body_chars=max_body_chars)
            passed = matches_filters(item, include_keywords, exclude_keywords, only_with_images)
            payload = build_dingtalk_payload(
                item=item,
                msg_type=str(dt_cfg.get("msg_type", "actionCard")),
                keyword=str(dt_cfg.get("keyword", "")),
                at_all=bool(dt_cfg.get("at_all", False)),
            )
            print("=" * 72)
            print(f"[DRY-RUN #{idx}] TID={item.tid} | 命中过滤={passed} | 图片={len(item.images)}张")
            print(f"标题: {item.title}")
            print(f"链接: {item.url}")
            print(f"作者: {item.author} | 发帖: {item.post_time} | 最新回复: {item.last_post_time}")
            if item.images:
                for i, im in enumerate(item.images, 1):
                    print(f"图片{i}: {im}")
            print("--- 钉钉推送 JSON 预览 ---")
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        return len(sample)

    effective_initial = max(0, limit) if (not state.initialized and limit is not None) else initial_send_count
    candidates, to_skip = select_candidates(threads, state, mode=mode, initial_send_count=effective_initial)
    if state.initialized and limit is not None:
        # 从最旧的未推帖子开始处理，避免跳过中间未推的帖子
        candidates = candidates[: max(0, limit)]

    # 先把首次启动跳过的旧帖标记已读
    if not state.initialized:
        for item in to_skip:
            state.mark_seen(item)
        state.initialized = True
        state.save()
        logging.info("首次启动初始化完成：跳过旧帖 %d 条，准备推送最新 %d 条", len(to_skip), len(candidates))

    if not candidates:
        logging.info("本轮无新消息。")
        return 0

    sent_count = 0
    has_failure = False
    needs_detail_for_filter = bool(only_with_images or include_keywords or exclude_keywords)

    for item in candidates:
        if STOP_REQUESTED:
            break

        detail_failed = False
        detail_not_found = False
        detail_rate_limited = False
        try:
            scraper.enrich_thread_detail(item, max_images=max_images, max_body_chars=max_body_chars)
        except HttpStatusError as exc:
            if exc.status_code == 404:
                detail_not_found = True
                logging.info("帖子 [%s] 详情返回 404（可能已删除），跳过并标记已读。", item.tid)
            elif exc.status_code == 429:
                detail_rate_limited = True
                logging.warning("抓取详情 [%s] 触发 429 限流，暂停本轮剩余抓取，等待下轮重试: %s", item.tid, exc)
            else:
                detail_failed = True
                logging.warning("抓取详情失败 [%s]: %s", item.tid, exc)
        except Exception as exc:
            detail_failed = True
            logging.warning("抓取详情失败 [%s]: %s", item.tid, exc)

        if detail_rate_limited:
            has_failure = True
            break

        if detail_not_found:
            state.mark_seen(item, advance_max_tid=not has_failure)
            state.save()
            continue

        if detail_failed:
            if needs_detail_for_filter:
                has_failure = True
                logging.warning("帖子 [%s] 详情抓取失败且已启用过滤条件，暂不标记已读，将在下轮重试。", item.tid)
                continue
            logging.warning("帖子 [%s] 详情抓取失败，将使用列表摘要推送。", item.tid)

        if not matches_filters(item, include_keywords, exclude_keywords, only_with_images):
            logging.info("跳过不符合过滤条件的帖子: [%s] %s", item.tid, item.title[:40])
            state.mark_seen(item, advance_max_tid=not has_failure)
            state.save()
            continue

        assert notifier is not None
        ok = notifier.send_thread(item)
        if ok:
            sent_count += 1
            # 若本轮前面已有失败帖子，不推进 max_tid 水位，确保失败帖子下轮仍会被 new_post_only 重试且本帖不重复
            state.mark_seen(item, advance_max_tid=not has_failure)
            state.save()
        else:
            has_failure = True
            logging.warning("帖子 [%s] 本轮未送达，已保留水位将在下轮重试。", item.tid)
            if notifier.last_error_should_stop_cycle:
                logging.warning("检测到钉钉限流/鉴权/网络异常，提前结束本轮推送，下轮自动重试。")
                break

    # 若本轮所有候选均处理完毕且无失败，可将 max_tid 对齐到当前列表中已送达的最大 tid
    if not has_failure and not STOP_REQUESTED and limit is None:
        reconciled_max = state.max_tid
        for t in threads:
            if t.tid in state.seen_tids and t.tid.isdigit():
                reconciled_max = max(reconciled_max, int(t.tid))
        if reconciled_max > state.max_tid:
            state.max_tid = reconciled_max
            state.save()

    return sent_count


def run_test_send(scraper: KanongScraper, notifier: DingTalkNotifier, cfg: Dict[str, Any]) -> int:
    mon = cfg.get("monitor", {})
    max_images = int(mon.get("max_images_per_post", 4))
    max_body_chars = int(mon.get("max_body_chars", 300))

    threads = scraper.fetch_thread_list(include_pinned=False)
    if not threads:
        logging.error("未抓取到任何帖子，无法测试发送。")
        return 1

    # 优先找一条带图片的最新帖子来验证图文+链接效果
    chosen: Optional[ThreadItem] = None
    for item in threads[:6]:
        scraper.enrich_thread_detail(item, max_images=max_images, max_body_chars=max_body_chars)
        if chosen is None:
            chosen = item
        if item.images:
            chosen = item
            break

    assert chosen is not None
    logging.info("选取测试帖子 [%s] %s（图片 %d 张）发送至钉钉...", chosen.tid, chosen.title[:40], len(chosen.images))
    ok = notifier.send_thread(chosen)
    return 0 if ok else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="51kanong 羊毛交流新帖抓取并推送至钉钉群（带图片和链接）")
    parser.add_argument("--config", default="config.json", help="配置文件路径（默认 config.json）")
    parser.add_argument("--once", action="store_true", help="仅抓取推送一轮后退出（适合配合定时任务）")
    parser.add_argument(
        "--duration-seconds",
        type=int,
        default=0,
        help="持续运行指定秒数后安全退出（例如 GitHub Actions 中设为 240 可在单次任务内每 50 秒轮询多轮）",
    )
    parser.add_argument("--no-log-file", action="store_true", help="仅输出日志到标准输出，不写本地日志文件")
    parser.add_argument("--dry-run", action="store_true", help="仅测试抓取与钉钉消息预览，不真正发送也不写入状态")
    parser.add_argument("--test-send", action="store_true", help="抓取最新1条带图帖子立即发送到钉钉验证（不写入状态）")
    parser.add_argument("--limit", type=int, default=None, help="限制本轮最多预览/发送条数")
    parser.add_argument("--reset-state", action="store_true", help="清空已推送记录 state.json 后运行")
    parser.add_argument("--verbose", action="store_true", help="打印更详细的调试日志")
    args = parser.parse_args()

    script_dir = Path(__file__).resolve().parent
    config_path = Path(args.config)
    if not config_path.is_absolute():
        config_path = script_dir / config_path

    log_file = None if (args.dry_run or args.no_log_file) else script_dir / "logs" / "monitor.log"
    setup_logging(log_file=log_file, verbose=args.verbose)

    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_signal)

    cfg = load_config(config_path)
    forum_url = str(cfg.get("forum_url") or "").strip()
    if not forum_url:
        logging.error("config.json 中缺少 forum_url")
        return 1

    mon = cfg.get("monitor", {})
    dt_cfg = cfg.get("dingtalk", {})
    timeout = int(mon.get("request_timeout_seconds", 15))
    request_interval = float(mon.get("request_interval_seconds", 1.5))
    poll_interval = max(10, int(mon.get("poll_interval_seconds", 60)))
    fallback_poll_interval = int(mon.get("rate_limit_poll_interval_seconds", 0))
    rate_limit_threshold = max(1, int(mon.get("rate_limit_threshold", 2)))
    rate_limit_window = max(60, int(mon.get("rate_limit_window_seconds", 1800)))
    rate_limit_recover = max(300, int(mon.get("rate_limit_recover_seconds", 7200)))

    poll_ctrl = AdaptivePollController(
        base_interval=poll_interval,
        fallback_interval=fallback_poll_interval,
        threshold=rate_limit_threshold,
        window_seconds=rate_limit_window,
        recover_seconds=rate_limit_recover,
    )

    state_file = Path(mon.get("state_file", "state.json"))
    if not state_file.is_absolute():
        state_file = script_dir / state_file
    if args.reset_state and state_file.exists():
        state_file.unlink()
        logging.info("已重置状态文件: %s", state_file)

    scraper = KanongScraper(
        forum_url=forum_url,
        timeout=timeout,
        min_request_interval=request_interval,
        on_rate_limit=poll_ctrl.record_rate_limit,
    )
    notifier: Optional[DingTalkNotifier] = None

    if not args.dry_run:
        webhook = str(dt_cfg.get("webhook", "")).strip() or os.environ.get("DINGTALK_WEBHOOK", "").strip()
        secret = str(dt_cfg.get("secret", "")).strip() or os.environ.get("DINGTALK_SECRET", "").strip()
        keyword = str(dt_cfg.get("keyword", "")).strip() or os.environ.get("DINGTALK_KEYWORD", "").strip()
        if not webhook:
            logging.error(
                "尚未配置钉钉 Webhook！请打开 %s 填写 dingtalk.webhook（或设置环境变量 DINGTALK_WEBHOOK），"
                "也可以先运行 --dry-run 预览抓取效果。",
                config_path,
            )
            return 2
        notifier = DingTalkNotifier(
            webhook=webhook,
            secret=secret,
            keyword=keyword,
            msg_type=str(dt_cfg.get("msg_type", "actionCard")),
            at_all=bool(dt_cfg.get("at_all", False)),
            send_delay_seconds=float(mon.get("send_delay_seconds", 3.5)),
            timeout=timeout,
        )

    if args.test_send:
        assert notifier is not None
        return run_test_send(scraper, notifier, cfg)

    state = StateStore(state_file)

    if args.dry_run or args.once:
        run_cycle(scraper, notifier, state, cfg, dry_run=args.dry_run, limit=args.limit)
        return 0

    if not acquire_single_instance_lock():
        logging.warning("检测到已有监控实例正在后台运行，为避免重复推送本次自动退出。")
        return 0

    adaptive_note = (
        f"（{rate_limit_window // 60}分钟内≥{rate_limit_threshold}次429自动切 {fallback_poll_interval} 秒）"
        if poll_ctrl.enabled
        else ""
    )
    logging.info(
        "启动持续监控 (PID=%d) | 目标: %s | 模式: %s | 刷新间隔: %d 秒%s%s",
        os.getpid(),
        forum_url,
        mon.get("mode", "new_appear"),
        poll_ctrl.current_interval,
        adaptive_note,
        f" | 运行时长: {args.duration_seconds} 秒" if args.duration_seconds > 0 else "",
    )
    deadline = (time.monotonic() + args.duration_seconds) if args.duration_seconds > 0 else None
    while not STOP_REQUESTED:
        try:
            run_cycle(scraper, notifier, state, cfg, dry_run=False, limit=args.limit)
        except Exception as exc:
            logging.exception("本轮抓取/推送异常，将在下轮自动重试: %s", exc)

        active_interval = poll_ctrl.evaluate()
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining < active_interval:
                logging.info(
                    "剩余运行时长 (%.1f 秒) 不足一个刷新间隔 (%d 秒)，本轮任务结束。",
                    max(0.0, remaining),
                    active_interval,
                )
                break
            sleep_sec = active_interval
        else:
            sleep_sec = active_interval

        _sleep_interruptible(sleep_sec)

    logging.info("监控程序已安全退出。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
