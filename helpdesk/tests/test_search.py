from itertools import chain
from pathlib import Path
from unittest.mock import patch
from zipfile import BadZipFile

import frappe
from filelock import Timeout
from frappe.tests import IntegrationTestCase
from frappe.utils import get_bench_path

from helpdesk.search import (
    CORPUS_BACKOFF_INTERVAL,
    CORPUS_BACKOFF_KEY,
    NLTK_RESOURCES,
    HelpdeskSearch,
    download_corpus,
    search,
    update_article_index,
)
from helpdesk.test_utils import make_article, make_article_category


class FakeIndex:
    """CI's apt redis has no RediSearch; FT.ADD stores a plain hash."""

    def __init__(self, redis) -> None:
        self.redis = redis

    def info(self) -> dict:
        return {"num_docs": 0}

    def add_document(self, doc_id: str, replace: bool = False, **fields) -> None:
        # raw HSET: doc_id already carries the site prefix
        self.redis.execute_command("HSET", doc_id, *chain(*fields.items()))


class TestArticleIndex(IntegrationTestCase):
    def setUp(self) -> None:
        self.search = HelpdeskSearch()
        redis_class = type(self.search.redis)
        fake_ft = patch.object(redis_class, "ft", lambda redis, _: FakeIndex(redis))
        fake_ft.start()
        # added first, so it stops after unindex has run
        self.addCleanup(fake_ft.stop)

        category = make_article_category("Fixture Index").name
        self.article = make_article(
            category=category, content="<h2>Alpha</h2><p>zebra</p>"
        )
        update_article_index(self.article)
        self.addCleanup(self.unindex)

    def unindex(self) -> None:
        frappe.db.set_value("HD Article", self.article, "status", "Draft")
        update_article_index(self.article)

    def headings(self) -> set[str]:
        pattern = self.search.redis.make_key(
            f"{self.search.prefix}:HD Article:{self.article}#*"
        )
        return {
            key.decode().rsplit("#", 1)[1]
            for key in self.search.redis.scan_iter(match=pattern)
        }

    def test_an_edit_replaces_the_old_sections(self) -> None:
        self.assertIn("alpha", self.headings())

        frappe.db.set_value(
            "HD Article", self.article, "content", "<h2>Beta</h2><p>zebra</p>"
        )
        update_article_index(self.article)

        self.assertIn("beta", self.headings())
        self.assertNotIn("alpha", self.headings())

    def test_unpublishing_drops_the_article(self) -> None:
        frappe.db.set_value("HD Article", self.article, "status", "Draft")
        update_article_index(self.article)

        self.assertEqual(self.headings(), set())

    def test_saving_queues_the_update(self) -> None:
        with patch("frappe.enqueue") as enqueue:
            frappe.get_doc("HD Article", self.article).save()

        enqueue.assert_called_once()
        self.assertEqual(
            enqueue.call_args.args[0], "helpdesk.search.update_article_indexes"
        )
        self.assertEqual(enqueue.call_args.kwargs["articles"], [self.article])
        self.assertEqual(enqueue.call_args.kwargs["queue"], "short")


class TestSearchQuery(IntegrationTestCase):
    def test_the_last_word_is_a_prefix_only(self) -> None:
        with patch.object(HelpdeskSearch, "search") as search_index:
            search_index.return_value.docs = []
            search("restore backup autho")
        # "autho" may be half typed: no fuzzy, or it matches "auto"
        self.assertEqual(
            search_index.call_args.args[0],
            "(%restore%|restore*) (%backup%|backup*) autho*",
        )


class TestCorpusDownload(IntegrationTestCase):
    def setUp(self) -> None:
        self.packages = dict(NLTK_RESOURCES)
        self.installed = set(self.packages.values())
        self.find_error = LookupError
        self.lock_held = False

        self.start_patch("nltk.data.find", side_effect=self.find)
        self.download = self.start_patch("nltk.download", side_effect=self.install)
        self.file_lock = self.start_patch("filelock.FileLock")
        self.lock = self.file_lock.return_value
        self.lock.__enter__.side_effect = lambda: self.set_lock_held(True)
        self.lock.__exit__.side_effect = lambda *_: self.set_lock_held(False)
        self.log_error = self.start_patch("frappe.log_error")
        self.end_backoff()
        self.addCleanup(self.end_backoff)

    def start_patch(self, target: str, **kwargs):
        patcher = patch(target, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def start_backoff(self) -> None:
        frappe.cache.set_value(CORPUS_BACKOFF_KEY, 1, expires_in_sec=60, shared=True)

    def end_backoff(self) -> None:
        frappe.cache.delete_value(CORPUS_BACKOFF_KEY, shared=True)

    def set_lock_held(self, held: bool) -> None:
        self.lock_held = held

    def find(self, path: str) -> None:
        if self.packages[path] not in self.installed:
            raise self.find_error

    def install(self, package: str) -> bool:
        self.assertTrue(self.lock_held, "downloaded without the lock")
        self.installed.add(package)
        return True

    def downloaded(self) -> list[str]:
        return [call.args[0] for call in self.download.call_args_list]

    def test_present_data_takes_no_lock(self) -> None:
        download_corpus()

        self.file_lock.assert_not_called()
        self.download.assert_not_called()

    def test_only_missing_packages_are_downloaded_under_the_lock(self) -> None:
        self.installed = {"punkt_tab"}

        download_corpus()

        # the path of frappe's global lock, and no waiting
        self.file_lock.assert_called_once_with(
            Path(get_bench_path(), "config", "helpdesk_corpus_download.lock"),
            timeout=0,
        )
        self.assertEqual(self.downloaded(), ["averaged_perceptron_tagger_eng", "brown"])
        self.log_error.assert_not_called()

    def test_a_busy_lock_is_left_to_the_other_process(self) -> None:
        self.installed = set()
        self.lock.__enter__.side_effect = Timeout("busy")

        download_corpus()

        self.download.assert_not_called()
        self.log_error.assert_not_called()

    def test_data_that_arrives_before_the_lock_is_not_downloaded_again(self) -> None:
        self.installed = set()

        def finish_other_download() -> None:
            self.installed = set(self.packages.values())

        self.lock.__enter__.side_effect = finish_other_download

        download_corpus()

        self.file_lock.assert_called_once()
        self.download.assert_not_called()

    def test_backoff_skips_the_lock_and_the_download(self) -> None:
        self.installed = set()
        self.start_backoff()

        download_corpus()

        self.file_lock.assert_not_called()
        self.download.assert_not_called()

    def test_a_failure_elsewhere_before_the_lock_is_not_retried(self) -> None:
        self.installed = set()
        self.lock.__enter__.side_effect = self.start_backoff

        download_corpus()

        self.file_lock.assert_called_once()
        self.download.assert_not_called()

    def test_a_half_written_zip_counts_as_missing(self) -> None:
        self.installed.remove("brown")
        self.find_error = BadZipFile

        download_corpus()

        self.assertEqual(self.downloaded(), ["brown"])

    def test_a_failed_download_is_logged_once_and_backs_off(self) -> None:
        self.installed = {"punkt_tab"}
        self.download.side_effect = None
        self.download.return_value = False

        download_corpus()
        download_corpus()

        self.assertEqual(self.downloaded(), ["averaged_perceptron_tagger_eng", "brown"])
        self.log_error.assert_called_once()
        message = self.log_error.call_args.kwargs["message"]
        self.assertIn("averaged_perceptron_tagger_eng", message)
        self.assertIn("brown", message)
        # raw key: shared by all sites, and it expires
        ttl = frappe.cache.ttl(CORPUS_BACKOFF_KEY)
        self.assertTrue(0 < ttl <= CORPUS_BACKOFF_INTERVAL)

        self.end_backoff()
        download_corpus()

        self.assertEqual(self.log_error.call_count, 2)

    def test_a_download_that_raises_is_logged_and_stops_the_run(self) -> None:
        self.installed = set()
        self.download.side_effect = ValueError("bad index")

        download_corpus()
        download_corpus()

        self.download.assert_called_once()
        self.log_error.assert_called_once()
        self.assertIn("bad index", self.log_error.call_args.kwargs["message"])
