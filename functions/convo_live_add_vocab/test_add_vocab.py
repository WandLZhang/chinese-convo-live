"""Unit tests for convo_live_add_vocab/main.py."""
from datetime import datetime, timezone
import unittest
from unittest.mock import patch

import flask

import main


class FakeDocSnap:
    def __init__(self, doc_id, data):
        self.id = doc_id
        self._data = dict(data) if data is not None else None
        self.exists = data is not None

    def to_dict(self):
        return dict(self._data) if self._data is not None else None


class FakeDocRef:
    def __init__(self, store, doc_id):
        self._store = store
        self.id = doc_id

    def get(self):
        return FakeDocSnap(self.id, self._store.get(self.id))

    def set(self, data):
        self._store[self.id] = dict(data)

    def update(self, patch_data):
        self._store[self.id].update(patch_data)


class FakeQuery:
    def __init__(self, store, field, value):
        self._store = store
        self._field = field
        self._value = value

    def limit(self, _n):
        return self

    def stream(self):
        for doc_id, data in self._store.items():
            if data.get(self._field) == self._value:
                yield FakeDocSnap(doc_id, data)
                return


class FakeCollection:
    def __init__(self, store):
        self._store = store
        self._seq = 0

    def where(self, field, _op, value):
        return FakeQuery(self._store, field, value)

    def document(self, doc_id=None):
        if doc_id is None:
            self._seq += 1
            doc_id = f"auto_{self._seq}"
        return FakeDocRef(self._store, doc_id)


class FakeDB:
    def __init__(self, initial=None):
        self.store = dict(initial or {})

    def collection(self, name):
        assert name == "vocabulary"
        return FakeCollection(self.store)


class AddVocabTests(unittest.TestCase):
    def setUp(self):
        self.app = flask.Flask(__name__)
        self.now = datetime(2026, 12, 28, 21, 0, 0, tzinfo=timezone.utc)

    def test_rejects_missing_or_wrong_bearer_token(self):
        fake_db = FakeDB()
        with patch.object(main, "_expected_token", return_value="secret-token-123"), \
             patch.object(main, "get_db", return_value=fake_db):
            with self.app.test_request_context(
                json={"word": "沉沦", "language": "mandarin", "sentence": "我在沉沦的时候暴饮暴食"},
                method="POST",
            ):
                body, status, _ = main.convo_live_add_vocab(flask.request)
                self.assertEqual(status, 401)
                self.assertEqual(fake_db.store, {})

            with self.app.test_request_context(
                json={"word": "沉沦", "language": "mandarin", "sentence": "我在沉沦的时候暴饮暴食"},
                headers={"Authorization": "Bearer wrong-token"},
                method="POST",
            ):
                body, status, _ = main.convo_live_add_vocab(flask.request)
                self.assertEqual(status, 401)
                self.assertEqual(fake_db.store, {})

    def test_creates_new_mandarin_vocab_due_now_in_learning_state(self):
        fake_db = FakeDB()
        payload = {
            "word": "沉沦",
            "language": "mandarin",
            "sentence": "我在沉沦的时候暴饮暴食",
            "translation": "I binged on food while sinking into despair.",
            "sourceUrl": "https://www.youtube.com/watch?v=3alTg3i7sw0",
            "sourceTitle": "The Idle Beauty",
        }
        with patch.object(main, "_expected_token", return_value="secret-token-123"), \
             patch.object(main, "get_db", return_value=fake_db), \
             patch.object(main, "_utcnow", return_value=self.now):
            with self.app.test_request_context(
                json=payload,
                headers={"Authorization": "Bearer secret-token-123"},
                method="POST",
            ):
                resp, status, _ = main.convo_live_add_vocab(flask.request)
                self.assertEqual(status, 200)
                data = resp.get_json()
                self.assertTrue(data["success"])
                self.assertTrue(data["created"])
                self.assertEqual(data["simplified"], "沉沦")

        saved = fake_db.store[data["id"]]
        self.assertEqual(saved["simplified"], "沉沦")
        self.assertEqual(saved["mandarin"], "我在沉沦的时候暴饮暴食")
        self.assertEqual(saved["cantonese"], "")
        self.assertEqual(saved["nextReviewMandarin"], self.now)
        self.assertNotIn("nextReviewCantonese", saved)
        self.assertEqual(saved["srsMandarin"]["state"], "learning")
        self.assertEqual(saved["srsMandarin"]["step"], 0)
        self.assertEqual(saved["sourceMandarin"]["sentence"], "我在沉沦的时候暴饮暴食")
        self.assertEqual(saved["sourceMandarin"]["translation"], "I binged on food while sinking into despair.")
        self.assertEqual(saved["sourceMandarin"]["url"], "https://www.youtube.com/watch?v=3alTg3i7sw0")
        self.assertEqual(saved["sourceMandarin"]["title"], "The Idle Beauty")

    def test_deduplicates_traditional_word_and_clears_mastered(self):
        old_ts = datetime(2025, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
        fake_db = FakeDB({
            "existing_doc": {
                "simplified": "沉沦",
                "mandarin": "旧例句",
                "cantonese": "",
                "timestamp": old_ts,
                "mastered_cantonese": True,
                "nextReviewMandarin": old_ts,
                "srsCantonese": {"state": "review", "step": 0, "ivl": 12, "ease": 2.3, "reps": 4, "lapses": 1},
            }
        })
        payload = {
            "word": "沉淪",
            "language": "cantonese",
            "sentence": "唔好再沉淪落去啦",
            "sourceUrl": "https://www.youtube.com/watch?v=JMyuF7Fw6zo",
            "sourceTitle": "六合彩",
        }
        with patch.object(main, "_expected_token", return_value="secret-token-123"), \
             patch.object(main, "get_db", return_value=fake_db), \
             patch.object(main, "_utcnow", return_value=self.now):
            with self.app.test_request_context(
                json=payload,
                headers={"Authorization": "Bearer secret-token-123"},
                method="POST",
            ):
                resp, status, _ = main.convo_live_add_vocab(flask.request)
                self.assertEqual(status, 200)
                data = resp.get_json()
                self.assertFalse(data["created"])
                self.assertEqual(data["id"], "existing_doc")
                self.assertEqual(data["simplified"], "沉沦")

        saved = fake_db.store["existing_doc"]
        self.assertEqual(saved["mandarin"], "旧例句")
        self.assertEqual(saved["nextReviewMandarin"], old_ts)
        self.assertEqual(saved["cantonese"], "唔好再沉淪落去啦")
        self.assertFalse(saved["mastered_cantonese"])
        self.assertEqual(saved["nextReviewCantonese"], self.now)
        self.assertEqual(saved["srsCantonese"]["state"], "learning")
        self.assertEqual(saved["srsCantonese"]["step"], 0)
        self.assertEqual(saved["srsCantonese"]["ease"], 2.3)
        self.assertEqual(saved["srsCantonese"]["reps"], 4)
        self.assertEqual(saved["sourceCantonese"]["sentence"], "唔好再沉淪落去啦")

    def test_validates_required_word_and_language(self):
        fake_db = FakeDB()
        with patch.object(main, "_expected_token", return_value="secret-token-123"), \
             patch.object(main, "get_db", return_value=fake_db):
            for bad in ({"word": "", "language": "mandarin"}, {"word": "沉沦", "language": "japanese"}):
                with self.app.test_request_context(
                    json=bad,
                    headers={"Authorization": "Bearer secret-token-123"},
                    method="POST",
                ):
                    _, status, _ = main.convo_live_add_vocab(flask.request)
                    self.assertEqual(status, 400)


if __name__ == "__main__":
    unittest.main()
