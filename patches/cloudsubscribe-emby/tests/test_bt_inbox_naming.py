from isolated_package import load_module
from unittest import TestCase

bt = load_module("utils.bt_naming")
logs = load_module("utils.scan_lifecycle")


def test_bt_title_and_evidenced_sgnb_number():
    source = "001.[异形：契约 Alien - Covenant 2017][4K][DIY菜单修改 次国 简繁英][SGNB@CHD-24802].iso"
    prefix = bt.identity_prefix("异形：契约", "Alien: Covenant", "2017")
    result = bt.render(source, prefix, {"tags": ["2160p"], "notes": ["次国", "简繁英", "菜修"]})
    assert result == "异形.契约.Alien.Covenant.2017.2160p-[SGNB.次国.简繁英.菜修].iso"
    assert bt.render(source, prefix, {"tags": ["2160p"], "notes": ["次国", "简繁英", "菜修"]}, team="SGNB@CHD-24802") == result
    with TestCase().assertRaises(bt.NamingRejected):
        bt.render(source, prefix, {"tags": ["2160p"], "notes": ["第1部"]})


def test_bt_explicit_number_disc_and_english_hyphens():
    source = "蜘蛛侠 2023 SGNB第280部 4K Disc2 简繁英 ISO.iso"
    prefix = bt.identity_prefix("蜘蛛侠：纵横宇宙", "Spider-Man: Across the Spider-Verse", 2023)
    assert prefix == "蜘蛛侠.纵横宇宙.Spider-Man.Across.the.Spider-Verse.2023"
    result = bt.render(source, prefix, {"tags": ["2160p"], "notes": ["简繁英"]})
    assert result.endswith("2160p.Disc2-[SGNB.第280部.简繁英].iso")
    assert bt.is_standard(result, prefix)


def test_bt_rejects_invented_parameter_and_invalid_json():
    source = "Movie.2020.4K.iso"
    with TestCase().assertRaises(bt.NamingRejected):
        bt.render(source, "电影.Movie.2020", {"tags": ["HEVC"], "notes": []})
    with TestCase().assertRaises(bt.NamingRejected):
        bt.parse_choices("not json")
    with TestCase().assertRaises(bt.NamingRejected):
        bt.identity_prefix("电影", "", 2020)


def test_inbox_log_scope_separate(tmp_path):
    archive = logs.ScanLog(tmp_path, "inbox")
    progress = logs.ScanProgress(archive=archive)
    progress.file("ai_named", ("Drive-115", "转存目录", "old.iso"), ("Drive-115", "电影", "new.iso"))
    archive.close()
    assert len(logs.log_history(tmp_path, "inbox")) == 1
    assert logs.log_history(tmp_path, "scan") == []
    assert logs.log_page(tmp_path, "inbox", archive.id)["events"][0]["kind"] == "ai_named"
    with TestCase().assertRaises(ValueError):
        logs.log_page(tmp_path, "naming", archive.id)
