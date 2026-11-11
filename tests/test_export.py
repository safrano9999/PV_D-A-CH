import csv
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "functions"))
sys.path.insert(0, "/opt/safrano9999/PV_D-A-CH/functions")
from osm_export import OSMExport
from settings_store import atomic_toml, question_document, save_defaults


class Response:
    status_code = 200
    def __init__(self, value): self.value = value
    def __enter__(self): return self
    def __exit__(self, *_): pass
    def raise_for_status(self): pass
    def iter_content(self, _):
        encoded = json.dumps(self.value).encode()
        for offset in range(0, len(encoded), 23):
            yield encoded[offset:offset + 23]


class ExportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        env = patch.dict(os.environ, {"PV_DACH_OSM_EXPORT_DIR": self.temp.name, "PV_DACH_OVERPASS_URL": "http://overpass/api/interpreter"})
        env.start(); self.addCleanup(env.stop)

    def test_streamed_types_dedup_wildcards_and_csv_injection(self):
        elements = [
            {"type": "node", "id": 1, "lat": 48.14, "lon": 11.57, "tags": {"addr:street": "Test, Street", "addr:housenumber": "1", "addr:city": "=1+1"}},
            {"type": "way", "id": 1, "center": {"lat": 48.14, "lon": 11.57}, "tags": {"addr:housenumber": "2", "addr:postcode": "81371"}},
            {"type": "relation", "id": 1, "center": {"lat": 48.14, "lon": 11.57}, "tags": {"addr:housenumber": "3"}},
        ]
        with patch("osm_export.requests.post", return_value=Response({"elements": elements + elements[:1]})):
            result = OSMExport([48.13, 11.56, 48.15, 11.59], columns=["addr:*", "missing"]).run()
        self.assertEqual(result["rows"], 3)
        with Path(result["path"]).open() as handle: rows = list(csv.DictReader(handle))
        self.assertEqual(rows[0]["addr:street"], "Test, Street")
        self.assertEqual(rows[0]["addr:city"], "'=1+1")
        self.assertEqual(rows[0]["missing"], "")
        self.assertEqual({r["osm_type"] for r in rows}, {"node", "way", "relation"})
        with self.assertRaises(FileExistsError): OSMExport([48.13, 11.56, 48.15, 11.59]).run()

    def test_overpass_partial_result_is_not_published(self):
        with patch("osm_export.requests.post", return_value=Response({"elements": [], "remark": "runtime error: timed out"})):
            with self.assertRaises(RuntimeError): OSMExport([0, 0, 1, 1]).run()
        self.assertFalse((Path(self.temp.name) / "addresses.csv").exists())

    def test_complete_address_columns(self):
        keys = ["addr:housenumber", "addr:street", "addr:postcode", "addr:city"]
        full = dict(zip(keys, ["12a", "Main", "01234", "Town"]))
        rows = [{"type": "node", "id": i, "tags": tags} for i, tags in enumerate(
            [full, {**full, "addr:city": "  "}, {k: v for k, v in full.items() if k != "addr:street"}], 1)]
        export = OSMExport([0, 0, 1, 1], complete_columns=True)
        self.assertEqual(export.filters, dict.fromkeys(keys, "*"))
        with patch("osm_export.requests.post", return_value=Response({"elements": rows})):
            result = export.run()
        expected = ["addr:street", "addr:housenumber", "housenumber_appendix", "addr:postcode", "addr:city"]
        with Path(result["path"]).open(newline="") as handle:
            self.assertEqual(list(csv.reader(handle)), [expected, ["Main", "12", "a", "01234", "Town"]])
        self.assertEqual((result["columns"], result["rows"]), (expected, 1))

    def test_housenumber_projection(self):
        values = ["002/4", "3", "18 B", "Block A"]
        elements = [{"type": "node", "id": i, "tags": {"addr:housenumber": v}}
                    for i, v in enumerate(values, 1)]
        with patch("osm_export.requests.post", return_value=Response({"elements": elements})):
            for clear in (0, 1):
                result = OSMExport([0, 0, 1, 1], columns=["addr:*"], housenumber_clear=clear,
                                   output=f"projection-{clear}.csv").run()
                with Path(result["path"]).open(newline="") as handle:
                    rows = list(csv.DictReader(handle))
                if clear:
                    self.assertEqual([(r["addr:housenumber"], r["housenumber_appendix"]) for r in rows],
                                     [("002", "/4"), ("3", ""), ("18", "B"), ("", "Block A")])
                else:
                    self.assertNotIn("housenumber_appendix", result["columns"])
                    self.assertEqual([r["addr:housenumber"] for r in rows], values)
            result = OSMExport([0, 0, 1, 1], columns=["addr:street"], output="street.csv").run()
            self.assertNotIn("housenumber_appendix", result["columns"])

    def test_full_exports_only_selected_rows_and_keeps_optional_tags_sparse(self):
        base = {"addr:street":"Main", "addr:housenumber":"12a", "addr:postcode":"01234", "addr:city":"Town"}
        elements = [{"type":"node","id":1,"tags":{**base,"roof:shape":"gable","name":"=formula"}},
                    {"type":"node","id":2,"tags":{**base,"addr:housenumber":"2/4","building":"yes"}},
                    {"type":"node","id":3,"tags":{"addr:housenumber":"5","excluded":"yes"}}]
        with patch("osm_export.requests.post",return_value=Response({"elements":elements})):
            result=OSMExport([0,0,1,1],complete_columns=True,mode="full").run()
        with Path(result["path"]).open(newline="") as f:
            reader=csv.reader(f)
            self.assertEqual(next(reader),["addr:street","addr:housenumber","housenumber_appendix","addr:postcode","addr:city","building","name","roof:shape"])
            self.assertEqual(list(reader),[["Main","12","a","01234","Town","","'=formula","gable"],
                                           ["Main","2","/4","01234","Town","yes","",""]])

    def test_empty_result_has_headers(self):
        with patch("osm_export.requests.post", return_value=Response({"elements": []})):
            result = OSMExport([0, 0, 1, 1]).run()
        self.assertEqual(result["rows"], 0)
        self.assertIn("addr:street", Path(result["path"]).read_text())

    def test_input_boundaries(self):
        for bbox in ([0, 0, 0, 1], [0, 0, float("nan"), 1], [0, 0, 100, 1], [True, 0, 2, 1]):
            with self.assertRaises(ValueError): OSMExport(bbox)
        for name in ("../outside.csv", "/tmp/file.csv", "a.csv/../b", "name.txt"):
            with self.assertRaises(ValueError): OSMExport([0, 0, 1, 1], output=name)
        with self.assertRaises(ValueError): OSMExport([0, 0, 1, 1], columns="addr:*")
        with self.assertRaises(ValueError): OSMExport([0, 0, 1, 1], filters={})

    def test_symlink_is_not_overwritten(self):
        target = Path(self.temp.name) / "target"
        target.write_text("untouched")
        (Path(self.temp.name) / "addresses.csv").symlink_to(target)
        with self.assertRaises(FileExistsError): OSMExport([0, 0, 1, 1]).run()
        self.assertEqual(target.read_text(), "untouched")

    def test_query_values_are_data(self):
        value = '\"];out;node["name"="test'
        query = OSMExport([0, 0, 1, 1], filters={"name": value}).query()
        self.assertIn(json.dumps(value), query)

    def test_settings_round_trip_and_validation(self):
        import tomllib
        path = Path(self.temp.name) / "settings.toml"
        path.write_text('# keep comment\nlimit = 5\n[vision]\nmodel="old"\n[imagery]\nimage_size=768\n')
        model = 'quotes"\n[evil]\nvalue = "x'
        save_defaults(path, {"vision": {"model": model}, "imagery": {"image_size": 256}})
        data = tomllib.loads(path.read_text())
        self.assertEqual(data["vision"]["model"], model)
        self.assertNotIn("evil", data)
        self.assertIn("# keep comment", path.read_text())
        before = path.read_bytes()
        with self.assertRaises(ValueError): save_defaults(path, {"imagery": {"image_size": 1000000}})
        self.assertEqual(before, path.read_bytes())
        with self.assertRaises(ValueError): question_document([{"key": "x]; DROP TABLE x", "type": "string"}])


if __name__ == "__main__": unittest.main()
