#!/usr/bin/env python3
"""Siapkan paket KHG keluaran pipeline Docker (satu zip per KHG di Drive) untuk scripts/impor_paket.py.

    python3 scripts/siapkan_paket_zip.py <daftar.tsv> <manifest.json> [--pilih 14.04.13,61.09.04] [--simpan-zip]

daftar.tsv: baris '<ukuran>\\t<id berkas Drive>\\t<nama zip>'. Per zip: unduh, ekstrak hanya berkas yang dipakai ke
<akar>/batch_nov2026/<nama>/, cocokkan batas ke ref.khg (tumpang-tindih terbesar), turunkan berkas, lalu tulis
entri manifest (diganti bila id sudah ada). Aturan sama dengan impor manual Nov 2026:
 - kanal KLHK (canals.gpkg) mengganti kanal sumber lain bila tidak kosong
 - sekat existing (blocks.gpkg) hanya ikut bila memuat SEMUA sekat existing sumber lain di DB (<= 5 m)
 - hotspot dan areal terbakar tidak diganti (overlay nasional di DB)
 - ketebalan gambut: cm -> m bila maks > 100, lalu UTM 100 m; raster kosong dilewati
 - SITMAT: stasiun di dalam batas KHG -> sitmat/tma_stasiun.gpkg + daily_long.csv
 - varian DELTADTM: dtm_corrected.tif, kanal terpilih (canal_segments selected = 1), sekat_optimised
KHG yang sudah punya impor lama (sumber IMPOR_KHG%) tidak disentuh: impor bersama akan menghapus semuanya.
Hasil pemeriksaan per KHG ditulis ke <manifest>.laporan.tsv.
"""
import argparse
import csv
import json
import os
import shutil
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from impor_paket import PG, psql  # noqa: E402

AKAR = Path(os.path.expanduser("~/Documents/Work/Geodesi/2026/Karhutla/KHG"))
BATCH = "batch_nov2026"
PERLU = ("00_inputs/khg.gpkg", "00_inputs/canals.gpkg", "00_inputs/blocks.gpkg", "00_inputs/rivers.gpkg",
         "00_inputs/peat_depth.tif", "00_inputs/sitmat/stations.csv", "00_inputs/sitmat/daily_long.csv",
         "01_dem/processed/deltadtm/dtm_corrected.tif", "04_prioritisation/deltadtm/unit_prioritas.gpkg",
         "05_pump/deltadtm/run_report.md")
KOLOM = ["zip", "khg_id", "nama_db", "cocok", "status", "kanal", "kanal_db", "sekat_existing", "sekat_db",
         "sekat_ganti", "sungai", "unit", "tma_stasiun", "gambut", "kanal_terpilih", "sekat_usulan", "catatan"]


def sh(cmd, **kw):
    r = subprocess.run(cmd, capture_output=True, text=True, **kw)
    if r.returncode:
        raise RuntimeError(f"{' '.join(map(str, cmd))}\n{r.stderr.strip()}")
    return r.stdout


def jumlah(gpkg, layer=None, where=None):
    if not gpkg.exists():
        return 0
    lay = layer or sh(["ogrinfo", "-q", "-so", str(gpkg)]).split(":")[1].split("(")[0].strip()
    q = f'SELECT count(*) AS n FROM "{lay}"' + (f" WHERE {where}" if where else "")
    out = sh(["ogrinfo", "-q", "-dialect", "sqlite", "-sql", q, str(gpkg)])
    return int(out.split("=")[-1].strip()) if "=" in out else 0


def unduh(fid, nama, tujuan):
    """unduh zip, ekstrak berkas PERLU + gpkg model pompa ke tujuan/, folder teratas zip dibuang"""
    z = AKAR / BATCH / "_zip" / nama
    z.parent.mkdir(parents=True, exist_ok=True)
    if not z.exists():
        tmp = z.with_suffix(".part")
        urllib.request.urlretrieve(f"https://drive.usercontent.google.com/download?id={fid}&export=download&confirm=t", tmp)
        tmp.rename(z)
    with zipfile.ZipFile(z) as zf:
        for info in zf.infolist():
            parts = [x for x in info.filename.replace("\\", "/").split("/") if x]
            if len(parts) < 2 or ".." in parts or info.filename.endswith("/"):
                continue
            rel = "/".join(parts[1:])
            pompa = rel.startswith("05_pump/deltadtm/") and rel.count("/") == 2 and rel.endswith(".gpkg")
            if rel in PERLU or pompa:
                dst = tujuan / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as src, open(dst, "wb") as out:
                    shutil.copyfileobj(src, out)
    return z


def cocokkan(khg_gpkg):
    sh(["ogr2ogr", "-f", "PostgreSQL", PG, str(khg_gpkg), "-nln", "tmpbatch.khg", "-overwrite", "-t_srs", "EPSG:4326",
        "-nlt", "PROMOTE_TO_MULTI", "-makevalid", "-lco", "GEOMETRY_NAME=geom", "-dim", "XY"])
    out = psql("-At", "-F", "\t", "-c", """
WITH b AS (SELECT ST_Union(ST_MakeValid(geom)) g FROM tmpbatch.khg)
SELECT k.id, k.nama, round((ST_Area(ST_Intersection(k.geom, b.g)::geography)
                     / greatest(ST_Area(k.geom::geography), ST_Area(b.g::geography)))::numeric, 3)
  FROM ref.khg k, b WHERE k.geom && b.g ORDER BY 3 DESC LIMIT 1""").strip()
    if not out:
        return None, None, 0.0
    i, n, c = out.split("\t")
    return int(i), n, float(c)


def sekat_existing(blocks, khg):
    """(jumlah di DB, jumlah yang punya pasangan <= 5 m di blocks.gpkg)"""
    sh(["ogr2ogr", "-f", "PostgreSQL", PG, str(blocks), "-nln", "tmpbatch.blocks", "-overwrite", "-t_srs", "EPSG:4326",
        "-nlt", "PROMOTE_TO_MULTI", "-lco", "GEOMETRY_NAME=geom", "-dim", "XY"])
    out = psql("-At", "-F", "\t", "-c", f"""
SELECT count(*), count(*) FILTER (WHERE EXISTS (SELECT 1 FROM tmpbatch.blocks b WHERE b.geom && ST_Expand(s.geom, 0.0001)
                                    AND ST_DWithin(b.geom::geography, s.geom::geography, 5)))
  FROM peta.sekat s WHERE s.khg_id = {khg} AND s.status <> 'rencana' AND coalesce(s.sumber, '') NOT LIKE 'IMPOR_KHG%'""")
    a, b = out.strip().split("\t")
    return int(a), int(b)


def gambut(tif, khg_gpkg, d):
    info = json.loads(sh(["gdalinfo", "-json", "-stats", str(tif)]))
    st = info["bands"][0].get("metadata", {}).get("", {})
    if "STATISTICS_MAXIMUM" not in st:
        return None, "gambut kosong"
    mx = float(st["STATISTICS_MAXIMUM"])
    src = tif
    if mx > 100:
        src = d / "peat_depth_m_src.tif"
        sh(["gdal_calc", "-A", str(tif), f"--outfile={src}", "--calc=where((A>=0)&(A<2000),A/100.0,-9999)",
            "--NoDataValue=-9999", "--type=Float32", "--overwrite", "--quiet", "--co", "COMPRESS=DEFLATE"])
    ext = json.loads(sh(["ogrinfo", "-json", "-so", "-al", str(khg_gpkg)]))["layers"][0]["geometryFields"][0]["extent"]
    lon, lat = (ext[0] + ext[2]) / 2, (ext[1] + ext[3]) / 2
    epsg = (32700 if lat < 0 else 32600) + int((lon + 180) // 6) + 1
    out = d / "peat_depth_utm.tif"
    sh(["gdalwarp", "-q", "-overwrite", "-t_srs", f"EPSG:{epsg}", "-tr", "100", "100", "-r", "near", "-dstnodata", "-9999",
        "-co", "COMPRESS=DEFLATE", "-co", "TILED=YES", str(src), str(out)])
    if src != tif:
        src.unlink()
    st2 = json.loads(sh(["gdalinfo", "-json", "-stats", str(out)]))["bands"][0].get("metadata", {}).get("", {})
    if "STATISTICS_MAXIMUM" not in st2:
        return None, "gambut kosong setelah reproyeksi"
    satuan = "cm->m" if mx > 100 else "m"
    return out, f"gambut {float(st2['STATISTICS_MINIMUM']):.2f}-{float(st2['STATISTICS_MAXIMUM']):.2f} m ({satuan})"


def tma(d, khg_gpkg):
    st = d / "00_inputs/sitmat/stations.csv"
    harian = d / "00_inputs/sitmat/daily_long.csv"
    if not (st.exists() and harian.exists()):
        return None, 0
    out = d / "tma_stasiun.gpkg"
    out.unlink(missing_ok=True)
    sh(["ogr2ogr", "-f", "GPKG", str(out), str(st), "-oo", "X_POSSIBLE_NAMES=lon", "-oo", "Y_POSSIBLE_NAMES=lat",
        "-oo", "KEEP_GEOM_COLUMNS=YES", "-a_srs", "EPSG:4326", "-nln", "tma_stasiun", "-clipsrc", str(khg_gpkg)])
    n = jumlah(out, "tma_stasiun")
    if not n:
        out.unlink()
        return None, 0
    return out, n


def siapkan(fid, nama, manifest, sudah_impor):
    stem = nama[:-4].replace(" (1)", "_b")
    d = AKAR / BATCH / stem
    rel = f"{BATCH}/{stem}"
    r = dict.fromkeys(KOLOM, "")
    r["zip"] = nama
    z = unduh(fid, nama, d)
    i = d / "00_inputs"
    khg, nama_db, cocok = cocokkan(i / "khg.gpkg")
    r.update(khg_id=khg or "", nama_db=nama_db or "", cocok=cocok)
    if not khg or cocok < 0.8:
        r["status"] = "lewati: batas tidak cocok dengan ref.khg"
        return r, None, z
    if khg in sudah_impor:
        r["status"] = "lewati: sudah ada impor lama (IMPOR_KHG)"
        return r, None, z
    bersama = {"khg": f"{rel}/00_inputs/khg.gpkg"}
    catatan = []
    r["kanal"] = jumlah(i / "canals.gpkg")
    r["kanal_db"] = psql("-At", "-c", f"SELECT count(*) FROM peta.kanal WHERE khg_id = {khg}").strip()
    if r["kanal"]:
        bersama["kanal"] = f"{rel}/00_inputs/canals.gpkg"
    r["sungai"] = jumlah(i / "rivers.gpkg")
    if r["sungai"]:
        bersama["sungai"] = f"{rel}/00_inputs/rivers.gpkg"
    r["sekat_existing"] = jumlah(i / "blocks.gpkg")
    r["sekat_db"], cocok_sekat = sekat_existing(i / "blocks.gpkg", khg) if r["sekat_existing"] else (
        int(psql("-At", "-c", f"SELECT count(*) FROM peta.sekat WHERE khg_id = {khg} AND status <> 'rencana' "
                       "AND coalesce(sumber, '') NOT LIKE 'IMPOR_KHG%'").strip()), 0)
    r["sekat_ganti"] = bool(r["sekat_existing"]) and cocok_sekat == r["sekat_db"] and r["sekat_existing"] >= r["sekat_db"]
    if r["sekat_ganti"]:
        bersama["sekat_existing"] = f"{rel}/00_inputs/blocks.gpkg"
        catatan.append(f"blocks.gpkg ({r['sekat_existing']}) memuat semua {r['sekat_db']} sekat existing di DB, ikut diganti")
    unit = d / "04_prioritisation/deltadtm/unit_prioritas.gpkg"
    r["unit"] = jumlah(unit)
    if r["unit"]:
        bersama["unit_prioritas"] = f"{rel}/04_prioritisation/deltadtm/unit_prioritas.gpkg"
    st, r["tma_stasiun"] = tma(d, i / "khg.gpkg")
    if st:
        bersama["tma_stasiun"] = f"{rel}/tma_stasiun.gpkg"
        bersama["tma_harian"] = f"{rel}/00_inputs/sitmat/daily_long.csv"
    if (i / "peat_depth.tif").exists():
        g, r["gambut"] = gambut(i / "peat_depth.tif", i / "khg.gpkg", d)
        if g:
            bersama["gambut"] = f"{rel}/peat_depth_utm.tif"
    dem = d / "01_dem/processed/deltadtm/dtm_corrected.tif"
    pompa = sorted((d / "05_pump/deltadtm").glob("*.gpkg"))
    if not dem.exists():
        r["status"] = "lewati: dtm_corrected.tif tidak ada"
        return r, None, z
    var = {"kode": "DELTADTM", "label": "deltaDTM 30 m", "dem": f"{rel}/01_dem/processed/deltadtm/dtm_corrected.tif",
           "catatan": "Model pompa tidak menghasilkan stasiun/rute/pintu air; hanya kanal terpilih dan sekat usulan (optimised)."}
    if pompa:
        p = pompa[0]
        r["kanal_terpilih"] = jumlah(p, "canal_segments", "selected = 1")
        r["sekat_usulan"] = jumlah(p, "sekat_optimised")
        if r["kanal_terpilih"]:
            var["kanal_terpilih"] = f"{rel}/05_pump/deltadtm/{p.name}|canal_segments?selected = 1"
        if r["sekat_usulan"]:
            var["sekat_usulan"] = f"{rel}/05_pump/deltadtm/{p.name}|sekat_optimised"
    else:
        catatan.append("tanpa gpkg model pompa")
    if not st:
        catatan.append("tanpa SITMAT")
    r["catatan"] = "; ".join(catatan)
    r["status"] = "siap"
    entri = {"id": khg, "folder": rel, "zip_drive": nama, "bersama": bersama, "varian": [var]}
    if catatan:
        entri["keterangan"] = ". ".join(catatan)
    return r, entri, z


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("daftar")
    ap.add_argument("manifest")
    ap.add_argument("--pilih", help="awalan nama zip dipisah koma (kode KHG), bawaan semua")
    ap.add_argument("--lewati-id", default="", help="id KHG yang dilewati, dipisah koma")
    ap.add_argument("--simpan-zip", action="store_true")
    a = ap.parse_args()
    baris = [l.rstrip("\n").split("\t") for l in open(a.daftar) if l.strip()]
    if a.pilih:
        pref = a.pilih.split(",")
        baris = [b for b in baris if any(b[2].startswith(p) for p in pref)]
    mp = Path(a.manifest)
    m = json.loads(mp.read_text()) if mp.exists() else {
        "keterangan": "Paket KHG batch Docker Nov 2026 (zip per KHG), disiapkan scripts/siapkan_paket_zip.py.",
        "akar": str(AKAR).replace(str(Path.home()), "~"), "khg": []}
    lap = mp.with_suffix(".laporan.tsv")
    lama = {}
    if lap.exists():
        lama = {x["zip"]: x for x in csv.DictReader(open(lap), delimiter="\t")}
    sudah = {int(x) for x in psql("-At", "-c", "SELECT DISTINCT khg_id FROM peta.kanal WHERE sumber LIKE 'IMPOR_KHG%' "
                                  "UNION SELECT khg_id FROM ref.varian_dem").split()}
    lewati = {int(x) for x in a.lewati_id.split(",") if x}
    psql("-c", "CREATE SCHEMA IF NOT EXISTS tmpbatch")
    for _, fid, nama in baris:
        print(f"== {nama}", flush=True)
        try:
            r, entri, z = siapkan(fid, nama, m, sudah)
            if entri and entri["id"] in lewati:
                r["status"], entri = "lewati: diminta", None
        except (Exception, SystemExit) as e:  # satu zip gagal tidak menghentikan yang lain
            r, entri, z = dict.fromkeys(KOLOM, ""), None, None
            r.update(zip=nama, status=f"gagal: {str(e).splitlines()[-1][:200]}")
        if entri:
            m["khg"] = [k for k in m["khg"] if k["id"] != entri["id"]] + [entri]
            mp.write_text(json.dumps(m, indent=1, ensure_ascii=False))
        lama[nama] = r
        with open(lap, "w", newline="") as f:
            w = csv.DictWriter(f, KOLOM, delimiter="\t")
            w.writeheader()
            w.writerows(lama.values())
        if z and not a.simpan_zip:
            z.unlink(missing_ok=True)
        print("   " + " | ".join(f"{k}={r[k]}" for k in KOLOM[1:] if r[k] not in ("", None)), flush=True)
    psql("-c", "DROP SCHEMA IF EXISTS tmpbatch CASCADE")


if __name__ == "__main__":
    main()
