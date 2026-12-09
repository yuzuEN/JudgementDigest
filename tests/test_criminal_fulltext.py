import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from retrieval import criminal as retrieval_criminal
from retrieval.criminal_fulltext import build, mask_by_parties, name_document_frequency, party_lists, third_parties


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

    def test_third_party_cannot_cut_into_a_party_name(self):
        # 人名辨識的「金歸林」比被告「林妙賢」先出現：被告要先換，第三人換不到
        out = mask_by_parties("賭金歸林妙賢所有。", {"被告": ["林妙賢"]}, ["金歸林"])
        self.assertEqual(out, "賭金歸【被告】所有。")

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


class TestThirdParties(unittest.TestCase):
    def test_ner_names_except_parties_and_common_words(self):
        text = "被告王大明施用海洛因，被害人陳小華、證人林美玉到庭，王大明之辯護人李律君。"
        parties = {"被告": ["王大明"], "自訴人": [], "代理人": ["李律君"]}
        # 人名辨識的結果裡有當事人、當事人名字的一部分、開頭是常見詞的「施用海」、兩個字的一般詞
        names = ["王大明", "王大", "李律君", "陳小華", "林美玉", "施用海", "周遭", "林小", "甲基安", "海洛因", "江湖味"]
        # 「江湖味」字面上像名字（江是姓），要靠出現件數擋：allowed 只放出現件數少的名字
        got = third_parties(names, text, parties, allowed={"陳小華", "林美玉"})
        self.assertEqual(got, ["陳小華", "林美玉"])
        self.assertIn("江湖味", third_parties(names, text, parties))
        out = mask_by_parties(text, parties, got)
        self.assertEqual(out, "被告【被告】施用海洛因，被害人【關係人1】、證人【關係人2】到庭，【被告】之辯護人【代理人】。")


class TestCandidateNames(unittest.TestCase):
    def test_four_char_results_glued_to_words_are_dropped(self):
        from retrieval.criminal_fulltext import candidate_names
        got = candidate_names(["許王欽訴", "郭文忠達", "孫高宇慶", "歐陽志明", "黎氏映雪", "陳小華", "林小", "海洛因", "楊大哥"])
        self.assertEqual(sorted(got), sorted(["歐陽志明", "黎氏映雪", "陳小華"]))


class TestGlued(unittest.TestCase):
    def test_names_glued_to_function_words_are_dropped(self):
        from retrieval.criminal_fulltext import candidate_names
        got = candidate_names(["賀所騎", "于浩所", "吳有因", "劉因民", "吳之佑", "侯永為"])
        self.assertEqual(sorted(got), sorted(["劉因民", "吳之佑", "侯永為"]))


class TestFixes(unittest.TestCase):
    RULES = [{"type": "fix", "name": "賀所騎", "replacement": "白鈞賀", "jid": "J1", "note": ""},
             {"type": "exclude", "name": "唐老大", "replacement": "", "jid": "", "note": ""}]

    def test_fix_only_for_its_judgment_and_exclude_everywhere(self):
        from retrieval.criminal_fulltext import apply_fixes
        self.assertEqual(apply_fixes(["賀所騎", "唐老大", "陳小華"], "J1", self.RULES), (["白鈞賀", "陳小華"], {"白鈞賀"}))
        self.assertEqual(apply_fixes(["賀所騎", "唐老大"], "J2", self.RULES), (["賀所騎"], set()))

    def test_fixed_name_is_masked_even_if_filters_would_drop_it(self):
        from retrieval.criminal_fulltext import apply_fixes
        text = "撞擊告訴人白鈞賀所騎乘機車，暱稱「唐老大」之人在場。"
        names, forced = apply_fixes(["賀所騎", "唐老大"], "J1", self.RULES)
        others = third_parties(names, text, {"被告": []}, allowed=set(), forced=forced)
        self.assertEqual(mask_by_parties(text, {}, others), "撞擊告訴人【關係人】所騎乘機車，暱稱「唐老大」之人在場。")

    def test_repo_rule_file_loads(self):
        from retrieval.criminal_fulltext import load_fixes
        rules = load_fixes()
        self.assertTrue(any(r["type"] == "fix" and r["replacement"] == "白鈞賀" for r in rules))
        self.assertTrue(any(r["type"] == "exclude" and r["name"] == "唐老大" for r in rules))

    def test_bad_rule_is_rejected(self):
        from retrieval.criminal_fulltext import load_fixes
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fixes.tsv"
            path.write_text("type\tname\treplacement\tjid\tnote\nfix\t賀所騎\t\t\t\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                load_fixes(path)


class TestOfficers(unittest.TestCase):
    TEXT = ("本案經檢察官黃彥翔提起公訴，檢察官毛麗雅到庭執行職務。證人陳小華到庭。\n"
            "中 華 民 國 112 年 12 月 28 日\n"
            "刑事第十二庭 審判長法 官 張瑞德\n"
            "法 官 李依\n達\n"
            "以上正本證明與原本無異。\n"
            "書記官 鄭瓊琳\n"
            "通譯 林美玉　王大同\n")

    def test_titles_and_signature(self):
        from retrieval.criminal_fulltext import officer_names
        names = ["黃彥翔", "毛麗雅", "陳小華", "張瑞德", "李依達", "鄭瓊琳", "林美玉", "王大同"]
        got = officer_names(self.TEXT, names, {"被告": []})
        self.assertEqual(got, {"檢察官": ["黃彥翔", "毛麗雅"], "法官": ["張瑞德", "李依達"], "書記官": ["鄭瓊琳"],
                               "通譯": ["林美玉"], "司法人員": ["王大同"]})

    def test_officer_tags_and_numbering(self):
        from retrieval.criminal_fulltext import officer_names
        names = ["黃彥翔", "毛麗雅", "陳小華", "張瑞德", "李依達", "鄭瓊琳"]
        officers = officer_names(self.TEXT, names, {"被告": []})
        out = mask_by_parties(self.TEXT, {}, ["陳小華"], officers)
        self.assertIn("本案經檢察官【檢察官1】提起公訴，檢察官【檢察官2】到庭", out)
        self.assertIn("審判長法 官 【法官1】", out)
        self.assertIn("法 官 【法官2】", out)
        self.assertIn("書記官 【書記官】", out)
        self.assertIn("證人【關係人】到庭", out)
        self.assertNotIn("【關係人1】", out)

    def test_signature_and_prosecutor_sentence_without_ner(self):
        # 人名辨識漏掉署名區的名字時，照判決的固定格式找：署名行、「檢察官X提起公訴」
        from retrieval.criminal_fulltext import officer_names
        got = officer_names(self.TEXT, [], {"被告": []})
        self.assertEqual(got, {"檢察官": ["黃彥翔", "毛麗雅"], "法官": ["張瑞德"], "書記官": ["鄭瓊琳"]})

    def test_spaced_presiding_judge_title(self):
        from retrieval.criminal_fulltext import officer_names
        self.assertEqual(officer_names("刑事第五庭 審 判 長法 官 胡堅勤\n", [], {"被告": []}), {"法官": ["胡堅勤"]})

    def test_signature_name_with_spaces_between_characters(self):
        from retrieval.criminal_fulltext import officer_names
        text = "書記官 何惠文\n書 記 官 黃 郁 頻\n"
        officers = officer_names(text, [], {"被告": []})
        self.assertEqual(officers, {"書記官": ["何惠文", "黃郁頻"]})
        self.assertEqual(mask_by_parties(text, {}, [], officers), "書記官 【書記官1】\n書 記 官 【書記官2】\n")

    def test_parties_are_not_officers(self):
        from retrieval.criminal_fulltext import officer_names
        self.assertEqual(officer_names("法 官 張瑞德", ["張瑞德"], {"被告": ["張瑞德"]}), {})


class TestAllowedNames(unittest.TestCase):
    def test_frequent_names_and_common_word_prefixes_are_dropped(self):
        from retrieval.criminal_fulltext import allowed_names
        df = {"陳建宏": 3, "周遭如": 1, "陳國中": 2541, "陳建": 2150, "周遭": 1477, "陳國": 3000}
        prefix_name_docs = {"陳建": 2075, "周遭": 2, "陳國": 2000}
        self.assertEqual(allowed_names({"陳建宏", "周遭如", "陳國中"}, df, prefix_name_docs), {"陳建宏"})


class TestDocumentFrequency(unittest.TestCase):
    def test_counts_documents_across_line_breaks(self):
        df = name_document_frequency({"陳小華", "林美玉"}, ["陳小\n華到庭，陳小華", "林美玉", "無關"])
        self.assertEqual(df, {"陳小華": 1, "林美玉": 1})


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
            # 加人名辨識：辨識到、不是當事人的名字換成【關係人】；少了某件的辨識結果時不建
            ner = root / "ner.jsonl"
            ner.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in [
                {"jid": "A", "row": 0, "names": ["王大明", "李小龍"]}, {"jid": "B", "row": 1, "names": []}]),
                encoding="utf-8")
            with self.assertRaises(SystemExit):
                build(raw, src, root / "v2_ckip_missing", ner)
            with open(ner, "a", encoding="utf-8") as f:
                f.write("\n" + json.dumps({"jid": "C", "row": 9, "names": []}))
            with closing(sqlite3.connect(raw)) as con:
                con.execute("UPDATE full_text_raw SET text = text || '證人李小龍到庭。' WHERE row = 0")
                con.commit()
            got = build(raw, src, root / "v2_ckip", ner)
            self.assertEqual(got["with_third_party"], 1)
            with closing(sqlite3.connect(root / "v2_ckip" / "cases.sqlite")) as con:
                text = con.execute("SELECT text FROM full_text WHERE row = 0").fetchone()[0]
            self.assertEqual(text, "【被告】前因施用毒品案件，少年施用海洛因。證人【關係人】到庭。")
            meta = json.loads((root / "v2_ckip" / "meta.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["name"], "retrieval_criminal_v2_ckip")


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
