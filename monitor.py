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
import re
import signal
import sys
import time
import urllib.parse
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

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
        handle = kernel32.CreateMutexW(None, False, mutex_name)
        if not handle and mutex_name.startswith("Global\\"):
            handle = kernel32.CreateMutexW(None, False, "Local\\KanongDingTalkMonitorMutex")
        if not handle:
            return True
        last_err = kernel32.GetLastError()
        ERROR_ALREADY_EXISTS = 183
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


class KanongScraper:
    def __init__(self, forum_url: str, timeout: int = 15):
        self.forum_url = forum_url
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": DEFAULT_USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                "Connection": "keep-alive",
            }
        )

    def _get_html(self, url: str, retries: int = 3) -> str:
        last_err: Optional[Exception] = None
        for attempt in range(1, retries + 1):
            try:
                resp = self.session.get(url, timeout=self.timeout)
                resp.raise_for_status()
                return decode_html_bytes(resp.content, resp.encoding)
            except Exception as exc:
                last_err = exc
                if attempt < retries:
                    wait = attempt * 1.5
                    logging.warning("请求失败 (%s/%s) %s: %s，%.1f秒后重试", attempt, retries, url, exc, wait)
                    time.sleep(wait)
        raise RuntimeError(f"请求失败: {url} -> {last_err}")

    def fetch_thread_list(self, include_pinned: bool = False) -> List[ThreadItem]:
        page_html = self._get_html(self.forum_url)
        return self.parse_forum_list(page_html, include_pinned=include_pinned)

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

        # 附件图区 (<div class="pattl">)
        pattl_m = re.search(r'<div\s+class="pattl"[^>]*>(.*?)</div>\s*</div>', first_post_html, flags=re.S)
        if pattl_m:
            for img in extract_images_from_html(pattl_m.group(1), base_url=BASE_URL):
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

    if keyword and keyword not in "\n".join(lines):
        lines.append("")
        lines.append(f"标签：{keyword}")

    lines.append("")
    lines.append(f"[点击查看原帖]({safe_url})")

    md_text = "\n".join(lines)

    # actionCard 不支持 @所有人；若开启 at_all 自动切为 markdown
    effective_type = "markdown" if (at_all or msg_type.lower() == "markdown") else "actionCard"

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
                time.sleep(wait)

        if self._sent_timestamps and self.send_delay_seconds > 0:
            elapsed = time.monotonic() - self._sent_timestamps[-1]
            if elapsed < self.send_delay_seconds:
                time.sleep(self.send_delay_seconds - elapsed)

    def send_thread(self, item: ThreadItem) -> bool:
        if not self.webhook:
            raise ValueError("钉钉 Webhook 未配置！请在 config.json 中填写 dingtalk.webhook。")

        payload = build_dingtalk_payload(
            item=item,
            msg_type=self.msg_type,
            keyword=self.keyword,
            at_all=self.at_all,
        )
        self._respect_rate_limit()

        url = self.build_signed_url()
        resp = requests.post(url, json=payload, timeout=self.timeout)
        resp.raise_for_status()
        data = resp.json()
        self._sent_timestamps.append(time.monotonic())

        errcode = data.get("errcode", -1)
        if errcode == 0:
            logging.info("已推送到钉钉: [%s] %s（图片 %d 张）", item.tid, item.title[:40], len(item.images))
            return True

        errmsg = data.get("errmsg", "unknown error")
        hint = ""
        if errcode == 310000:
            hint = "（提示：请检查钉钉机器人安全设置中的“加签 Secret”或“自定义关键词”是否与 config.json 一致）"
        elif errcode == 300001:
            hint = "（提示：Webhook access_token 无效或已失效）"
        elif errcode == 130101:
            hint = "（提示：触发钉钉每分钟20条限流）"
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
        with self.path.open("r", encoding="utf-8") as f:
            data = json.load(f)
        self.initialized = bool(data.get("initialized", True))
        self.max_tid = int(data.get("max_tid", 0))
        self.seen_tids = {str(k): str(v) for k, v in data.get("seen_tids", {}).items()}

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
        os.replace(tmp, self.path)

    def mark_seen(self, item: ThreadItem) -> None:
        self.seen_tids[item.tid] = item.last_post_time or item.post_time
        if item.tid.isdigit():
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

    threads = scraper.fetch_thread_list(include_pinned=include_pinned)
    logging.info("抓取列表成功，共获取 %d 条帖子（置顶=%s）", len(threads), include_pinned)

    if dry_run:
        sample = threads[: (limit if limit is not None else initial_send_count)]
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

    candidates, to_skip = select_candidates(threads, state, mode=mode, initial_send_count=initial_send_count)
    if limit is not None:
        candidates = candidates[-limit:]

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
    for item in candidates:
        if STOP_REQUESTED:
            break
        try:
            scraper.enrich_thread_detail(item, max_images=max_images, max_body_chars=max_body_chars)
        except Exception as exc:
            logging.warning("抓取详情失败 [%s]，将使用列表摘要推送: %s", item.tid, exc)

        if not matches_filters(item, include_keywords, exclude_keywords, only_with_images):
            logging.info("跳过不符合过滤条件的帖子: [%s] %s", item.tid, item.title[:40])
            state.mark_seen(item)
            state.save()
            continue

        assert notifier is not None
        ok = notifier.send_thread(item)
        if ok:
            sent_count += 1
            state.mark_seen(item)
            state.save()
        else:
            logging.warning("帖子 [%s] 本轮未送达，将在下轮重试。", item.tid)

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
    poll_interval = max(10, int(mon.get("poll_interval_seconds", 60)))

    state_file = Path(mon.get("state_file", "state.json"))
    if not state_file.is_absolute():
        state_file = script_dir / state_file
    if args.reset_state and state_file.exists():
        state_file.unlink()
        logging.info("已重置状态文件: %s", state_file)

    scraper = KanongScraper(forum_url=forum_url, timeout=timeout)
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

    logging.info(
        "启动持续监控 (PID=%d) | 目标: %s | 模式: %s | 刷新间隔: %d 秒%s",
        os.getpid(),
        forum_url,
        mon.get("mode", "new_appear"),
        poll_interval,
        f" | 运行时长: {args.duration_seconds} 秒" if args.duration_seconds > 0 else "",
    )
    deadline = (time.monotonic() + args.duration_seconds) if args.duration_seconds > 0 else None
    while not STOP_REQUESTED:
        try:
            run_cycle(scraper, notifier, state, cfg, dry_run=False, limit=args.limit)
        except Exception as exc:
            logging.exception("本轮抓取/推送异常，将在下轮自动重试: %s", exc)

        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                logging.info("已达到设定运行时长 (%d 秒)，本轮任务结束。", args.duration_seconds)
                break
            sleep_sec = min(poll_interval, int(remaining))
            if sleep_sec <= 0:
                break
        else:
            sleep_sec = poll_interval

        # 分段休眠以便 Ctrl+C 立即响应
        for _ in range(sleep_sec):
            if STOP_REQUESTED:
                break
            time.sleep(1)

    logging.info("监控程序已安全退出。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
