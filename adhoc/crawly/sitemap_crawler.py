"""Sitemap-driven fetch queue utility.

Usage:
	python -m adhoc.crawly.sitemap_crawler /path/to/sitemap.xml
	python -m adhoc.crawly.sitemap_crawler

If a sitemap file is provided, each <loc> entry is inserted/updated in SQLite.
If no sitemap is provided, the script only runs retrievals for queued/missing items.
"""

from __future__ import annotations

import argparse
import logging
import random
import sqlite3
import time
import xml.etree.ElementTree as ET
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

DEFAULT_DB_PATH = Path("sitemap_pages.db")
DEFAULT_USER_AGENT = "DSLCrawler/1.0 (contact: nhs@dsl.dk)"
LOGGER = logging.getLogger(__name__)


@dataclass
class Stats:
	sitemap_total: int = 0
	sitemap_inserted: int = 0
	sitemap_updated: int = 0
	sitemap_unchanged: int = 0
	fetch_attempted: int = 0
	fetch_success: int = 0
	fetch_failed: int = 0
	fetch_skipped: int = 0
	retry_attempts: int = 0
	retried_urls: int = 0


def parse_args() -> argparse.Namespace:
	parser = argparse.ArgumentParser(
		description=(
			"Sync sitemap <loc>/<lastmod> entries into SQLite and fetch missing/updated pages."
		)
	)
	parser.add_argument(
		"sitemap",
		nargs="?",
		help="Path to sitemap.xml. If omitted, only pending rows in the DB are fetched.",
	)
	parser.add_argument(
		"--db",
		default=str(DEFAULT_DB_PATH),
		help=f"SQLite database path (default: {DEFAULT_DB_PATH})",
	)
	parser.add_argument(
		"--timeout",
		type=float,
		default=20.0,
		help="HTTP timeout in seconds for page retrievals (default: 20)",
	)
	parser.add_argument(
		"--user-agent",
		default=DEFAULT_USER_AGENT,
		help="User-Agent header for page retrieval requests",
	)
	parser.add_argument(
		"--max-pages",
		type=int,
		default=None,
		help="Optional cap on number of pages to attempt fetching in one run",
	)
	parser.add_argument(
		"--verbose",
		action="store_true",
		help="Print per-URL decisions and fetch outcomes",
	)
	parser.add_argument(
		"--max-retries",
		type=int,
		default=3,
		help="Number of retry attempts for transient failures (default: 3)",
	)
	parser.add_argument(
		"--retry-backoff-base",
		type=float,
		default=1.0,
		help="Initial backoff delay in seconds (default: 1.0)",
	)
	parser.add_argument(
		"--retry-backoff-max",
		type=float,
		default=30.0,
		help="Maximum backoff delay in seconds (default: 30.0)",
	)
	parser.add_argument(
		"--retry-jitter-ratio",
		type=float,
		default=0.25,
		help="Random jitter ratio applied to each backoff delay (default: 0.25)",
	)
	parser.add_argument(
		"--fetch-delay-min",
		type=float,
		default=0.75,
		help="Minimum delay in seconds between fetches (default: 0.75)",
	)
	parser.add_argument(
		"--fetch-delay-max",
		type=float,
		default=1.5,
		help="Maximum delay in seconds between fetches (default: 1.5)",
	)
	return parser.parse_args()


def log_startup_settings(args: argparse.Namespace) -> None:
	sitemap_path = args.sitemap if args.sitemap else "<none>"
	LOGGER.info("Startup settings")
	LOGGER.info("db_path=%s", args.db)
	LOGGER.info("sitemap_path=%s", sitemap_path)
	LOGGER.info("timeout_seconds=%.3f", args.timeout)
	LOGGER.info("user_agent=%s", args.user_agent)
	LOGGER.info("max_pages=%s", args.max_pages)
	LOGGER.info("max_retries=%d", args.max_retries)
	LOGGER.info("retry_backoff_base_seconds=%.3f", args.retry_backoff_base)
	LOGGER.info("retry_backoff_max_seconds=%.3f", args.retry_backoff_max)
	LOGGER.info("retry_jitter_ratio=%.3f", args.retry_jitter_ratio)
	LOGGER.info("fetch_delay_min_seconds=%.3f", args.fetch_delay_min)
	LOGGER.info("fetch_delay_max_seconds=%.3f", args.fetch_delay_max)

	for attempt_index in range(max(args.max_retries, 0) + 1):
		base_delay = min(args.retry_backoff_base * (2**attempt_index), args.retry_backoff_max)
		max_delay = base_delay + max(base_delay * args.retry_jitter_ratio, 0.0)
		LOGGER.info(
			"retry_delay_window_attempt_%d_seconds=[%.3f, %.3f]",
			attempt_index + 1,
			base_delay,
			max_delay,
		)


def init_db(conn: sqlite3.Connection) -> None:
	conn.execute(
		"""
		CREATE TABLE IF NOT EXISTS sitemap_urls (
			url TEXT PRIMARY KEY,
			lastmod TEXT,
			retrieved_at TEXT,
			http_status INTEGER,
			fetch_count INTEGER NOT NULL DEFAULT 0,
			last_error TEXT,
			needs_fetch INTEGER NOT NULL DEFAULT 1,
			updated_at TEXT NOT NULL
		)
		"""
	)
	conn.execute(
		"""
		CREATE TABLE IF NOT EXISTS page_content (
			url TEXT PRIMARY KEY,
			raw_html TEXT,
			relevant_content TEXT,
			author TEXT,
			published_date TEXT,
			fetched_at TEXT NOT NULL,
			updated_at TEXT NOT NULL,
			FOREIGN KEY(url) REFERENCES sitemap_urls(url)
		)
		"""
	)
	conn.commit()


def _iso_now() -> str:
	return datetime.now(UTC).isoformat()


def _parse_lastmod(value: str | None) -> datetime | None:
	if not value:
		return None

	candidate = value.strip()
	if not candidate:
		return None

	try:
		# fromisoformat does not accept trailing 'Z'.
		if candidate.endswith("Z"):
			candidate = candidate[:-1] + "+00:00"
		return datetime.fromisoformat(candidate)
	except ValueError:
		return None


def is_newer_lastmod(existing: str | None, incoming: str | None) -> bool:
	if not incoming:
		return False
	if not existing:
		return True

	existing_dt = _parse_lastmod(existing)
	incoming_dt = _parse_lastmod(incoming)

	if existing_dt and incoming_dt:
		return incoming_dt > existing_dt

	# Fallback when format is non-ISO: treat any changed value as update.
	return incoming.strip() != existing.strip()


def _strip_ns(tag: str) -> str:
	if "}" in tag:
		return tag.split("}", 1)[1]
	return tag


def iter_sitemap_entries(sitemap_path: Path) -> Iterable[tuple[str, str | None]]:
	tree = ET.parse(sitemap_path)
	root = tree.getroot()

	for url_elem in root.findall(".//*"):
		if _strip_ns(url_elem.tag) != "url":
			continue

		loc = None
		lastmod = None
		for child in list(url_elem):
			child_name = _strip_ns(child.tag)
			if child_name == "loc":
				loc = (child.text or "").strip()
			elif child_name == "lastmod":
				lastmod = (child.text or "").strip() or None

		if loc:
			yield (loc, lastmod)


def sync_sitemap(conn: sqlite3.Connection, sitemap_path: Path, stats: Stats, verbose: bool) -> None:
	now = _iso_now()

	for loc, lastmod in iter_sitemap_entries(sitemap_path):
		stats.sitemap_total += 1

		row = conn.execute(
			"SELECT lastmod FROM sitemap_urls WHERE url = ?",
			(loc,),
		).fetchone()

		if row is None:
			conn.execute(
				"""
				INSERT INTO sitemap_urls
					(url, lastmod, updated_at, needs_fetch)
				VALUES (?, ?, ?, 1)
				""",
				(loc, lastmod, now),
			)
			stats.sitemap_inserted += 1
			if verbose:
				print(f"[NEW] {loc}")
			continue

		existing_lastmod = row[0]
		if is_newer_lastmod(existing_lastmod, lastmod):
			conn.execute(
				"""
				UPDATE sitemap_urls
				SET lastmod = ?,
					updated_at = ?,
					needs_fetch = 1
				WHERE url = ?
				""",
				(lastmod, now, loc),
			)
			stats.sitemap_updated += 1
			if verbose:
				print(f"[UPD] {loc}")
		else:
			conn.execute(
				"UPDATE sitemap_urls SET updated_at = ? WHERE url = ?",
				(now, loc),
			)
			stats.sitemap_unchanged += 1
			if verbose:
				print(f"[SKIP] {loc}")

	conn.commit()


def get_urls_to_fetch(conn: sqlite3.Connection, max_pages: int | None) -> list[str]:
	sql = (
		"SELECT url FROM sitemap_urls "
		"WHERE needs_fetch = 1 OR retrieved_at IS NULL "
		"ORDER BY updated_at ASC"
	)
	params: tuple[object, ...]
	if max_pages is None:
		params = ()
	else:
		sql += " LIMIT ?"
		params = (max_pages,)

	rows = conn.execute(sql, params).fetchall()
	return [row[0] for row in rows]


class _LexHtmlExtractor(HTMLParser):
	def __init__(self) -> None:
		super().__init__(convert_charrefs=True)
		self._article_depth = 0
		self._article_scope_stack: list[bool] = []
		self._author_li_depth = 0
		self._author_name_depth = 0
		self._article_chunks: list[str] = []
		self._current_author_parts: list[str] = []
		self.authors: list[str] = []

	@staticmethod
	def _attrs_to_dict(attrs: list[tuple[str, str | None]]) -> dict[str, str]:
		return {k: (v or "") for k, v in attrs}

	@staticmethod
	def _has_class(class_attr: str, class_name: str) -> bool:
		return class_name in class_attr.split()

	def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
		attr_map = self._attrs_to_dict(attrs)
		class_attr = attr_map.get("class", "")

		starts_article_scope = self._has_class(class_attr, "article-text")
		self._article_scope_stack.append(starts_article_scope)
		if starts_article_scope:
			self._article_depth += 1

		if tag == "li" and self._has_class(class_attr, "author-list__author"):
			self._author_li_depth += 1
			self._current_author_parts = []

		if (
			self._author_li_depth > 0
			and tag == "span"
			and attr_map.get("itemprop", "") == "name"
		):
			self._author_name_depth += 1

	def handle_endtag(self, tag: str) -> None:
		if tag == "span" and self._author_name_depth > 0:
			self._author_name_depth -= 1

		if tag == "li" and self._author_li_depth > 0:
			author = " ".join("".join(self._current_author_parts).split())
			if author:
				self.authors.append(author)
			self._current_author_parts = []
			self._author_li_depth -= 1

		if self._article_scope_stack:
			starts_article_scope = self._article_scope_stack.pop()
			if starts_article_scope and self._article_depth > 0:
				self._article_depth -= 1

	def handle_data(self, data: str) -> None:
		clean = " ".join(unescape(data).split())
		if not clean:
			return

		if self._article_depth > 0:
			self._article_chunks.append(clean)

		if self._author_name_depth > 0 and self._author_li_depth > 0:
			self._current_author_parts.append(clean)


def parse_retrieved_page(html: str, url: str) -> tuple[str | None, str | None, str | None]:
	"""Return parsed (relevant_content, author, published_date).

	This function is intentionally minimal for now and should later be replaced
	with source-specific extraction logic.
	"""
	_ = url
	extractor = _LexHtmlExtractor()
	extractor.feed(html)
	relevant_content = "\n".join(extractor._article_chunks).strip() or None
	author = ",".join(extractor.authors).strip() or None
	if relevant_content is None:
		LOGGER.warning("No relevant content found for URL: %s", url)
	if author is None:
		LOGGER.warning("No author found for URL: %s", url)
	published_date = None
	return relevant_content, author, published_date


def _retry_delay_seconds(
	attempt_index: int,
	base_seconds: float,
	max_seconds: float,
	jitter_ratio: float,
) -> float:
	exponential = base_seconds * (2 ** attempt_index)
	bounded = min(exponential, max_seconds)
	jitter_ceiling = max(bounded * jitter_ratio, 0.0)
	return bounded + random.uniform(0.0, jitter_ceiling)


def _is_retryable_failure(http_status: int | None, error_kind: str) -> bool:
	if error_kind == "http" and http_status is not None:
		return http_status in {408, 425, 429} or http_status >= 500
	return error_kind in {"url", "timeout"}


def fetch_url(
	url: str,
	timeout: float,
	user_agent: str,
	max_retries: int,
	retry_backoff_base: float,
	retry_backoff_max: float,
	retry_jitter_ratio: float,
	verbose: bool,
) -> tuple[int | None, str | None, int, str | None]:
	request = Request(url, headers={"User-Agent": user_agent})
	attempts_used = 0
	retries_limit = max(max_retries, 0)

	for attempt in range(retries_limit + 1):
		attempts_used = attempt + 1
		http_status: int | None = None
		error: str | None = None
		error_kind = "other"

		try:
			with urlopen(request, timeout=timeout) as response:
				http_status = getattr(response, "status", 200)
				# Read body to ensure full retrieval attempt.
				raw_bytes = response.read()
				encoding = response.headers.get_content_charset() or "utf-8"
				html = raw_bytes.decode(encoding, errors="replace")
				if http_status is not None and http_status < 400:
					return http_status, None, attempts_used, html
				error = f"HTTP status {http_status}"
				error_kind = "http"
		except HTTPError as err:
			http_status = err.code
			error = str(err)
			error_kind = "http"
		except URLError as err:
			error = str(err)
			error_kind = "url"
		except TimeoutError as err:
			error = str(err)
			error_kind = "timeout"
		except Exception as err:  # noqa: BLE001
			error = str(err)

		can_retry = attempt < retries_limit and _is_retryable_failure(http_status, error_kind)
		if can_retry:
			delay = _retry_delay_seconds(
				attempt_index=attempt,
				base_seconds=retry_backoff_base,
				max_seconds=retry_backoff_max,
				jitter_ratio=retry_jitter_ratio,
			)
			if verbose:
				next_try = attempt + 2
				print(
					f"[RETRY] {url} attempt {next_try}/{retries_limit + 1} in {delay:.2f}s ({error})"
				)
			time.sleep(delay)
			continue

		return http_status, error, attempts_used, None

	return None, "Unknown fetch error", attempts_used, None


def run_retrievals(
	conn: sqlite3.Connection,
	timeout: float,
	user_agent: str,
	max_pages: int | None,
	fetch_delay_min: float,
	fetch_delay_max: float,
	max_retries: int,
	retry_backoff_base: float,
	retry_backoff_max: float,
	retry_jitter_ratio: float,
	stats: Stats,
	verbose: bool,
) -> None:
	total_pending = conn.execute(
		"SELECT COUNT(*) FROM sitemap_urls WHERE needs_fetch = 1 OR retrieved_at IS NULL"
	).fetchone()[0]
	urls = get_urls_to_fetch(conn, max_pages)
	stats.fetch_skipped += max(total_pending - len(urls), 0)

	if not urls:
		print("No pending or missing retrievals found.")
		return

	delay_low = min(fetch_delay_min, fetch_delay_max)
	delay_high = max(fetch_delay_min, fetch_delay_max)

	for index, url in enumerate(urls):
		if index > 0 and delay_high > 0:
			delay = random.uniform(max(delay_low, 0.0), delay_high)
			if verbose:
				print(f"[WAIT] Sleeping {delay:.2f}s before next fetch")
			time.sleep(delay)

		stats.fetch_attempted += 1
		status, error, attempts_used, html = fetch_url(
			url=url,
			timeout=timeout,
			user_agent=user_agent,
			max_retries=max_retries,
			retry_backoff_base=retry_backoff_base,
			retry_backoff_max=retry_backoff_max,
			retry_jitter_ratio=retry_jitter_ratio,
			verbose=verbose,
		)
		if attempts_used > 1:
			stats.retried_urls += 1
			stats.retry_attempts += attempts_used - 1
		now = _iso_now()

		if status is not None and status < 400 and error is None:
			relevant_content, author, published_date = parse_retrieved_page(html=html or "", url=url)
			stats.fetch_success += 1
			conn.execute(
				"""
				UPDATE sitemap_urls
				SET retrieved_at = ?,
					http_status = ?,
					fetch_count = fetch_count + 1,
					last_error = NULL,
					needs_fetch = 0,
					updated_at = ?
				WHERE url = ?
				""",
				(now, status, now, url),
			)
			conn.execute(
				"""
				INSERT INTO page_content (
					url,
					raw_html,
					relevant_content,
					author,
					published_date,
					fetched_at,
					updated_at
				)
				VALUES (?, ?, ?, ?, ?, ?, ?)
				ON CONFLICT(url) DO UPDATE SET
					raw_html = excluded.raw_html,
					relevant_content = excluded.relevant_content,
					author = excluded.author,
					published_date = excluded.published_date,
					fetched_at = excluded.fetched_at,
					updated_at = excluded.updated_at
				""",
				(url, html, relevant_content, author, published_date, now, now),
			)
			if verbose:
				print(f"[OK]   {url} ({status})")
		else:
			stats.fetch_failed += 1
			conn.execute(
				"""
				UPDATE sitemap_urls
				SET http_status = ?,
					fetch_count = fetch_count + 1,
					last_error = ?,
					needs_fetch = 1,
					updated_at = ?
				WHERE url = ?
				""",
				(status, error, now, url),
			)
			if verbose:
				print(f"[FAIL] {url} ({error})")

	conn.commit()


def print_stats(stats: Stats, sitemap_used: bool, elapsed_seconds: float) -> None:
	print("\nRun statistics")
	print("--------------")
	if sitemap_used:
		print(f"Sitemap entries seen : {stats.sitemap_total}")
		print(f"Inserted into DB      : {stats.sitemap_inserted}")
		print(f"Updated (newer mod)   : {stats.sitemap_updated}")
		print(f"Unchanged/skipped     : {stats.sitemap_unchanged}")

	print(f"Fetch attempts        : {stats.fetch_attempted}")
	print(f"Retried URLs          : {stats.retried_urls}")
	print(f"Retry attempts        : {stats.retry_attempts}")
	print(f"Fetch success         : {stats.fetch_success}")
	print(f"Fetch failed          : {stats.fetch_failed}")
	print(f"Fetch skipped         : {stats.fetch_skipped}")
	print(f"Elapsed seconds       : {elapsed_seconds:.2f}")


def main() -> None:
	args = parse_args()
	logging.basicConfig(
		level=logging.INFO,
		format="%(asctime)s %(levelname)s %(name)s: %(message)s",
	)
	log_startup_settings(args)
	db_path = Path(args.db)
	sitemap_path = Path(args.sitemap) if args.sitemap else None

	start = time.monotonic()
	stats = Stats()

	with sqlite3.connect(db_path) as conn:
		init_db(conn)

		if sitemap_path is not None:
			if not sitemap_path.exists():
				raise SystemExit(f"Sitemap file not found: {sitemap_path}")
			sync_sitemap(conn, sitemap_path, stats, verbose=args.verbose)

		run_retrievals(
			conn=conn,
			timeout=args.timeout,
			user_agent=args.user_agent,
			max_pages=args.max_pages,
			fetch_delay_min=args.fetch_delay_min,
			fetch_delay_max=args.fetch_delay_max,
			max_retries=args.max_retries,
			retry_backoff_base=args.retry_backoff_base,
			retry_backoff_max=args.retry_backoff_max,
			retry_jitter_ratio=args.retry_jitter_ratio,
			stats=stats,
			verbose=args.verbose,
		)

	elapsed = time.monotonic() - start
	print_stats(stats, sitemap_used=(sitemap_path is not None), elapsed_seconds=elapsed)


if __name__ == "__main__":
	main()
