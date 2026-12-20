"""造自测用的假数据。

不是真照片，是拼出来的样本：带 EXIF 的 JPEG、没有相机信息的 PNG、
安卓那种「照片尾巴接视频」的单文件动图、带苹果编号的 MOV。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

ROOT = Path(__file__).resolve().parent.parent
FFMPEG = ROOT / "tools" / "ffmpeg.exe"
NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def _ff(args: list[str]) -> bool:
    if not FFMPEG.exists():
        return False
    try:
        r = subprocess.run([str(FFMPEG), "-y", "-loglevel", "error", *args],
                           capture_output=True, timeout=120, creationflags=NO_WINDOW)
        return r.returncode == 0
    except Exception:
        return False


def make_video(path: Path, seconds: float = 3.0, size: str = "640x480") -> bool:
    return _ff(["-f", "lavfi", "-i", f"testsrc=duration={seconds}:size={size}:rate=30",
                "-pix_fmt", "yuv420p", str(path)])


def build_apple_makernote(content_id: str) -> bytes:
    """构造真机苹果 iOS MakerNote：14 字节头 'Apple iOS\\0\\x00\\x01MM' + 大端 IFD，第 17 号字段写内容编号。

    偏移量以 MakerNote 起点为基准，ExifTool 与自研解析器均可直接识别。
    """
    prefix = b"Apple iOS\x00\x00\x01MM"
    name = content_id.encode("ascii") + b"\x00"
    value_offset = len(prefix) + 2 + 12 + 4
    payload = (
        (1).to_bytes(2, "big") +
        (17).to_bytes(2, "big") + (2).to_bytes(2, "big") +
        len(name).to_bytes(4, "big") + value_offset.to_bytes(4, "big") +
        (0).to_bytes(4, "big") +
        name
    )
    return prefix + payload


def _atom(typ: bytes, payload: bytes) -> bytes:
    return (len(payload) + 8).to_bytes(4, "big") + typ + payload


def _full_atom(typ: bytes, payload: bytes, version: int = 0, flags: int = 0) -> bytes:
    return _atom(typ, bytes([version]) + flags.to_bytes(3, "big") + payload)


def build_apple_meta(content_id: str, with_still_marker: bool = True) -> bytes:
    """构造 moov/meta/keys/ilst，写进苹果那串编号。

    ffmpeg 不认 com.apple.* 这组键，只能自己拼。
    keys 里列出键名，ilst 里按 1 开始的序号引用。
    """
    keys: list[bytes] = []
    values: list[bytes] = []
    if content_id:
        keys.append(b"mdta" + b"com.apple.quicktime.content.identifier")
        values.append(_atom(b"data", (1).to_bytes(4, "big") + (0).to_bytes(4, "big") + content_id.encode()))
    if with_still_marker:
        keys.append(b"mdta" + b"com.apple.quicktime.still-image-time")
        values.append(_atom(b"data", (21).to_bytes(4, "big") + (0).to_bytes(4, "big") + b"\xff\xff\xff\xff"))

    keys_payload = len(keys).to_bytes(4, "big") + b"".join(
        # 每项：key_size(含命名空间的 4 字节) + 命名空间 + 键名
        (len(k) + 4).to_bytes(4, "big") + k for k in keys
    )
    keys_atom = _full_atom(b"keys", keys_payload)

    items = b""
    for i, v in enumerate(values, start=1):
        items += _atom(i.to_bytes(4, "big"), v)
    ilst_atom = _atom(b"ilst", items)

    # hdlr: version/flags(4) + pre_defined(4) + handler_type(4) + reserved(12)
    hdlr = _full_atom(b"hdlr", b"\x00" * 4 + b"mdta" + b"\x00" * 12)
    return _full_atom(b"meta", hdlr + keys_atom + ilst_atom)


def inject_apple_meta(mov: bytes, meta: bytes) -> bytes:
    """把 meta 挂到 moov 末尾，顺便修正 moov 的长度。"""
    pos = 0
    while pos + 8 <= len(mov):
        size = int.from_bytes(mov[pos:pos + 4], "big")
        typ = mov[pos + 4:pos + 8]
        if size < 8 or pos + size > len(mov):
            break
        if typ == b"moov":
            payload = mov[pos + 8:pos + size] + meta
            new_moov = (len(payload) + 8).to_bytes(4, "big") + b"moov" + payload
            return mov[:pos] + new_moov + mov[pos + size:]
        pos += size
    return mov


XMP_TMPL = """<?xpacket begin="\ufeff" id="W5M0MpCehiHzreSzNTczkc9d"?>
<x:xmpmeta xmlns:x="adobe:ns:meta/">
 <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
  <rdf:Description rdf:about=""
    xmlns:exif="http://ns.adobe.com/exif/1.0/"
    xmlns:GCamera="http://ns.google.com/photos/1.0/camera/"
    xmlns:Container="http://ns.google.com/photos/1.0/container/"
    xmlns:Item="http://ns.google.com/photos/1.0/container/item/"
    exif:DateTimeOriginal="{taken}"
    GCamera:MotionPhoto="1"
    GCamera:MotionPhotoVersion="1">
   <Container:Directory>
    <rdf:Seq>
     <rdf:li rdf:parseType="Resource">
      <Container:Item Item:Mime="image/jpeg" Item:Semantic="Primary" Item:Length="0"/>
     </rdf:li>
     <rdf:li rdf:parseType="Resource">
      <Container:Item Item:Mime="video/mp4" Item:Semantic="MotionPhoto" Item:Length="{vlen}"/>
     </rdf:li>
    </rdf:Seq>
   </Container:Directory>
  </rdf:Description>
 </rdf:RDF>
</x:xmpmeta>
<?xpacket end="w"?>"""


def _inject_xmp(jpeg_bytes: bytes, xmp: str) -> bytes:
    """把 XMP 塞进 JPEG 的 APP1 段，紧跟在 SOI 后面。"""
    payload = b"http://ns.adobe.com/xap/1.0/\x00" + xmp.encode("utf-8")
    seg = b"\xff\xe1" + (len(payload) + 2).to_bytes(2, "big") + payload
    assert jpeg_bytes[:2] == b"\xff\xd8"
    return jpeg_bytes[:2] + seg + jpeg_bytes[2:]


def build(out_dir: Path) -> dict:
    from PIL import Image

    out_dir.mkdir(parents=True, exist_ok=True)
    made: dict[str, Path] = {}

    # 1. 带完整相机信息的 JPEG
    p1 = out_dir / "IMG_20210412_183012.jpg"
    im = Image.new("RGB", (1600, 1200), (120, 150, 180))
    for x in range(0, 1600, 40):
        for y in range(0, 1200, 40):
            im.putpixel((x, y), (200, 180, 90))
    exif = im.getexif()
    exif[271] = "Apple"
    exif[272] = "iPhone 13 Pro"
    exif[36867] = "2021:04:12 18:30:12"
    exif[36881] = "+08:00"
    exif[33434] = 1 / 120
    exif[33437] = 1.8
    exif[34855] = 100
    im.save(p1, exif=exif, quality=88)
    made["photo_exif"] = p1

    # 1b. 配了一整对苹果实况：照片的 MakerNote 和视频的元数据写同一串编号
    live_cid = str(uuid.uuid4()).upper()
    p1b = out_dir / "IMG_20210412_183012_live.jpg"
    exif2 = im.getexif()
    exif2[271] = "Apple"
    exif2[272] = "iPhone 13 Pro"
    exif2_sub = exif2.get_ifd(0x8769)
    exif2_sub[36867] = "2021:04:12 18:31:05"
    exif2_sub[0x927C] = build_apple_makernote(live_cid)
    im.save(p1b, exif=exif2, quality=88)
    made["apple_photo"] = p1b
    made["apple_id"] = live_cid  # type: ignore[assignment]

    # 2. 没有相机信息的 PNG（模拟截图）
    p2 = out_dir / "Screenshot_2022-02-11-09-45-01.png"
    Image.new("RGB", (1440, 3120), (250, 250, 250)).save(p2)
    made["screenshot"] = p2

    # 3. 没有相机信息的小方图（模拟表情包）
    p3 = out_dir / "doge_ok.png"
    Image.new("RGB", (480, 480), (255, 220, 100)).save(p3)
    made["meme"] = p3

    # 4. 普通视频
    v1 = out_dir / "VID_20200521_204418.mp4"
    if make_video(v1, 3.0):
        made["video"] = v1

    # 5. 带苹果编号的 MOV：和 1b 那张照片用同一串编号
    if "video" in made:
        v2 = out_dir / "IMG_20210412_183012_live.MOV"
        if _ff(["-i", str(made["video"]), "-c", "copy", str(v2)]):
            blob = v2.read_bytes()
            blob = inject_apple_meta(blob, build_apple_meta(live_cid, True))
            v2.write_bytes(blob)
            made["apple_mov"] = v2

    # 6. 安卓单文件动图：JPEG 尾巴接 MP4
    if "video" in made:
        main = Image.new("RGB", (1600, 1200), (90, 120, 90))
        tmp_jpg = out_dir / "_tmp_main.jpg"
        main.save(tmp_jpg, quality=85)
        jb = tmp_jpg.read_bytes()
        vb = made["video"].read_bytes()
        xmp = XMP_TMPL.format(taken="2023:01:18 14:22:33", vlen=len(vb))
        merged = _inject_xmp(jb, xmp) + vb
        p6 = out_dir / "MVIMG_20230118_142233.jpg"
        p6.write_bytes(merged)
        made["motion_photo"] = p6
        tmp_jpg.unlink(missing_ok=True)

    # 7. 完全相同的重复文件
    p7 = out_dir / "备份" / "IMG_20210412_183012.jpg"
    p7.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(made["photo_exif"], p7)
    made["duplicate"] = p7

    # 8. 坏文件
    p8 = out_dir / "坏文件.jpg"
    p8.write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 200)
    made["corrupt"] = p8

    return made


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "tests" / "fixtures"
    result = build(target)
    for k, v in result.items():
        if isinstance(v, Path):
            print(f"{k:14s} {v.name:40s} {v.stat().st_size:>10,} bytes")
        else:
            print(f"{k:14s} {v}")
