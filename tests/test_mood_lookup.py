import gzip
import json
from pathlib import Path
import tempfile
import unittest

from mood_sync import blob_id, publish_mood


class LookupTest(unittest.TestCase):
    def test_revision_and_menu(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "mood-sync/lookup.gz"
            manifest = root / "mood-sync/index.json"
            rows = [{"id": 7, "title": "Ёж", "authors": ["Иван"], "fantlab_work_id": 15,
                     "fantlab_series_path": [{"id": 4}], "fantlab_genres": ["fantasy"]}]
            publish_mood(rows, root)
            first = path.read_bytes()
            tables = json.loads(gzip.decompress(first))
            self.assertEqual(tables["names"], ["еж иван"])
            self.assertEqual(tables["groups"], {"4": [0]})
            self.assertEqual(tables["masks"]["fantasy"], "AQ==")
            (root / "mood-menu.json").write_text(json.dumps(dict(version=1, genres=[
                dict(key="fantasy", label="Fantasy")], moods=[], presets=[])))
            publish_mood(rows, root)
            self.assertEqual(path.read_bytes(), first)
            rows[0]["title"] = "Other"
            publish_mood(rows, root)
            meta = json.loads(manifest.read_bytes())
            self.assertNotEqual(first, path.read_bytes())
            self.assertEqual(meta["lookup"]["blob"], blob_id(path.read_bytes()))
            self.assertEqual(meta["full"], json.loads(gzip.decompress(path.read_bytes()))["revision"])
