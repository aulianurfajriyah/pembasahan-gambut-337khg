-- Jenis sekat (beton / box dam / gambut dipadatkan / palisade / timbun kanal / pintu-stoplog) per titik sekat,
-- dengan bawaan menurut kelas kanal. Web menghargai sekat final per jenis (Perdirjen P.16/2022).
-- Build baru lewat setup.sh sudah menyertakannya (01/03/10). Kolom view baru hanya ditambah di ujung.
BEGIN;
-- Jenis konstruksi sekat (kajian Canal Blocking for Peatland Restoration, Nov 2026). Harga satuan di web
-- (LH-KHG src/config/biaya.ts, Perdirjen P.16/2022). peta.sekat.jenis_sekat NULL = bawaan menurut kelas kanal.
CREATE TABLE IF NOT EXISTS ref.jenis_sekat (kode text PRIMARY KEY, label text NOT NULL UNIQUE, cocok_untuk text, urutan smallint);
INSERT INTO ref.jenis_sekat VALUES
 ('beton','Beton / pasangan batu','Kanal primer',1),
 ('box_dam','Box dam kayu/tanah (3 lapis)','Kanal primer-sekunder',2),
 ('box_dam_kecil','Box dam kecil isi gambut (2 lapis)','Kanal tersier',3),
 ('gambut_padat','Timbunan gambut dipadatkan (alat berat)','Kanal primer-sekunder',4),
 ('palisade','Palisade + debris','Kanal tersier',5),
 ('timbun_kanal','Penimbunan kanal','Kanal tersier',6),
 ('pintu_stoplog','Pintu air / stoplog','Kanal sekunder, zona budidaya',7)
ON CONFLICT (kode) DO NOTHING;

-- Bawaan per kelas kanal (kesimpulan kajian): primer = beton; sekunder = box dam (gambut dipadatkan bila alat
-- berat bisa masuk); tersier = box dam kecil (timbun kanal / pintu bila dekat permukiman/kebun); tanpa kelas = box dam.
CREATE OR REPLACE FUNCTION ref.jenis_sekat_bawaan(p_jenis_kanal smallint) RETURNS text
LANGUAGE sql IMMUTABLE PARALLEL SAFE AS
$$ SELECT CASE p_jenis_kanal WHEN 1 THEN 'beton' WHEN 3 THEN 'box_dam_kecil' ELSE 'box_dam' END $$;

GRANT SELECT ON ref.jenis_sekat TO gambut_baca;

ALTER TABLE peta.sekat ADD COLUMN IF NOT EXISTS jenis_sekat text REFERENCES ref.jenis_sekat;

CREATE OR REPLACE VIEW api.sekat AS
SELECT s.id, s.kode, s.status, s.sumber, j.label AS jenis_kanal, s.kanal_id, s.elevasi_kontur_m,
       k.nama AS khg, d.nama AS desa, pr.nama AS perusahaan,
       b.kodefikasi, b.tipe, b.jenis_bangunan, b.bahan, b.tahun_bangun, b.pelaksana, b.anggaran,
       c.penutupan_lahan_2022, c.kerusakan_eg_2024, c.tebal_gambut_kelas, c.tahun_terbakar,
       c.prioritas_intervensi, c.program_dmpg, s.qc_flag, s.dipilih_bangun, s.updated_at, s.updated_via, s.geom,
       -- jenis sekat efektif (isian operator, atau bawaan kelas kanal bila kosong)
       coalesce(s.jenis_sekat, ref.jenis_sekat_bawaan(s.jenis_kanal)) AS jenis_sekat,
       s.jenis_sekat IS NULL AS jenis_sekat_bawaan
  FROM peta.sekat s
  LEFT JOIN ref.jenis_kanal j ON j.kode = s.jenis_kanal
  LEFT JOIN ref.khg k ON k.id = s.khg_id
  LEFT JOIN peta.sekat_konteks c ON c.sekat_id = s.id
  LEFT JOIN peta.sekat_bangunan b ON b.sekat_id = s.id
  LEFT JOIN ref.desa d ON d.id = c.desa_id
  LEFT JOIN ref.perusahaan pr ON pr.id = coalesce(c.perusahaan_id, b.perusahaan_id);

CREATE OR REPLACE VIEW api.khg AS
SELECT k.id, k.kode, k.nama, p.nama AS provinsi, p.singkatan AS provinsi_singkat, k.target_2026, k.luas_ha,
       st.nomor AS versi, st.status, st.diajukan_oleh, st.diajukan_at, st.reviewer, st.diputuskan_at,
       s.hotspot_30h, s.hotspot_tahun_ini, s.kanal_km,
       -- sekat & pintu air dihitung langsung (bukan dari materialized view) agar edit QGIS langsung terlihat;
       -- data varian DEM hanya dihitung untuk varian utama (ref.varian_dem)
       (SELECT count(*) FROM peta.sekat x WHERE x.khg_id = k.id AND x.status = 'rencana'
           AND ref.varian_utama(k.id, x.sumber)) AS sekat_rencana,
       (SELECT count(*) FROM peta.sekat x WHERE x.khg_id = k.id AND x.status = 'existing') AS sekat_existing,
       (SELECT count(*) FROM peta.sekat x WHERE x.khg_id = k.id AND x.dipilih_bangun
           AND ref.varian_utama(k.id, x.sumber)) AS sekat_final,
       (SELECT count(*) FROM peta.pintu_air x WHERE x.khg_id = k.id AND ref.varian_utama(k.id, x.sumber)) AS pintu_air,
       (SELECT count(*) FROM peta.pompa x WHERE x.khg_id = k.id AND ref.varian_utama(k.id, x.sumber)) AS pompa,
       (SELECT round(sum(panjang_m) / 1000, 1) FROM peta.kanal c WHERE c.khg_id = k.id AND c.status = 'aktif'
           AND coalesce(c.sumber, '') NOT LIKE 'IMPOR_KHG:%') AS kanal_aktif_km,
       s.porsi_pernah_terbakar, s.porsi_gambut_dalam,
       round(100 * (0.4 * coalesce(s.porsi_pernah_terbakar, 0) + 0.3 * coalesce(s.porsi_gambut_dalam, 0)
                  + 0.3 * coalesce(s.hotspot_30h::numeric / nullif((SELECT max(hotspot_30h) FROM api.khg_statistik), 0), 0)))::int AS skor_prioritas,
       k.geom,
       -- bbox terpisah agar klien bisa memusatkan peta tanpa mengunduh seluruh batas KHG
       k.bbox_xmin, k.bbox_ymin, k.bbox_xmax, k.bbox_ymax,
       (SELECT round(coalesce(sum(panjang_m), 0) / 1000, 1) FROM peta.kanal c
         WHERE c.khg_id = k.id AND c.dipilih_digunakan AND ref.varian_utama(k.id, c.sumber)) AS kanal_terpilih_km,
       -- sekat final per jenis sekat efektif, untuk biaya per jenis di web: {"beton": 3, "box_dam": 12}
       (SELECT jsonb_object_agg(j.jenis, j.n) FROM
          (SELECT coalesce(x.jenis_sekat, ref.jenis_sekat_bawaan(x.jenis_kanal)) AS jenis, count(*) AS n
             FROM peta.sekat x WHERE x.khg_id = k.id AND x.dipilih_bangun AND ref.varian_utama(k.id, x.sumber)
            GROUP BY 1) j) AS sekat_final_jenis
  FROM ref.khg k
  JOIN ref.provinsi p ON p.id = k.provinsi_utama_id
  LEFT JOIN alur.v_khg_status st ON st.khg_id = k.id
  LEFT JOIN api.khg_statistik s ON s.khg_id = k.id;

CREATE OR REPLACE VIEW api.khg_ringkas AS
SELECT id, kode, nama, provinsi, provinsi_singkat, target_2026, luas_ha, versi, status, diajukan_oleh, diajukan_at,
       reviewer, diputuskan_at, hotspot_30h, hotspot_tahun_ini, kanal_km, sekat_rencana, sekat_existing, sekat_final,
       pintu_air, pompa, kanal_aktif_km, porsi_pernah_terbakar, porsi_gambut_dalam, skor_prioritas,
       bbox_xmin, bbox_ymin, bbox_xmax, bbox_ymax, kanal_terpilih_km,
       ST_SetSRID(ST_MakePoint((bbox_xmin + bbox_xmax) / 2, (bbox_ymin + bbox_ymax) / 2), 4326)::geometry(Point, 4326) AS geom,
       sekat_final_jenis
  FROM api.khg;

CREATE OR REPLACE VIEW alur.v_dashboard AS
SELECT
  -- KHG yang punya versi approved/printed tetap dihitung walau sedang ada draft baru
  (SELECT count(DISTINCT khg_id) FROM alur.khg_versi WHERE status IN ('approved','printed')) AS khg_disetujui,
  (SELECT count(*) FROM ref.khg) AS khg_total,
  (SELECT count(*) FROM alur.khg_versi
    WHERE status IN ('approved','printed') AND diputuskan_at >= now() - interval '7 days') AS khg_disetujui_minggu_ini,
  -- data varian DEM hanya dihitung untuk varian utama (ref.varian_dem)
  (SELECT count(*) FROM peta.pompa WHERE status = 'rencana' AND ref.varian_utama(khg_id, sumber)) AS pompa_rencana,
  (SELECT count(*) FROM peta.pompa WHERE created_at >= now() - interval '7 days' AND ref.varian_utama(khg_id, sumber)) AS pompa_minggu_ini,
  kn.aktif AS kanal_aktif_km, kn.total AS kanal_total_km,
  (SELECT count(*) FROM peta.hotspot WHERE waktu >= now() - interval '30 days') AS hotspot_30h,
  (SELECT count(*) FROM peta.hotspot
    WHERE waktu >= now() - interval '60 days' AND waktu < now() - interval '30 days') AS hotspot_30h_sebelumnya,
  (SELECT count(*) FROM peta.v_tmat_alert) AS logger_alert,
  (SELECT count(DISTINCT khg_id) FROM peta.v_tmat_alert) AS khg_alert,
  (SELECT count(*) FROM peta.sekat WHERE ref.varian_utama(khg_id, sumber)) AS sekat_total,
  (SELECT count(*) FROM peta.sekat WHERE status = 'existing') AS sekat_existing,
  (SELECT jsonb_object_agg(status, n) FROM
     (SELECT status, count(*) AS n FROM alur.v_khg_status GROUP BY 1) s) AS status_alur,
  (SELECT count(*) FROM peta.sekat WHERE dipilih_bangun AND ref.varian_utama(khg_id, sumber)) AS sekat_final,
  (SELECT count(DISTINCT khg_id) FROM peta.sekat WHERE dipilih_bangun AND ref.varian_utama(khg_id, sumber)) AS khg_dengan_sekat_final,
  (SELECT jsonb_object_agg(jenis, n) FROM
     (SELECT coalesce(jenis_sekat, ref.jenis_sekat_bawaan(jenis_kanal)) AS jenis, count(*) AS n FROM peta.sekat
       WHERE dipilih_bangun AND ref.varian_utama(khg_id, sumber) GROUP BY 1) j) AS sekat_final_jenis
  -- kanal (657 ribu baris) cukup satu kali scan untuk km aktif & total
  FROM (SELECT round(coalesce(sum(panjang_m) FILTER (WHERE status = 'aktif'), 0) / 1000, 1) AS aktif,
               round(coalesce(sum(panjang_m), 0) / 1000, 1) AS total
          FROM peta.kanal WHERE coalesce(sumber, '') NOT LIKE 'IMPOR_KHG:%') kn;

COMMIT;
