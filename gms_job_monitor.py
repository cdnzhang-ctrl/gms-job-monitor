#!/usr/bin/env python3
"""Monitor Georgetown Workday/GMS student jobs and notify on new postings.

Usage examples:
  python gms_job_monitor.py login --base-url "https://gms.georgetown.edu"
  python gms_job_monitor.py run --base-url "https://gms.georgetown.edu" --notify both
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import smtplib
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path
from typing import Iterable

from playwright.sync_api import BrowserContext, Page, TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright


DEFAULT_STATE_DIR = Path("state")
DEFAULT_STATE_FILE = DEFAULT_STATE_DIR / "workday_storage_state.json"
DEFAULT_HISTORY_FILE = DEFAULT_STATE_DIR / "job_titles_history.json"
DEFAULT_MD_FILE = DEFAULT_STATE_DIR / "new_jobs_report.md"
DEFAULT_LOG_FILE = DEFAULT_STATE_DIR / "monitor.log"
DEFAULT_SCAN_RESULTS_FILE = DEFAULT_STATE_DIR / "latest_scan_results.json"


@dataclass
class Config:
    base_url: str
    state_file: Path
    history_file: Path
    md_file: Path
    log_file: Path
    scan_results_file: Path
    page_timeout_ms: int


@dataclass
class JobEntry:
    key: str
    title: str
    jrid: str
    posting_date: str
    description: str = ""


def ensure_parent(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)


def setup_logger(log_file: Path, verbose: bool = False) -> logging.Logger:
    ensure_parent(log_file)
    logger = logging.getLogger("gms_monitor")
    logger.setLevel(logging.DEBUG)
    logger.handlers.clear()

    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")

    file_handler = logging.FileHandler(log_file, encoding="utf-8")
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setLevel(logging.DEBUG if verbose else logging.INFO)
    stream_handler.setFormatter(formatter)
    logger.addHandler(stream_handler)

    return logger


def load_env_file(path: Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip("'").strip('"')
        if key and value and key not in os.environ:
            os.environ[key] = value


def wait_for_login_completion(page: Page, logger: logging.Logger, timeout_sec: int = 300) -> None:
    start = time.time()
    logger.info("请在打开的浏览器中完成 NetID + Duo 登录。")
    logger.info("登录完成后，保持在已登录页面，脚本将自动检测并保存会话。")

    logged_in_signals = [
        "text=Student Jobs",
        "text=Student Job Postings",
        "text=Find Student Jobs",
        "input[placeholder*='Search']",
        "[data-automation-id='globalSearchInput']",
        "a:has-text('Workday')",
    ]

    while time.time() - start < timeout_sec:
        for selector in logged_in_signals:
            try:
                if page.locator(selector).first.is_visible(timeout=1500):
                    logger.info("检测到登录成功信号：%s", selector)
                    return
            except PlaywrightTimeoutError:
                pass
            except Exception:
                pass
        time.sleep(1.2)

    raise TimeoutError(
        f"在 {timeout_sec} 秒内未检测到登录完成。请重试并确保停留在 GMS/Workday 已登录页面。"
    )


def goto_workday_home(page: Page, base_url: str, timeout_ms: int, logger: logging.Logger) -> None:
    logger.info("访问 GMS 首页: %s", base_url)
    page.goto(base_url, wait_until="domcontentloaded", timeout=timeout_ms)
    try:
        page.wait_for_load_state("networkidle", timeout=timeout_ms)
    except PlaywrightTimeoutError:
        logger.warning("首页 networkidle 等待超时，继续后续步骤。")


def find_search_input(page: Page) -> str:
    candidates = [
        "[data-automation-id='globalSearchInput']",
        "input[placeholder*='Search']",
        "input[aria-label*='Search']",
        "input[type='search']",
        "[role='search'] input",
    ]
    for selector in candidates:
        try:
            locator = page.locator(selector).first
            locator.wait_for(state="visible", timeout=4000)
            return selector
        except Exception:
            continue
    raise RuntimeError("未找到 Workday 搜索输入框，请检查页面结构或是否已正确登录。")


def click_first_visible(page: Page, selectors: list[str], timeout_ms: int) -> str | None:
    for selector in selectors:
        try:
            link = page.locator(selector).first
            link.wait_for(state="visible", timeout=timeout_ms)
            link.click()
            return selector
        except Exception:
            continue
    return None


def open_student_job_postings(page: Page, timeout_ms: int, logger: logging.Logger) -> None:
    # Step 1: try direct click from home first (follows your real user flow).
    student_jobs_selectors = [
        "[data-automation-id='workletLabel']:has-text('Student Jobs')",
        "a:has-text('Student Jobs')",
        "[role='link']:has-text('Student Jobs')",
        "[data-automation-id='promptOption']:has-text('Student Jobs')",
        "text=Student Jobs",
    ]
    clicked = click_first_visible(page, student_jobs_selectors, 8000)
    if clicked:
        logger.info("已点击 Student Jobs: %s", clicked)
        try:
            page.wait_for_load_state("networkidle", timeout=timeout_ms)
        except PlaywrightTimeoutError:
            logger.warning("进入 Student Jobs 后 networkidle 超时，继续尝试进入职位列表。")
    else:
        # Fallback: use search box if direct click is unavailable on current layout.
        search_selector = find_search_input(page)
        logger.info("未直接找到 Student Jobs，回退到搜索框: %s", search_selector)
        page.locator(search_selector).click()
        page.locator(search_selector).fill("Student Jobs")
        page.locator(search_selector).press("Enter")
        try:
            page.wait_for_load_state("networkidle", timeout=timeout_ms)
        except PlaywrightTimeoutError:
            logger.warning("搜索结果 networkidle 超时，继续元素检测。")
        clicked = click_first_visible(page, student_jobs_selectors, 8000)
        if not clicked:
            raise RuntimeError("未找到 'Student Jobs' 入口。可能页面结构变更或权限不足。")
        logger.info("已通过搜索点击 Student Jobs: %s", clicked)

    # Step 2: enter Student Job Postings page (actual listing page).
    posting_selectors = [
        "a:has-text('Student Job Postings')",
        "[role='link']:has-text('Student Job Postings')",
        "[data-automation-id='promptOption']:has-text('Student Job Postings')",
        "text=Student Job Postings",
    ]
    clicked = click_first_visible(page, posting_selectors, 12000)
    if not clicked:
        raise RuntimeError("未找到 'Student Job Postings' 入口。可能页面结构变更或权限不足。")

    logger.info("已进入职位列表入口: %s", clicked)


def wait_for_jobs_loaded(page: Page, timeout_ms: int, logger: logging.Logger) -> None:
    logger.info("等待职位列表加载（Workday 可能较慢）。")
    end_time = time.time() + timeout_ms / 1000

    stable_rounds = 0
    prev_count = -1
    while time.time() < end_time:
        count = count_title_candidates(page)
        if count > 0 and count == prev_count:
            stable_rounds += 1
        else:
            stable_rounds = 0
        prev_count = count

        if count > 0 and stable_rounds >= 2:
            logger.info("职位列表加载稳定，候选标题数: %d", count)
            return

        try:
            page.wait_for_timeout(1500)
        except Exception:
            time.sleep(1.5)

    raise TimeoutError("等待职位列表超时，未能确认数据稳定加载。")


def count_title_candidates(page: Page) -> int:
    selectors = [
        "[data-automation-id='jobPostingTitle']",
        "[data-automation-id='promptOption']",
        "a[data-automation-id='wd-CommandButton_uic_okButton']",
        "a:has-text('Student')",
        "[role='link']",
    ]
    total = 0
    for selector in selectors:
        try:
            total += page.locator(selector).count()
        except Exception:
            continue
    return total


def extract_job_titles(page: Page, logger: logging.Logger) -> list[str]:
    selectors = [
        "[data-automation-id='jobPostingTitle']",
        "[data-automation-id='promptOption']",
        "[role='heading']",
        "[role='link']",
        "table td",
        "li",
    ]

    texts: list[str] = []
    for selector in selectors:
        try:
            texts.extend(page.locator(selector).all_inner_texts())
        except Exception:
            continue

    cleaned = normalize_possible_titles(texts)
    logger.info("从页面提取到 %d 个可能的职位标题。", len(cleaned))
    return sorted(cleaned)


def normalize_possible_titles(items: Iterable[str]) -> set[str]:
    blacklist_keywords = [
        "find student jobs",
        "search",
        "inbox",
        "home",
        "menu",
        "profile",
        "help",
        "sign out",
        "cancel",
        "apply",
    ]

    cleaned: set[str] = set()
    for raw in items:
        text = " ".join(raw.split())
        if not text or len(text) < 4 or len(text) > 180:
            continue
        lower = text.lower()
        if any(keyword in lower for keyword in blacklist_keywords):
            continue
        if lower.startswith("workday"):
            continue
        cleaned.add(text)
    return cleaned


def normalize_title_for_key(title: str) -> str:
    lowered = title.strip().lower()
    lowered = re.sub(r"[^a-z0-9]+", "-", lowered).strip("-")
    return lowered[:120] if lowered else "untitled"


def parse_job_entries(raw_items: Iterable[str], logger: logging.Logger) -> list[JobEntry]:
    detail_pattern = re.compile(
        r"^(?P<title>.+?)\s+(?P<jrid>JR\d{4,})\s*\|\s*Posting Date:\s*(?P<date>\d{2}/\d{2}/\d{4})(?P<rest>.*)$",
        re.IGNORECASE,
    )
    jrid_pattern = re.compile(r"\b(JR\d{4,})\b", re.IGNORECASE)
    date_pattern = re.compile(r"Posting Date:\s*(\d{2}/\d{2}/\d{4})", re.IGNORECASE)

    entries: dict[str, JobEntry] = {}
    items = sorted(set(raw_items), key=len, reverse=True)
    for text in items:
        cleaned = " ".join(text.split())
        if not cleaned:
            continue

        title = cleaned
        jrid = ""
        posting_date = ""
        description = ""

        matched_detail = detail_pattern.match(cleaned)
        if matched_detail:
            title = matched_detail.group("title").strip()
            jrid = matched_detail.group("jrid").upper()
            posting_date = matched_detail.group("date")
            rest = matched_detail.group("rest")
            desc_match = re.search(r"Job Description:\s*(.+)$", rest, re.IGNORECASE)
            if desc_match:
                description = " ".join(desc_match.group(1).split())
        else:
            jrid_match = jrid_pattern.search(cleaned)
            if jrid_match:
                jrid = jrid_match.group(1).upper()
            date_match = date_pattern.search(cleaned)
            if date_match:
                posting_date = date_match.group(1)
            if jrid:
                title = cleaned.split(jrid, 1)[0].strip(" |-")
            else:
                title = cleaned.split("|", 1)[0].strip()

        if not title:
            continue

        key = jrid if jrid else f"title::{normalize_title_for_key(title)}"
        candidate = JobEntry(key=key, title=title, jrid=jrid, posting_date=posting_date, description=description)
        existing = entries.get(key)
        if not existing:
            entries[key] = candidate
            continue

        # Keep richer info if we have the same posting from multiple UI blocks.
        if (not existing.jrid) and candidate.jrid:
            existing.jrid = candidate.jrid
        if (not existing.posting_date) and candidate.posting_date:
            existing.posting_date = candidate.posting_date
        if (not existing.description) and candidate.description:
            existing.description = candidate.description
        if len(candidate.title) > len(existing.title):
            existing.title = candidate.title

    parsed = sorted(entries.values(), key=lambda x: (x.jrid == "", x.jrid or x.title.lower()))
    logger.info("结构化职位解析完成，去重后 %d 条。", len(parsed))
    return parsed


def clean_cell_text(text: str, fallback: str = "N/A") -> str:
    cleaned = " ".join((text or "").split()).replace("|", "\\|")
    return cleaned if cleaned else fallback


def build_jobs_markdown(jobs: list[JobEntry], heading: str) -> str:
    lines = [
        f"# {heading}",
        "",
        f"Generated at: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        "",
        "| Job Title | JR ID | Posting Date | Job Description |",
        "| --- | --- | --- | --- |",
    ]
    for job in jobs:
        lines.append(
            "| "
            + f"{clean_cell_text(job.title)} | "
            + f"{clean_cell_text(job.jrid)} | "
            + f"{clean_cell_text(job.posting_date)} | "
            + f"{clean_cell_text(job.description)} |"
        )
    lines.append("")
    return "\n".join(lines)


def extract_description_from_detail_page(page: Page) -> str:
    # Workday commonly uses "Requirements" as the detailed JD section title.
    requirement_scope_selectors = [
        "section:has-text('Requirements')",
        "div:has-text('Requirements')",
        "[role='main']",
        "body",
    ]
    for selector in requirement_scope_selectors:
        try:
            blocks = page.locator(selector).all_inner_texts()
        except Exception:
            continue
        for block in blocks:
            text = " ".join(block.split())
            if not text:
                continue
            m = re.search(r"Requirements\s*(.+)", text, re.IGNORECASE)
            if not m:
                continue
            desc = m.group(1)
            desc = re.split(
                r"\b(Additional Information|Qualifications|Time Type|Location|Posted On|Apply|Attachments?)\b",
                desc,
                maxsplit=1,
                flags=re.IGNORECASE,
            )[0]
            desc = " ".join(desc.split()).strip(" -:|")
            if desc:
                return desc[:2400]

    selectors = [
        "[data-automation-id='jobDescription']",
        "section:has-text('Job Description')",
        "div:has-text('Job Description')",
        "[role='main']",
    ]

    blobs: list[str] = []
    for selector in selectors:
        try:
            blobs.extend(page.locator(selector).all_inner_texts())
        except Exception:
            continue

    text = " ".join(" ".join(x.split()) for x in blobs if x and x.strip())
    if not text:
        return ""

    m = re.search(r"Job Description\s*(.+)", text, re.IGNORECASE)
    if not m:
        return ""
    desc = m.group(1)
    desc = re.split(
        r"\b(Additional Information|Qualifications|Time Type|Location|Posted On|Apply)\b",
        desc,
        maxsplit=1,
        flags=re.IGNORECASE,
    )[0]
    desc = " ".join(desc.split()).strip(" -:|")
    if desc:
        return desc[:2400]

    # Last fallback: if page contains a long narrative block without explicit headings.
    try:
        body_text = " ".join(page.locator("body").all_inner_texts())
        body_text = " ".join(body_text.split())
        if len(body_text) > 300:
            return body_text[:2400]
    except Exception:
        pass
    return ""


def _safe_click(locator) -> bool:
    try:
        locator.wait_for(state="visible", timeout=2500)
        locator.click(timeout=2500)
        return True
    except Exception:
        return False


def _open_job_detail(page: Page, job: JobEntry, logger: logging.Logger) -> bool:
    target = " ".join((job.title or "").split()).lower()
    if not target:
        logger.debug("职位无 title，无法通过可点击标题定位: %s", job.jrid or "N/A")
        return False

    def title_match(a: str, b: str) -> bool:
        a1 = " ".join(a.split()).lower()
        b1 = " ".join(b.split()).lower()
        return a1 == b1 or a1 in b1 or b1 in a1

    # Scan the real clickable title list with scroll (virtualized list compatible).
    for _ in range(14):
        title_cells = page.locator("[data-automation-id='jobPostingTitle']")
        count = 0
        try:
            count = title_cells.count()
        except Exception:
            pass

        for i in range(count):
            try:
                item = title_cells.nth(i)
                text = " ".join(item.inner_text(timeout=1200).split())
            except Exception:
                continue
            if not text:
                continue
            if not title_match(text, target):
                continue
            try:
                item.scroll_into_view_if_needed(timeout=1200)
            except Exception:
                pass
            if _safe_click(item):
                return True

        try:
            page.mouse.wheel(0, 1400)
            page.wait_for_timeout(550)
        except Exception:
            pass

    logger.debug("未匹配到可点击职位入口: %s / %s", job.jrid or "N/A", job.title)
    return False


def _back_to_job_list(page: Page, timeout_ms: int) -> bool:
    close_selectors = [
        "[aria-label='Close']",
        "button:has-text('Done')",
        "button:has-text('Back')",
        "[data-automation-id='closeButton']",
    ]
    for selector in close_selectors:
        try:
            btn = page.locator(selector).first
            if btn.is_visible(timeout=800):
                btn.click(timeout=1200)
                page.wait_for_timeout(400)
                return True
        except Exception:
            continue

    try:
        page.go_back(wait_until="domcontentloaded", timeout=timeout_ms)
        return True
    except Exception:
        return False


def enrich_job_descriptions(page: Page, jobs: list[JobEntry], timeout_ms: int, logger: logging.Logger) -> None:
    success = 0
    failed = 0
    for job in jobs:
        if job.description:
            continue
        if not (job.title or job.jrid):
            continue

        try:
            page.keyboard.press("Home")
            page.wait_for_timeout(300)
        except Exception:
            pass

        clicked = _open_job_detail(page, job, logger)

        if not clicked:
            failed += 1
            logger.warning("未能打开职位详情，描述留空: %s", job.jrid or job.title)
            continue

        try:
            page.wait_for_load_state("domcontentloaded", timeout=timeout_ms)
            try:
                page.wait_for_load_state("networkidle", timeout=10000)
            except Exception:
                pass
            job.description = extract_description_from_detail_page(page)
            if job.description:
                success += 1
            else:
                failed += 1
                logger.warning("职位详情已打开但未提取到 JD: %s", job.jrid or job.title)
        except Exception:
            failed += 1
            logger.warning("抓取职位描述失败: %s", job.jrid or job.title)
        finally:
            if not _back_to_job_list(page, timeout_ms):
                logger.warning("返回职位列表失败，后续描述抓取跳过。")
                break
            try:
                page.wait_for_load_state("domcontentloaded", timeout=timeout_ms)
            except Exception:
                pass

    logger.info("JD 抓取完成: 成功 %d, 失败 %d", success, failed)


def load_history(history_file: Path) -> set[str]:
    if not history_file.exists():
        return set()
    try:
        with history_file.open("r", encoding="utf-8") as f:
            payload = json.load(f)
        if isinstance(payload, dict):
            keys = payload.get("keys", [])
            if isinstance(keys, list):
                return {str(x).strip() for x in keys if str(x).strip()}
        if isinstance(payload, list):
            normalized: set[str] = set()
            for item in payload:
                if isinstance(item, str):
                    val = item.strip()
                    if val:
                        normalized.add(val)
                elif isinstance(item, dict):
                    key = str(item.get("key", "")).strip()
                    if key:
                        normalized.add(key)
            return normalized
    except Exception:
        return set()
    return set()


def save_history(history_file: Path, keys: Iterable[str]) -> None:
    ensure_parent(history_file)
    with history_file.open("w", encoding="utf-8") as f:
        json.dump({"version": 2, "keys": sorted(set(keys))}, f, ensure_ascii=False, indent=2)


def write_markdown_report(md_file: Path, new_jobs: list[JobEntry]) -> None:
    ensure_parent(md_file)
    md_file.write_text(build_jobs_markdown(new_jobs, "New Georgetown Student Jobs"), encoding="utf-8")


def save_scan_results(
    output_file: Path,
    jobs: list[JobEntry],
    new_keys: set[str],
    status: str,
    error: str = "",
) -> None:
    ensure_parent(output_file)
    payload = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "status": status,
        "error": error,
        "total_jobs": len(jobs),
        "new_jobs": sum(1 for job in jobs if job.key in new_keys),
        "jobs": [
            {
                "key": job.key,
                "title": job.title,
                "jrid": job.jrid,
                "posting_date": job.posting_date,
                "description": job.description,
                "is_new": job.key in new_keys,
            }
            for job in jobs
        ],
    }
    output_file.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def send_email_with_gmail(
    smtp_user: str,
    smtp_app_password: str,
    receiver: str,
    new_jobs: list[JobEntry],
    subject_prefix: str = "[GMS] New student jobs detected",
) -> None:
    msg = EmailMessage()
    msg["Subject"] = f"{subject_prefix} ({len(new_jobs)})"
    msg["From"] = smtp_user
    msg["To"] = receiver

    msg.set_content(build_jobs_markdown(new_jobs, "Georgetown Student Jobs"))

    with smtplib.SMTP("smtp.gmail.com", 587, timeout=45) as server:
        server.starttls()
        server.login(smtp_user, smtp_app_password)
        server.send_message(msg)


def looks_like_login_required(page: Page) -> bool:
    selectors = [
        "input[name='username']",
        "input[name='j_username']",
        "input[type='password']",
        "text=NetID",
        "text=Duo",
        "text=Sign In",
        "text=Log In",
    ]
    for selector in selectors:
        try:
            if page.locator(selector).first.is_visible(timeout=1200):
                return True
        except Exception:
            continue
    return False


def send_login_expired_alert(
    smtp_user: str,
    smtp_app_password: str,
    receiver: str,
    reason: str,
) -> None:
    msg = EmailMessage()
    msg["Subject"] = "[GMS] Session expired - login required"
    msg["From"] = smtp_user
    msg["To"] = receiver
    msg.set_content(
        "\n".join(
            [
                "GMS monitor detected that your saved login session has likely expired.",
                "",
                f"Reason: {reason}",
                "",
                "Please run:",
                "cd /path/to/gms_job_monitor",
                ".venv/bin/python gms_job_monitor.py login --base-url 'https://www.myworkday.com/georgetown/d/home.html'",
                "",
                f"Detected at: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
            ]
        )
    )

    with smtplib.SMTP("smtp.gmail.com", 587, timeout=45) as server:
        server.starttls()
        server.login(smtp_user, smtp_app_password)
        server.send_message(msg)


def build_config(args: argparse.Namespace) -> Config:
    state_dir = Path(args.state_dir)
    return Config(
        base_url=args.base_url,
        state_file=state_dir / "workday_storage_state.json",
        history_file=state_dir / "job_titles_history.json",
        md_file=state_dir / "new_jobs_report.md",
        log_file=state_dir / "monitor.log",
        scan_results_file=state_dir / "latest_scan_results.json",
        page_timeout_ms=args.timeout_sec * 1000,
    )


def run_login_mode(config: Config, logger: logging.Logger) -> int:
    logger.info("启动登录模式（可见浏览器）")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False, slow_mo=100)
        context = browser.new_context()
        page = context.new_page()

        try:
            goto_workday_home(page, config.base_url, config.page_timeout_ms, logger)
            wait_for_login_completion(page, logger)
            ensure_parent(config.state_file)
            context.storage_state(path=str(config.state_file))
            logger.info("会话状态已保存到: %s", config.state_file)
        finally:
            context.close()
            browser.close()

    return 0


def run_auto_mode(config: Config, notify: str, logger: logging.Logger) -> int:
    if not config.state_file.exists():
        logger.error("未找到会话文件: %s。请先运行 login 模式。", config.state_file)
        return 2

    smtp_user = os.getenv("GMS_GMAIL_USER", "")
    smtp_pass = os.getenv("GMS_GMAIL_APP_PASSWORD", "")
    smtp_to = os.getenv("GMS_NOTIFY_TO", smtp_user)

    history = load_history(config.history_file)
    logger.info("启动自动模式（静默浏览器）")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(storage_state=str(config.state_file))
        page = context.new_page()

        try:
            goto_workday_home(page, config.base_url, config.page_timeout_ms, logger)
            open_student_job_postings(page, config.page_timeout_ms, logger)
            wait_for_jobs_loaded(page, config.page_timeout_ms, logger)
            current_titles = extract_job_titles(page, logger)
            current_jobs = parse_job_entries(current_titles, logger)
            current_keys = {job.key for job in current_jobs}
            new_jobs = [job for job in current_jobs if job.key not in history]
            if history and new_jobs:
                enrich_job_descriptions(page, new_jobs, config.page_timeout_ms, logger)
        except Exception as exc:
            logger.exception("抓取失败: %s", exc)
            session_expired = False
            try:
                if looks_like_login_required(page):
                    session_expired = True
                    if smtp_user and smtp_pass and smtp_to:
                        send_login_expired_alert(
                            smtp_user=smtp_user,
                            smtp_app_password=smtp_pass,
                            receiver=smtp_to,
                            reason=str(exc),
                        )
                        logger.warning("检测到会话可能过期，已发送登录提醒邮件 -> %s", smtp_to)
                    else:
                        logger.warning("检测到会话可能过期，但邮箱环境变量缺失，无法发送提醒邮件。")
            except Exception as alert_exc:
                logger.exception("发送会话过期提醒邮件失败: %s", alert_exc)
            save_scan_results(config.scan_results_file, jobs=[], new_keys=set(), status="failed", error=str(exc))
            return 3 if session_expired else 1
        finally:
            context.close()
            browser.close()

    if not current_jobs:
        logger.warning("本次未抓到职位标题，跳过历史更新，避免误覆盖。")
        save_scan_results(config.scan_results_file, jobs=[], new_keys=set(), status="failed", error="No job titles parsed")
        return 1

    if not history:
        logger.info("历史记录不存在或为空，已初始化历史数据，共 %d 条。", len(current_keys))
        save_scan_results(config.scan_results_file, jobs=current_jobs, new_keys=set(), status="ok")
        save_history(config.history_file, current_keys)
        return 0

    if not new_jobs:
        logger.info("无新职位，保持静默。当前总职位数: %d", len(current_keys))
        save_scan_results(config.scan_results_file, jobs=current_jobs, new_keys=set(), status="ok")
        save_history(config.history_file, current_keys)
        return 0

    logger.info("检测到 %d 个新职位。", len(new_jobs))
    for job in new_jobs:
        logger.info("NEW: %s | %s | %s", job.jrid or "N/A", job.title, job.posting_date or "N/A")

    if notify in ("email", "both"):
        if not (smtp_user and smtp_pass and smtp_to):
            logger.error("邮箱通知已启用，但缺少环境变量 GMS_GMAIL_USER / GMS_GMAIL_APP_PASSWORD / GMS_NOTIFY_TO。")
        else:
            try:
                send_email_with_gmail(smtp_user, smtp_pass, smtp_to, new_jobs)
                logger.info("邮件发送成功 -> %s", smtp_to)
            except Exception as exc:
                logger.exception("邮件发送失败: %s", exc)

    if notify in ("md", "both"):
        try:
            write_markdown_report(config.md_file, new_jobs)
            logger.info("Markdown 报告已写入: %s", config.md_file)
        except Exception as exc:
            logger.exception("写入 Markdown 报告失败: %s", exc)

    save_scan_results(config.scan_results_file, jobs=current_jobs, new_keys={job.key for job in new_jobs}, status="ok")
    save_history(config.history_file, current_keys)
    return 0


def run_test_email_mode(config: Config, top_n: int, logger: logging.Logger) -> int:
    if not config.state_file.exists():
        logger.error("未找到会话文件: %s。请先运行 login 模式。", config.state_file)
        return 2

    smtp_user = os.getenv("GMS_GMAIL_USER", "")
    smtp_pass = os.getenv("GMS_GMAIL_APP_PASSWORD", "")
    smtp_to = os.getenv("GMS_NOTIFY_TO", smtp_user)
    if not (smtp_user and smtp_pass and smtp_to):
        logger.error("测试邮件模式缺少邮箱环境变量 GMS_GMAIL_USER / GMS_GMAIL_APP_PASSWORD / GMS_NOTIFY_TO。")
        return 2

    logger.info("启动测试邮件模式，抓取并发送前 %d 条。", top_n)
    selected_jobs: list[JobEntry] = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(storage_state=str(config.state_file))
        page = context.new_page()
        try:
            goto_workday_home(page, config.base_url, config.page_timeout_ms, logger)
            open_student_job_postings(page, config.page_timeout_ms, logger)
            wait_for_jobs_loaded(page, config.page_timeout_ms, logger)
            current_titles = extract_job_titles(page, logger)
            current_jobs = parse_job_entries(current_titles, logger)
            current_jobs.sort(key=lambda j: (j.posting_date, j.jrid, j.title), reverse=True)
            selected_jobs = current_jobs[: max(1, top_n)]
            enrich_job_descriptions(page, selected_jobs, config.page_timeout_ms, logger)
        except Exception as exc:
            logger.exception("测试抓取失败，尝试从历史文件降级发送: %s", exc)
            history_file = config.history_file
            if history_file.exists():
                try:
                    raw = json.loads(history_file.read_text(encoding="utf-8"))
                    raw_items = raw if isinstance(raw, list) else raw.get("keys", [])
                    hist_jobs = parse_job_entries(raw_items, logger)
                    hist_jobs.sort(key=lambda j: (j.posting_date, j.jrid, j.title), reverse=True)
                    selected_jobs = hist_jobs[: max(1, top_n)]
                except Exception as hist_exc:
                    logger.exception("历史文件降级失败: %s", hist_exc)
                    return 1
            else:
                return 1
        finally:
            context.close()
            browser.close()

    if not selected_jobs:
        logger.error("没有可发送的测试职位数据。")
        return 1

    try:
        send_email_with_gmail(
            smtp_user=smtp_user,
            smtp_app_password=smtp_pass,
            receiver=smtp_to,
            new_jobs=selected_jobs,
            subject_prefix=f"[GMS] Test Markdown Jobs Top {len(selected_jobs)}",
        )
        write_markdown_report(config.md_file, selected_jobs)
        save_scan_results(config.scan_results_file, jobs=selected_jobs, new_keys={job.key for job in selected_jobs}, status="ok")
        logger.info("测试邮件发送成功 -> %s", smtp_to)
        return 0
    except Exception as exc:
        logger.exception("测试邮件发送失败: %s", exc)
        return 1


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Georgetown GMS/Workday student jobs monitor")
    parser.add_argument(
        "mode",
        choices=["login", "run", "test-email"],
        help="login: 手动登录并保存会话; run: 自动抓取并比对; test-email: 立即发送测试邮件",
    )
    parser.add_argument("--base-url", required=True, help="GMS/Workday 首页 URL")
    parser.add_argument("--state-dir", default=str(DEFAULT_STATE_DIR), help="状态文件目录")
    parser.add_argument(
        "--notify",
        choices=["none", "email", "md", "both"],
        default="both",
        help="发现新岗位后的通知方式",
    )
    parser.add_argument("--top-n", type=int, default=10, help="test-email 模式下发送前 N 条职位")
    parser.add_argument("--timeout-sec", type=int, default=180, help="页面等待超时秒数")
    parser.add_argument("--verbose", action="store_true", help="输出调试日志")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    load_env_file(Path(".env"))
    config = build_config(args)
    logger = setup_logger(config.log_file, verbose=args.verbose)

    try:
        if args.mode == "login":
            return run_login_mode(config, logger)
        if args.mode == "test-email":
            return run_test_email_mode(config, args.top_n, logger)
        return run_auto_mode(config, args.notify, logger)
    except Exception as exc:
        logger.exception("程序异常退出: %s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
