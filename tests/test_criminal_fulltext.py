import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from retrieval import criminal as retrieval_criminal
from retrieval.criminal_fulltext import build, mask_by_parties, party_lists


def raw_row(**kw):
    row = {"criminals": "[]", "defendant": "", "defendant_agent": "", "plaintiff_agent": "", "party_roles": ""}
    row.update(kw)
    return row


class TestPartyLists(unittest.TestCase):
    def test_roles_from_fields(self):
        got = party_lists(raw_row(criminals='["邱韻姍"]', defendant="邱韻姍", defendant_agent="周村來；周元培",
                                  plaintiff_agent="楊文書；自訴代理人 宋明政",
                                  party_roles="自訴人：元豊股份有限公司；被告：邱韻姍"))
        self.assertEqual(got, {"被告": ["邱韻姍"], "自訴人": ["元豊股份有限公司"],
                               "代理人": ["周村來", "周元培", "楊文書", "宋明政"]})

    def test_prosecutors_masked_names_and_role_words_are_skipped(self):
        got = party_lists(raw_row(criminals='["王 韡", "甲○○"]', defendant="王 韡、林大華",
                                  plaintiff_agent="被告兼下一人",
                                  party_roles="公訴人：臺灣臺北地方檢察署檢察官；被告：王 韡"))
        self.assertEqual(got, {"被告": ["王韡", "林大華"], "自訴人": [], "代理人": []})


    def test_surname_only_field_uses_party_header(self):
        # 欄位解析錯誤只剩姓時，用判決開頭的當事人欄補全名；內文的其他人不受影響
        row = raw_row(criminals='["王"]', defendant="王",
                      text="臺灣某地方法院刑事判決\n被 告 王居財\n上列被告因案件，證人王小明到庭。")
        self.assertEqual(party_lists(row)["被告"], ["王居財"])


class TestMaskByParties(unittest.TestCase):
    def test_only_party_names_are_replaced(self):
        text = ("被告王大明施用第一級毒品海洛因，被害人施用海洛因後，證人陳小華到庭。"
                "王大明委任辯護人李律君。住處周遭並無他人，情節嚴重。")
        out = mask_by_parties(text, {"被告": ["王大明"], "代理人": ["李律君"]})
        self.assertEqual(out, "被告【被告】施用第一級毒品海洛因，被害人施用海洛因後，證人陳小華到庭。"
                              "【被告】委任辯護人【代理人】。住處周遭並無他人，情節嚴重。")
        self.assertNotIn("【關係人】", out)

    def test_several_defendants_are_numbered(self):
        out = mask_by_parties("王大明與林小美共同竊盜，林小美把風。", {"被告": ["王大明", "林小美"]})
        self.assertEqual(out, "【被告1】與【被告2】共同竊盜，【被告2】把風。")

    def test_names_split_by_line_wrap_or_spaces(self):
        out = mask_by_parties("被告陳小\n華竊取財物，被 告 王 韡到庭。", {"被告": ["陳小華", "王韡"]})
        self.assertEqual(out, "被告【被告1】竊取財物，被 告 【被告2】到庭。")

    def test_other_personal_data_still_masked(self):
        out = mask_by_parties("王大明（身分證統一編號：A123456789）", {"被告": ["王大明"]})
        self.assertNotIn("A123456789", out)
        self.assertIn("【被告】", out)


class TestBuild(unittest.TestCase):
    def test_build_copies_cases_and_index_and_masks_full_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src, out, raw = root / "v1", root / "v2", root / "raw.sqlite"
            src.mkdir()
            with closing(sqlite3.connect(src / "cases.sqlite")) as con:
                con.execute("CREATE TABLE cases (row INTEGER PRIMARY KEY, id INTEGER UNIQUE, case_number TEXT)")
                con.executemany("INSERT INTO cases VALUES (?, ?, ?)", [(0, 10, "甲"), (1, 11, "乙")])
                con.execute("CREATE TABLE full_text (row INTEGER PRIMARY KEY, text TEXT)")
                con.execute("INSERT INTO full_text VALUES (0, '【關係人】毒品')")
                con.commit()
            (src / "index.joblib").write_bytes(b"index")
            (src / "meta.json").write_text(json.dumps({"name": "retrieval_criminal_v1", "n_cases": 2}), encoding="utf-8")
            with closing(sqlite3.connect(raw)) as con:
                con.execute("CREATE TABLE full_text_raw (row INTEGER PRIMARY KEY, jid TEXT, case_number TEXT, text TEXT, "
                            "criminals TEXT, defendant TEXT, defendant_agent TEXT, plaintiff_agent TEXT, "
                            "party_roles TEXT, other_parties TEXT)")
                con.executemany("INSERT INTO full_text_raw VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", [
                    (0, "A", "甲", "王大明前因施用毒品案件，少年施用海洛因。", '["王大明"]', "王大明", "", "", "被告：王大明", ""),
                    (1, "B", "乙", "林小美竊盜。", '["林小美"]', "林小美", "", "", "被告：林小美", ""),
                    (9, "C", "丙", "不在 cases 裡", '["陳某某"]', "陳某某", "", "", "", "")])
                con.commit()
            got = build(raw, src, out)
            self.assertEqual((got["cases"], got["full_text"]), (2, 2))
            with closing(sqlite3.connect(out / "cases.sqlite")) as con:
                self.assertEqual(con.execute("SELECT row, id, case_number FROM cases ORDER BY row").fetchall(),
                                 [(0, 10, "甲"), (1, 11, "乙")])
                texts = dict(con.execute("SELECT row, text FROM full_text"))
            self.assertEqual(texts, {0: "【被告】前因施用毒品案件，少年施用海洛因。", 1: "【被告】竊盜。"})
            self.assertEqual((out / "index.joblib").read_bytes(), b"index")
            self.assertEqual(json.loads((out / "meta.json").read_text(encoding="utf-8"))["name"], "retrieval_criminal_v2")
            with self.assertRaises(SystemExit):        # 不覆蓋已有的資料夾
                build(raw, src, out)


class TestServingDir(unittest.TestCase):
    def test_prefers_v2_then_v1(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            self.assertEqual(retrieval_criminal.serving_dir(base).name, "retrieval_criminal_v1")
            (base / "retrieval_criminal_v1").mkdir()
            (base / "retrieval_criminal_v1" / "index.joblib").write_bytes(b"")
            self.assertEqual(retrieval_criminal.serving_dir(base).name, "retrieval_criminal_v1")
            (base / "retrieval_criminal_v2").mkdir()
            (base / "retrieval_criminal_v2" / "index.joblib").write_bytes(b"")
            self.assertEqual(retrieval_criminal.serving_dir(base).name, "retrieval_criminal_v2")


if __name__ == "__main__":
    unittest.main()
