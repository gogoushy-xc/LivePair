"""单文件实况漏检（Ultra HDR GainMap / 华为 LIVE_）与 VLM 屏摄纠偏回归测试。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import vision
from app.ai import vlm
from app.config import Config, LABEL_SCREENSHOT, LABEL_SELF, LABEL_WEB
from app.db import Database
from app.media import probe
from app.pipeline import Pipeline
from tests import make_fixtures


class _FakeExifTool:
    available = True

    def __init__(self, tags_by_path: dict[str, dict]) -> None:
        self._tags = tags_by_path

    def probe(self, paths: list[str]) -> dict[str, dict]:
        return {p: self._tags.get(p, {}) for p in paths}


class TestMotionAndScreenPhotoFixes(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.fx_dir = Path(cls.tmp.name) / "fx"
        cls.fx = make_fixtures.build(cls.fx_dir)
        cls.sample_mp4 = cls.fx["video"].read_bytes()
        cls.sample_jpg = cls.fx["photo_exif"].read_bytes()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def test_ultra_hdr_gainmap_plus_motionphoto_xmp_parses_video_not_gainmap(self) -> None:
        """OPPO Find X8 / Ultra HDR：Primary + GainMap + MotionPhoto + 尾部 jxrs 不得误取 GainMap 长度。"""
        gainmap = b"\xff\xd8" + b"\x00" * 5000 + b"\xff\xd9"
        footer = b'{"name":"watermark.device"}\x00jxrs\x8b\x00\x00\x00'
        mp4 = self.sample_mp4
        item_len = len(mp4) + len(footer)
        xmp = (
            '<x:xmpmeta xmlns:x="adobe:ns:meta/">'
            '<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
            '<rdf:Description rdf:about="" '
            'xmlns:GCamera="http://ns.google.com/photos/1.0/camera/" '
            'xmlns:OpCamera="http://ns.oplus.com/photos/1.0/camera/" '
            'xmlns:Container="http://ns.google.com/photos/1.0/container/" '
            'xmlns:Item="http://ns.google.com/photos/1.0/container/item/" '
            f'GCamera:MotionPhoto="1" OpCamera:VideoLength="{len(mp4)}">'
            '<Container:Directory><rdf:Seq>'
            '<rdf:li rdf:parseType="Resource"><Container:Item '
            'Item:Mime="image/jpeg" Item:Semantic="Primary" Item:Length="0" Item:Padding="0"/></rdf:li>'
            '<rdf:li rdf:parseType="Resource"><Container:Item '
            f'Item:Mime="image/jpeg" Item:Semantic="GainMap" Item:Length="{len(gainmap)}" Item:Padding="0"/></rdf:li>'
            '<rdf:li rdf:parseType="Resource"><Container:Item '
            f'Item:Mime="video/mp4" Item:Semantic="MotionPhoto" Item:Length="{item_len}"/></rdf:li>'
            '</rdf:Seq></Container:Directory>'
            '</rdf:Description></rdf:RDF></x:xmpmeta>'
        ).encode("utf-8")

        blob = self.sample_jpg + xmp + gainmap + mp4 + footer
        expected_off = len(self.sample_jpg) + len(xmp) + len(gainmap)

        off, length = probe.find_motion_photo(blob, len(blob))
        self.assertEqual(off, expected_off)
        self.assertEqual(length, item_len)
        self.assertEqual(blob[off + 4:off + 8], b"ftyp")

        # 即便只有 VideoLength（不包含尾部 jxrs），也应靠 ftyp 对齐到准确起始偏移
        xmp_vl_only = (
            '<x:xmpmeta><rdf:RDF><rdf:Description '
            f'GCamera:MotionPhoto="1" OpCamera:VideoLength="{len(mp4)}">'
            '</rdf:Description></rdf:RDF></x:xmpmeta>'
        ).encode("utf-8")
        blob2 = self.sample_jpg + xmp_vl_only + mp4 + footer
        off2, _len2 = probe.find_motion_photo(blob2, len(blob2))
        self.assertEqual(off2, len(self.sample_jpg) + len(xmp_vl_only))

    def test_huawei_live_trailer_detected_in_find_and_probe_many(self) -> None:
        """华为 LIVE_<len> 尾标在自研探测和 ExifTool probe_many 主路径下都能检出单文件实况。"""
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "IMG_20180401_BLA-L29.jpg"
            # 构造 >= 512KB 的华为单文件实况
            pad = b"\x00" * (520 * 1024)
            mp4 = self.sample_mp4
            footer = f"668:527             LIVE_{len(mp4):<15d}".encode("ascii")
            self.assertEqual(len(footer), 40)
            blob = self.sample_jpg + pad + mp4 + footer
            p.write_bytes(blob)

            expected_off = len(self.sample_jpg) + len(pad)
            off, length = probe.find_motion_photo(blob, len(blob))
            self.assertEqual(off, expected_off)
            self.assertEqual(length, len(mp4))

            # ExifTool 没返回任何 MotionPhoto 标签时，probe_many 仍应靠尾标触发 _fill_embedded
            fake_et = _FakeExifTool({
                str(p): {
                    "Make": "HUAWEI",
                    "Model": "BLA-L29",
                    "ImageWidth": 2448,
                    "ImageHeight": 3264,
                    "DateTimeOriginal": "2018:04:01 13:32:23",
                }
            })
            res = probe.probe_many([p], et=fake_et)[str(p)]
            self.assertEqual(res.motion_offset, expected_off)
            self.assertEqual(res.motion_length, len(mp4))
            self.assertGreater(res.duration, 1.0)

    def test_refresh_missed_motion_photos_and_pair_recovery(self) -> None:
        """旧库中 motion_offset=0 的 OPPO Ultra HDR 与华为 LIVE_ 照片，点重新配对即可免重扫捞回。"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db = Database(root / "lib.db")
            cfg = Config(root / "cfg.json")
            try:
                # 1. OPPO Find X8 Ultra HDR 单文件实况
                p_oppo = root / "oppo.jpg"
                gainmap = b"\xff\xd8" + b"\x00" * 2048 + b"\xff\xd9"
                footer = b'{"name":"watermark"}\x00jxrs\x8b\x00\x00\x00'
                item_len = len(self.sample_mp4) + len(footer)
                xmp = (
                    '<x:xmpmeta><rdf:RDF><rdf:Description GCamera:MotionPhoto="1">'
                    '<Container:Directory><rdf:Seq>'
                    '<rdf:li><Container:Item Item:Semantic="Primary" Item:Length="0"/></rdf:li>'
                    f'<rdf:li><Container:Item Item:Semantic="GainMap" Item:Length="{len(gainmap)}"/></rdf:li>'
                    f'<rdf:li><Container:Item Item:Semantic="MotionPhoto" Item:Length="{item_len}"/></rdf:li>'
                    '</rdf:Seq></Container:Directory></rdf:Description></rdf:RDF></x:xmpmeta>'
                ).encode("utf-8")
                p_oppo.write_bytes(self.sample_jpg + xmp + gainmap + self.sample_mp4 + footer)

                # 2. 华为 BLA-L29 单文件实况
                p_hw = root / "huawei.jpg"
                hw_footer = f"668:527             LIVE_{len(self.sample_mp4):<15d}".encode("ascii")
                p_hw.write_bytes(self.sample_jpg + (b"\x00" * (520 * 1024)) + self.sample_mp4 + hw_footer)

                # 3. 华为普通静态图（不应误判）
                p_hw_static = root / "huawei_static.jpg"
                p_hw_static.write_bytes(self.sample_jpg + (b"\x00" * (520 * 1024)))

                for p, make, model, ml in [
                    (p_oppo, "OPPO", "OPPO Find X8", len(self.sample_mp4)),
                    (p_hw, "HUAWEI", "BLA-L29", 0),
                    (p_hw_static, "HUAWEI", "BLA-L29", 0),
                ]:
                    db.x(
                        "INSERT INTO files(path,dir,name,ext,size,mtime,kind,width,height,make,model,device,"
                        "motion_offset,motion_length,status,placed,engine_version) "
                        "VALUES(?,?,?,?,?,?, 'photo', 1600, 1200, ?,?,?, 0, ?, 'ok', 0, 'v1')",
                        (str(p), str(root), p.name, ".jpg", p.stat().st_size, 1.0, make, model, model, ml),
                    )

                pipe = Pipeline(cfg, db)
                st = pipe.pair(visual=False)
                self.assertIn("补检单文件实况 2 张", st.text)

                pairs = db.q("SELECT tier, decision FROM live_pairs ORDER BY id")
                self.assertEqual(len(pairs), 2)
                self.assertTrue(all(r["tier"] == "single" and r["decision"] == "pending" for r in pairs))
            finally:
                db.close()

    def test_vlm_decide_fixes_screen_photo_contradiction_without_breaking_real_screenshots(self) -> None:
        """ui=True 但 why 明确写明屏摄实拍时纠偏为拍摄文件；正常截图保持 screenshot。"""
        lab1, conf1, ev1 = vlm.decide(
            {"ui": True, "caption": False, "kind": "随手拍照片", "confident": True, "why": "手机实拍电脑屏幕"},
            decisive=True,
        )
        self.assertEqual(lab1, LABEL_SELF)
        self.assertGreaterEqual(conf1, 0.80)
        self.assertIn("屏摄纠偏", ev1)

        lab2, _, _ = vlm.decide(
            {"ui": True, "caption": False, "kind": "其他", "confident": True, "why": "电脑屏幕PPT界面实拍"},
            decisive=True,
        )
        self.assertEqual(lab2, LABEL_SELF)

        # 真正截图即使模型把 kind 错写成随手拍照片，也不应被误改
        lab3, _, ev3 = vlm.decide(
            {"ui": True, "caption": False, "kind": "随手拍照片", "confident": True, "why": "手机屏幕截图"},
            decisive=True,
        )
        self.assertEqual(lab3, LABEL_SCREENSHOT)
        self.assertNotIn("屏摄纠偏", ev3)

    def test_correct_rules_fixes_existing_screen_photos_and_preserves_vlm_jpg_and_user_labels(self) -> None:
        """规则校正：修正旧库屏摄自相矛盾行、保护手动决定、且不覆盖 VLM 已判的屏幕尺寸 JPG。"""
        with tempfile.TemporaryDirectory() as td:
            db = Database(Path(td) / "lib.db")
            try:
                rows = [
                    # 1. 旧库屏摄误判 -> 应改回 selfshot
                    ("p1.jpg", ".jpg", 1920, 1080, LABEL_SCREENSHOT, "engine",
                     "界面有 · 配字无 · 随手拍照片 · 手机实拍电脑屏幕（模型判定）", "qwen3.5:4b"),
                    # 2. 旧库真截图 -> 保持 screenshot
                    ("p2.jpg", ".jpg", 1080, 2280, LABEL_SCREENSHOT, "engine",
                     "界面有 · 配字无 · 随手拍照片 · 手机屏幕截图（模型判定）", "qwen3.5:4b"),
                    # 3. 手动标为 screenshot 的屏摄 -> 绝不覆盖用户决定
                    ("p3.jpg", ".jpg", 1920, 1080, LABEL_SCREENSHOT, "user",
                     "界面有 · 配字无 · 随手拍照片 · 手机实拍电脑屏幕（模型判定）", "qwen3.5:4b"),
                    # 4. VLM 判为 web 的全面屏 JPG 壁纸 -> 在 Ollama 引擎下不得被硬规则覆盖回 screenshot
                    ("p4.jpg", ".jpg", 1179, 2556, LABEL_WEB, "engine",
                     "界面无 · 配字无 · 插画设计稿 · 手机壁纸（模型判定）", "qwen3.5:4b"),
                ]
                fids = []
                for name, ext, w, h, lab, src, ev, eng in rows:
                    fid = db.x(
                        "INSERT INTO files(path,dir,name,ext,size,mtime,kind,width,height,status,placed,engine_version) "
                        "VALUES(?,?,?,?,1000,1.0,'photo',?,?,'ok',0,'v1')",
                        (str(Path(td) / name), td, name, ext, w, h),
                    )
                    db.x(
                        "INSERT INTO labels(file_id,label,confidence,source,evidence,engine,updated_at) "
                        "VALUES(?,?,0.9,?,?,?,'2026-12-02 03:00:00')",
                        (fid, lab, src, ev, eng),
                    )
                    fids.append(fid)

                res = vision.correct_rules(db, engine_name="qwen3.5:4b")
                self.assertEqual(res["changed"], 1)

                got = {r["file_id"]: dict(r) for r in db.q("SELECT * FROM labels")}
                self.assertEqual(got[fids[0]]["label"], LABEL_SELF)
                self.assertIn("屏摄纠偏", got[fids[0]]["evidence"])
                self.assertEqual(got[fids[0]]["engine"], "qwen3.5:4b")
                self.assertEqual(got[fids[1]]["label"], LABEL_SCREENSHOT)
                self.assertEqual(got[fids[2]]["label"], LABEL_SCREENSHOT)
                self.assertEqual(got[fids[3]]["label"], LABEL_WEB)

                # 幂等：再跑一次 changed 应为 0
                res2 = vision.correct_rules(db, engine_name="qwen3.5:4b")
                self.assertEqual(res2["changed"], 0)
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
