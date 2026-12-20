"""实况配对新规则 + 防过拟合乱配 + 防规则互相踩脚回归测试。"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PIL import Image, ImageDraw  # noqa: E402

from app.analysis import livepair  # noqa: E402
from app.config import Config  # noqa: E402
from app.db import Database  # noqa: E402
from app.media import exiftool, hash as ihash, probe  # noqa: E402


def _make_textured_image(path: Path, size: tuple[int, int], seed: int = 1) -> None:
    """生成高信息量（非纯色）测试图，保证 dHash 通过 is_informative 检查。"""
    w, h = size
    im = Image.new("RGB", (w, h), (30, 40, 50))
    dr = ImageDraw.Draw(im)
    for i in range(12):
        x0 = ((i * 53 + seed * 37) % max(1, w - 40))
        y0 = ((i * 41 + seed * 29) % max(1, h - 40))
        x1 = min(w - 1, x0 + 35 + (i * 11) % 60)
        y1 = min(h - 1, y0 + 30 + (i * 13) % 50)
        color = (
            (50 + i * 19 + seed * 43) % 255,
            (80 + i * 23 + seed * 17) % 255,
            (110 + i * 29 + seed * 31) % 255,
        )
        dr.rectangle((x0, y0, x1, y1), fill=color)
    im.save(path, quality=92)


class TestLivePairV2Rules(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.cfg = Config(self.base / "config.json")
        self.cfg.set_target(str(self.base / "整理"))
        self.db = Database(self.base / "t.db")
        self._seq = 0

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def _ins(
        self,
        path: str,
        name: str,
        kind: str,
        *,
        w: int = 4032,
        h: int = 3024,
        dur: float = 0.0,
        taken: str = "",
        tz: int | None = None,
        still: int = 0,
        dev: str = "",
        sha: str = "",
        size: int | None = None,
        mtime: float = 1000.0,
        phash: str | None = None,
    ) -> int:
        if size is None:
            self._seq += 1
            size = 50000 + self._seq
        self.db.x(
            "INSERT INTO files(path,dir,name,ext,size,mtime,ctime,kind,status,"
            "width,height,duration,taken_at,tz_offset,has_still_image_time,device,sha256,phash) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                path, str(Path(path).parent), name, Path(name).suffix.lower(),
                size, mtime, mtime, kind, "ok",
                w, h, dur, taken, tz, still, dev, sha, phash,
            ),
        )
        return self.db.q1("SELECT id FROM files WHERE path=?", (path,))["id"]

    # ---------- 1. 元数据清洗 ----------
    def test_metadata_null_strip_livephotoauto_and_samsung_model(self) -> None:
        ef = exiftool.to_probe_fields({
            "Make": "vivo\x00\x00\x00",
            "Model": "vivo X80\x00\x00",
            "LivePhotoAuto": 1,
        })
        self.assertEqual(ef["make"], "vivo")
        self.assertEqual(ef["model"], "vivo X80")
        self.assertEqual(ef["device"], "vivo X80")
        self.assertTrue(ef["has_still_image_time"])

        ef_sam = exiftool.to_probe_fields({
            "Make": "samsung\x00",
            "SamsungModel": "SM-S9180\x00",
        })
        self.assertEqual(ef_sam["device"], "samsung SM-S9180")
        self.assertEqual(probe._clean_device("OPPO\x00\x00", "OPPO Find X8\x00"), "OPPO Find X8")

    # ---------- 2. 精确主干 vs (1) 副本不误报冲突；连拍仍进冲突 ----------
    def test_exact_stem_vs_copy_suffix_no_false_conflict(self) -> None:
        h_same = 0xA5A55A5AF00F0FF0
        p1 = self._ins("C:/a/LP_001.heic", "LP_001.heic", "photo", taken="2024-05-01 12:00:00", phash=ihash.to_hex(h_same))
        self._ins("C:/a/LP_001 (1).heic", "LP_001 (1).heic", "photo", taken="2024-05-01 12:00:00", phash=ihash.to_hex(h_same), size=50001)
        v1 = self._ins("C:/a/LP_001.mov", "LP_001.mov", "video", w=1440, h=1080, dur=2.5, taken="2024-05-01 12:00:01", still=1)

        with mock.patch.object(ihash, "video_frames", return_value=[h_same]):
            st = livepair.LivePairer(self.db, self.cfg, visual=True).run()

        self.assertEqual(st.conflict, 0, "精确主干 vs (1) 副本不应误判冲突")
        self.assertEqual(st.strong, 1)
        row = self.db.q1("SELECT * FROM live_pairs WHERE video_id=?", (v1,))
        self.assertEqual(row["photo_id"], p1)
        self.assertEqual(row["tier"], livepair.TIER_STRONG)

    def test_burst_same_scene_without_exact_stem_still_conflicts(self) -> None:
        h_same = 0xA5A55A5AF00F0FF0
        self._ins("C:/a/IMG_1001.heic", "IMG_1001.heic", "photo", taken="2024-05-01 12:00:00", phash=ihash.to_hex(h_same), size=50000)
        self._ins("C:/a/IMG_1002.heic", "IMG_1002.heic", "photo", taken="2024-05-01 12:00:01", phash=ihash.to_hex(h_same), size=50001)
        self._ins("C:/b/RANDOM_VID.mov", "RANDOM_VID.mov", "video", w=1440, h=1080, dur=2.5, taken="2024-05-01 12:00:00", still=1)

        with mock.patch.object(ihash, "video_frames", return_value=[h_same]):
            st = livepair.LivePairer(self.db, self.cfg, visual=True).run()

        self.assertEqual(st.conflict, 2, "无同名保护的连拍近似照片仍应进冲突档交人工")

    # ---------- 3. 跨时区整点余数排序修复（28800s 排在 28798s 前面） ----------
    def test_is_tz_effective_gap_tiebreaker(self) -> None:
        p_wrong = self._ins("C:/a/A.jpg", "A.jpg", "photo", taken="2022-09-24 19:09:08")
        p_exact = self._ins("C:/a/B.jpg", "B.jpg", "photo", taken="2022-09-24 19:09:10")
        v = self._ins("C:/b/V.mp4", "V.mp4", "video", w=1440, h=1080, dur=3.0, taken="2022-09-24 11:09:10")

        pairer = livepair.LivePairer(self.db, self.cfg, visual=False)
        photos = self.db.q("SELECT * FROM files WHERE kind='photo'")
        videos = self.db.q("SELECT * FROM files WHERE kind='video'")
        pairer._ts = {
            r["id"]: livepair._parse_dt(r["taken_at"]).timestamp()
            for r in list(photos) + list(videos)
        }
        idx = pairer._build_index(photos)
        cands = pairer._candidates(videos[0], idx, photos)
        self.assertEqual(cands[0][0]["id"], p_exact, "跨时区整点余数 0 秒的 B.jpg 必须排在余数 2 秒的 A.jpg 前面")
        self.assertEqual(cands[1][0]["id"], p_wrong)

    # ---------- 4. 安卓 4:3 照片 + 16:9 偏长视频（无同名、跨目录） ----------
    def test_android_long_lp_aspect_center_crop_and_no_false_positive_on_other_scene(self) -> None:
        p_img = self.base / "p_43.jpg"
        _make_textured_image(p_img, (400, 300), seed=7)
        # 模拟 16:9 视频帧：取 4:3 照片中心 16:9 区域（400x225）
        crop_im = Image.open(p_img).crop((0, 37, 400, 262))
        crop_hash = ihash.dhash_image(crop_im)
        self.assertTrue(ihash.is_informative(crop_hash))

        # 确认全图 dHash 与 16:9 中心裁剪确实差异较大，说明需要中心裁剪通道
        full_hash = ihash.dhash_file(p_img)
        self.assertGreater(ihash.hamming(full_hash, crop_hash), 0)

        p1 = self._ins(str(p_img), "P_ANDROID.jpg", "photo", w=4096, h=3072, taken="2022-11-12 17:56:00", dev="vivo\x00\x00 vivo X80\x00")
        v1 = self._ins("C:/other/V_ANDROID.mp4", "V_ANDROID.mp4", "video", w=1920, h=1080, dur=8.7, taken="2022-11-12 09:56:02", still=0, dev="vivo X80")
        # 另一段不同画面的 8.5 秒普通视频（时间也在附近）绝不能误配
        v_diff = self._ins("C:/other/V_OTHER.mp4", "V_OTHER.mp4", "video", w=1920, h=1080, dur=8.5, taken="2022-11-12 09:56:20", still=0)

        diff_hash = crop_hash ^ 0xFFFFFFFFFFFFFFFF  # 完全相反画面
        def fake_frames(path, count=7):
            return [crop_hash] if "V_ANDROID" in str(path) else [diff_hash]

        with mock.patch.object(ihash, "video_frames", side_effect=fake_frames):
            st = livepair.LivePairer(self.db, self.cfg, visual=True).run()

        row = self.db.q1("SELECT * FROM live_pairs WHERE video_id=?", (v1,))
        self.assertIsNotNone(row, "安卓 8.7 秒 4:3+16:9 实况应成功找回")
        self.assertEqual(row["photo_id"], p1)
        self.assertEqual(row["tier"], livepair.TIER_POSSIBLE, "无静帧轨无同名偏长视频应落入 possible 供确认")
        self.assertIsNone(self.db.q1("SELECT * FROM live_pairs WHERE video_id=?", (v_diff,)), "画面不同的 8.5 秒视频绝不能误配")
        self.assertEqual(st.unpaired_videos, 1)

    # ---------- 5. Pass 4 跨时间兜底：召回 + 四重防乱配门禁 ----------
    def test_pass4_recovers_cross_year_still_video_and_blocks_overfitting(self) -> None:
        h_target = 0x5A3C96C3A5693C5A   # 32 ones -> informative
        h_other = 0x0F0FF0F03333CCCC    # distant informative
        h_black = 0x0000000000000001    # low entropy -> MUST reject

        # 真实跨年实况（照片 2021 年，视频导出成 2025 年，含 has_still_image_time=1）
        # 同时放一个字节完全相同的 (1) 副本，验证 Pass 4 折叠后不会误报假冲突
        p_real = self._ins("C:/2021/IMG_2021.heic", "IMG_2021.heic", "photo", w=4032, h=3024, taken="2021-06-01 10:00:00", sha="same_sha", phash=ihash.to_hex(h_target))
        self._ins("C:/2021/IMG_2021 (1).heic", "IMG_2021 (1).heic", "photo", w=4032, h=3024, taken="2021-06-01 10:00:00", sha="same_sha", phash=ihash.to_hex(h_target))
        self._ins("C:/2022/OTHER.heic", "OTHER.heic", "photo", w=4032, h=3024, taken="2022-01-01 10:00:00", sha="other_sha", phash=ihash.to_hex(h_other))
        v_real = self._ins("C:/2025/EXPORT_1.mov", "EXPORT_1.mov", "video", w=1440, h=1080, dur=2.6, taken="2025-10-24 12:00:00", still=1)

        # 对抗 1：无 has_still_image_time 的普通短视频即使画面一模一样也不进 Pass 4
        p_norm = self._ins("C:/2020/P_NORM.jpg", "P_NORM.jpg", "photo", w=4032, h=3024, taken="2020-01-01 10:00:00", sha="norm_sha", phash=ihash.to_hex(0x13579BDF2468ACE0))
        v_norm = self._ins("C:/2025/NORMAL_3S.mp4", "NORMAL_3S.mp4", "video", w=1440, h=1080, dur=3.0, taken="2025-10-24 15:00:00", still=0)

        # 对抗 2：低信息量纯黑图+黑屏视频，即使 has_still_image_time=1 也被 is_informative 拦截
        self._ins("C:/2020/P_BLACK.heic", "P_BLACK.heic", "photo", w=4032, h=3024, taken="2020-02-02 10:00:00", sha="blk_sha", phash=ihash.to_hex(h_black))
        v_black = self._ins("C:/2025/V_BLACK.mov", "V_BLACK.mov", "video", w=1440, h=1080, dur=2.5, taken="2025-10-24 16:00:00", still=1)

        # 对抗 3：跨年视频撞上两张高度相似的不同照片（距离 2 和 4，margin=2 < 4）→ 必须进 conflict
        h_dup_a = 0x55AA55AA33CC33CC
        h_dup_b = h_dup_a ^ 0b1111  # 距 h_dup_a = 4；若视频帧距 a=2、距 b=2 → margin=0
        h_vid_mid = h_dup_a ^ 0b0011
        self._ins("C:/2019/SIM_A.heic", "SIM_A.heic", "photo", w=4032, h=3024, taken="2019-03-01 10:00:00", sha="sim_a", phash=ihash.to_hex(h_dup_a))
        self._ins("C:/2019/SIM_B.heic", "SIM_B.heic", "photo", w=4032, h=3024, taken="2019-03-01 10:00:02", sha="sim_b", phash=ihash.to_hex(h_dup_b))
        v_sim = self._ins("C:/2025/SIM_V.mov", "SIM_V.mov", "video", w=1440, h=1080, dur=2.5, taken="2025-10-24 17:00:00", still=1)

        def fake_frames(path, count=7):
            s = str(path)
            if "EXPORT_1" in s:
                return [h_target ^ 0b11]  # dist = 2
            if "NORMAL_3S" in s:
                return [0x13579BDF2468ACE0]
            if "V_BLACK" in s:
                return [h_black]
            if "SIM_V" in s:
                return [h_vid_mid]
            return []

        with mock.patch.object(ihash, "video_frames", side_effect=fake_frames):
            st = livepair.LivePairer(self.db, self.cfg, visual=True).run()

        r_real = self.db.q1("SELECT * FROM live_pairs WHERE video_id=?", (v_real,))
        self.assertIsNotNone(r_real, "跨年带静帧轨实况应由 Pass 4 找回")
        self.assertEqual(r_real["photo_id"], p_real)
        self.assertEqual(r_real["tier"], livepair.TIER_STRONG)

        self.assertIsNone(self.db.q1("SELECT * FROM live_pairs WHERE video_id=?", (v_norm,)), "无静帧轨普通短视频绝不能进 Pass 4")
        self.assertIsNone(self.db.q1("SELECT * FROM live_pairs WHERE video_id=?", (v_black,)), "低信息量纯黑帧绝不能在 Pass 4 撞衫")

        r_sim = self.db.q("SELECT * FROM live_pairs WHERE video_id=?", (v_sim,))
        self.assertEqual(len(r_sim), 2, "Pass 4 遇到两张近似照片必须进 conflict 交人工")
        self.assertTrue(all(r["tier"] == livepair.TIER_CONFLICT for r in r_sim))
        self.assertEqual(st.unpaired_videos, 2)  # v_norm + v_black

    # ---------- 6. 无时间匹配且无静帧轨的 8 秒普通视频保留 -10 惩罚 ----------
    def test_long_video_without_time_or_still_keeps_penalty(self) -> None:
        self._ins("C:/a/SAME_NAME.jpg", "SAME_NAME.jpg", "photo", taken="2020-01-01 10:00:00")
        v = self._ins("C:/a/SAME_NAME.mp4", "SAME_NAME.mp4", "video", w=1440, h=1080, dur=8.5, taken="2024-06-01 10:00:00", still=0)

        st = livepair.LivePairer(self.db, self.cfg, visual=False).run()
        self.assertIsNone(self.db.q1("SELECT * FROM live_pairs WHERE video_id=?", (v,)), "无时间匹配且无静帧轨的 8.5 秒视频不应仅靠同名强配")
        self.assertEqual(st.unpaired_videos, 1)

    # ---------- 7. ExifTool -stay_open 模式绝不能传 '--' 吞掉 -execute ----------
    def test_exiftool_probe_does_not_timeout_under_stay_open(self) -> None:
        import time
        from PIL import Image
        from app.media.exiftool import ExifTool

        et = ExifTool()
        if not et.available:
            self.skipTest("exiftool.exe 不可用")
        try:
            p = self.base / "et_fast_check.jpg"
            _make_textured_image(p, (64, 64))
            t0 = time.time()
            got = et.probe([p])
            elapsed = time.time() - t0
            self.assertTrue(got, "ExifTool.probe 不应因 '--' 吞掉 '-execute' 而超时返回空字典")
            self.assertLess(elapsed, 10.0, f"ExifTool.probe 耗时异常过高：{elapsed:.2f}s")

            bad_p = self.base / "et_bad_corrupt.jpg"
            bad_p.write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 200)
            res = probe.probe_many([bad_p], et)
            self.assertEqual(res[str(bad_p)].status, "corrupt", "损坏图片缺少宽高时必须回退 probe_file 标成 corrupt")
        finally:
            et.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
