"""Unit tests for the authenticated add_vocab path in convo_live_evaluate_answer/main.py."""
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


class FakeSelectQuery:
    def __init__(self, store, fields):
        self._store = store
        self._fields = fields

    def stream(self):
        for doc_id, data in self._store.items():
            projected = {f: data[f] for f in self._fields if f in data}
            yield FakeDocSnap(doc_id, projected)


class FakeCollection:
    def __init__(self, store):
        self._store = store
        self._seq = 0

    def where(self, field, _op, value):
        return FakeQuery(self._store, field, value)

    def select(self, fields):
        return FakeSelectQuery(self._store, fields)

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
        main._vocab_cache.clear()

    def test_rejects_missing_or_wrong_bearer_token(self):
        fake_db = FakeDB()
        with patch.object(main, "_expected_ext_token", return_value="secret-token-123"), \
             patch.object(main, "db", fake_db):
            with self.app.test_request_context(
                json={"action": "add_vocab", "word": "沉沦", "language": "mandarin", "sentence": "我在沉沦的时候暴饮暴食"},
                method="POST",
            ):
                _, status, _ = main.update_review_time(flask.request)
                self.assertEqual(status, 401)
                self.assertEqual(fake_db.store, {})

            with self.app.test_request_context(
                json={"action": "add_vocab", "word": "沉沦", "language": "mandarin", "sentence": "我在沉沦的时候暴饮暴食"},
                headers={"Authorization": "Bearer wrong-token"},
                method="POST",
            ):
                _, status, _ = main.update_review_time(flask.request)
                self.assertEqual(status, 401)
                self.assertEqual(fake_db.store, {})

    def test_creates_new_mandarin_vocab_due_now_in_learning_state(self):
        fake_db = FakeDB()
        payload = {
            "action": "add_vocab",
            "word": "沉沦",
            "language": "mandarin",
            "sentence": "我在沉沦的时候暴饮暴食",
            "translation": "I binged on food while sinking into despair.",
            "sourceUrl": "https://www.youtube.com/watch?v=3alTg3i7sw0",
            "sourceTitle": "The Idle Beauty",
        }
        with patch.object(main, "_expected_ext_token", return_value="secret-token-123"), \
             patch.object(main, "db", fake_db), \
             patch.object(main, "_utcnow", return_value=self.now):
            with self.app.test_request_context(
                json=payload,
                headers={"Authorization": "Bearer secret-token-123"},
                method="POST",
            ):
                resp, status, _ = main.update_review_time(flask.request)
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
            "action": "add_vocab",
            "word": "沉淪",
            "language": "cantonese",
            "sentence": "唔好再沉淪落去啦",
            "sourceUrl": "https://www.youtube.com/watch?v=JMyuF7Fw6zo",
            "sourceTitle": "六合彩",
        }
        with patch.object(main, "_expected_ext_token", return_value="secret-token-123"), \
             patch.object(main, "db", fake_db), \
             patch.object(main, "_utcnow", return_value=self.now):
            with self.app.test_request_context(
                json=payload,
                headers={"Authorization": "Bearer secret-token-123"},
                method="POST",
            ):
                resp, status, _ = main.update_review_time(flask.request)
                self.assertEqual(status, 200)
                data = resp.get_json()
                self.assertFalse(data["created"])
                self.assertEqual(data["id"], "existing_doc")
                self.assertEqual(data["simplified"], "沉沦")

        saved = fake_db.store["existing_doc"]
        self.assertEqual(saved["mandarin"], "旧例句")
        self.assertEqual(saved["cantonese"], "唔好再沉淪落去啦")
        self.assertFalse(saved["mastered_cantonese"])
        self.assertEqual(saved["nextReviewCantonese"], self.now)
        self.assertEqual(saved["srsCantonese"]["state"], "learning")
        self.assertEqual(saved["srsCantonese"]["step"], 0)
        self.assertEqual(saved["srsCantonese"]["ease"], 2.3)

    def test_validates_required_word_and_language(self):
        fake_db = FakeDB()
        with patch.object(main, "_expected_ext_token", return_value="secret-token-123"), \
             patch.object(main, "db", fake_db):
            for bad in (
                {"action": "add_vocab", "word": "", "language": "mandarin"},
                {"action": "add_vocab", "word": "沉沦", "language": "japanese"},
            ):
                with self.app.test_request_context(
                    json=bad,
                    headers={"Authorization": "Bearer secret-token-123"},
                    method="POST",
                ):
                    _, status, _ = main.update_review_time(flask.request)
                    self.assertEqual(status, 400)

    def test_lexical_near_candidates_catches_substrings_overlaps_and_typos(self):
        existing = ["完备", "腐败", "贪污", "实事求是", "暴饮暴食", "不开心", "中立", "对立", "叼"]
        self.assertEqual(main.lexical_near_candidates("完备性", existing), ["完备"])
        self.assertEqual(main.lexical_near_candidates("贪污腐败", existing), ["腐败", "贪污"])
        self.assertEqual(main.lexical_near_candidates("实事求事", existing), ["实事求是"])
        self.assertEqual(main.lexical_near_candidates("暴饮", existing), ["暴饮暴食"])
        self.assertEqual(main.lexical_near_candidates("唔开心", existing), ["不开心"])
        # Single shared character ("立") should NOT surface unrelated words
        self.assertEqual(main.lexical_near_candidates("独立", existing), [])

    def test_near_match_returns_confirmation_without_creating_doc(self):
        fake_db = FakeDB({
            "doc_binge": {"simplified": "暴饮暴食", "mandarin": "他经常暴饮暴食。", "cantonese": ""},
        })
        payload = {
            "action": "add_vocab",
            "word": "暴飲",
            "language": "mandarin",
            "sentence": "压力大的时候容易暴饮",
        }
        with patch.object(main, "_expected_ext_token", return_value="secret-token-123"), \
             patch.object(main, "db", fake_db), \
             patch.object(main, "_utcnow", return_value=self.now), \
             patch.object(
                 main,
                 "_llm_near_matches",
                 return_value=[
                     {"word": "暴饮暴食", "reason": "longer form of same phrase"},
                     {"word": "不存在的词", "reason": "hallucinated word filtered out"},
                 ],
             ):
            with self.app.test_request_context(
                json=payload,
                headers={"Authorization": "Bearer secret-token-123"},
                method="POST",
            ):
                resp, status, _ = main.update_review_time(flask.request)
                self.assertEqual(status, 200)
                data = resp.get_json()
                self.assertTrue(data["success"])
                self.assertTrue(data["needsConfirm"])
                self.assertFalse(data["created"])
                self.assertEqual(data["simplified"], "暴饮")
                self.assertEqual(len(data["matches"]), 1)
                self.assertEqual(data["matches"][0]["id"], "doc_binge")
                self.assertEqual(data["matches"][0]["simplified"], "暴饮暴食")

        # Must NOT have created a second document yet
        self.assertEqual(list(fake_db.store.keys()), ["doc_binge"])

    def test_force_true_creates_new_doc_despite_near_match(self):
        fake_db = FakeDB({
            "doc_binge": {"simplified": "暴饮暴食", "mandarin": "旧例句", "cantonese": ""},
        })
        payload = {
            "action": "add_vocab",
            "word": "暴饮",
            "language": "mandarin",
            "sentence": "压力大的时候容易暴饮",
            "force": True,
        }
        with patch.object(main, "_expected_ext_token", return_value="secret-token-123"), \
             patch.object(main, "db", fake_db), \
             patch.object(main, "_utcnow", return_value=self.now), \
             patch.object(main, "_llm_near_matches") as llm_mock:
            with self.app.test_request_context(
                json=payload,
                headers={"Authorization": "Bearer secret-token-123"},
                method="POST",
            ):
                resp, status, _ = main.update_review_time(flask.request)
                self.assertEqual(status, 200)
                data = resp.get_json()
                self.assertTrue(data["created"])
                self.assertNotIn("needsConfirm", data)
                llm_mock.assert_not_called()

        self.assertEqual(len(fake_db.store), 2)

    def test_target_doc_id_updates_chosen_existing_entry_without_duplicating(self):
        old_ts = datetime(2025, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
        fake_db = FakeDB({
            "doc_binge": {
                "simplified": "暴饮暴食",
                "mandarin": "旧例句",
                "cantonese": "",
                "mastered_mandarin": True,
                "nextReviewMandarin": old_ts,
                "srsMandarin": {"state": "review", "step": 0, "ivl": 10, "ease": 2.4, "reps": 3, "lapses": 0},
            },
        })
        payload = {
            "action": "add_vocab",
            "targetDocId": "doc_binge",
            "word": "暴饮",
            "language": "mandarin",
            "sentence": "我在沉沦的时候暴饮暴食",
            "translation": "I binged on food while sinking into despair.",
            "sourceUrl": "https://www.youtube.com/watch?v=3alTg3i7sw0",
            "sourceTitle": "The Idle Beauty",
        }
        with patch.object(main, "_expected_ext_token", return_value="secret-token-123"), \
             patch.object(main, "db", fake_db), \
             patch.object(main, "_utcnow", return_value=self.now), \
             patch.object(main, "_llm_near_matches") as llm_mock:
            with self.app.test_request_context(
                json=payload,
                headers={"Authorization": "Bearer secret-token-123"},
                method="POST",
            ):
                resp, status, _ = main.update_review_time(flask.request)
                self.assertEqual(status, 200)
                data = resp.get_json()
                self.assertFalse(data["created"])
                self.assertTrue(data["updatedExisting"])
                self.assertEqual(data["id"], "doc_binge")
                self.assertEqual(data["simplified"], "暴饮暴食")
                llm_mock.assert_not_called()

        self.assertEqual(list(fake_db.store.keys()), ["doc_binge"])
        saved = fake_db.store["doc_binge"]
        self.assertEqual(saved["mandarin"], "我在沉沦的时候暴饮暴食")
        self.assertFalse(saved["mastered_mandarin"])
        self.assertEqual(saved["nextReviewMandarin"], self.now)
        self.assertEqual(saved["srsMandarin"]["state"], "learning")
        self.assertEqual(saved["srsMandarin"]["ease"], 2.4)
        self.assertEqual(saved["sourceMandarin"]["translation"], "I binged on food while sinking into despair.")

    def test_exact_match_skips_llm_near_match_call(self):
        fake_db = FakeDB({
            "doc_1": {"simplified": "沉沦", "mandarin": "旧", "cantonese": ""},
        })
        with patch.object(main, "_expected_ext_token", return_value="secret-token-123"), \
             patch.object(main, "db", fake_db), \
             patch.object(main, "_utcnow", return_value=self.now), \
             patch.object(main, "_llm_near_matches") as llm_mock:
            with self.app.test_request_context(
                json={"action": "add_vocab", "word": "沉淪", "language": "mandarin", "sentence": "新句"},
                headers={"Authorization": "Bearer secret-token-123"},
                method="POST",
            ):
                resp, status, _ = main.update_review_time(flask.request)
                self.assertEqual(status, 200)
                self.assertFalse(resp.get_json()["created"])
                llm_mock.assert_not_called()

    def test_preview_and_grade_include_server_now_matching_interval(self):
        fake_db = FakeDB({
            "doc_1": {"simplified": "空难", "mandarin": "例句", "cantonese": ""},
        })
        with patch.object(main, "db", fake_db):
            with self.app.test_request_context(
                json={"docId": "doc_1", "language": "mandarin", "preview": True},
                method="POST",
            ):
                resp, status, _ = main.evaluate_answer(flask.request)
                self.assertEqual(status, 200)
                data = resp.get_json()
                self.assertIn("serverNow", data)
                diff_good = data["options"]["good"]["seconds"] - data["serverNow"]["seconds"]
                diff_hard = data["options"]["hard"]["seconds"] - data["serverNow"]["seconds"]
                self.assertEqual(diff_good, 600)
                self.assertEqual(diff_hard, 330)

            with self.app.test_request_context(
                json={"docId": "doc_1", "language": "mandarin", "grade": "hard"},
                method="POST",
            ):
                resp, status, _ = main.evaluate_answer(flask.request)
                self.assertEqual(status, 200)
                data = resp.get_json()
                self.assertIn("serverNow", data)
                self.assertEqual(data["nextReview"]["seconds"] - data["serverNow"]["seconds"], 330)


if __name__ == "__main__":
    unittest.main()
