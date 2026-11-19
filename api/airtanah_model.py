"""Model air tanah (tier 2) - dipakai proses simulasi-air-tanah.

Muka air tanah gambut dihitung harian pada sel 100 m x 100 m dengan persamaan Boussinesq 2D tak linier, seperti
solver repeat-neraca yang dipakai optimasi sekat repeat-pump (Urzainki dkk., 2020; parameter gambut tropis
Urzainki dkk., 2023, kubah Merang-Kepayang):

    Sy(zeta) dh/dt = div( T(zeta) grad h ) + R,   Sy = s1 exp(s2 zeta),   T = t1 (exp(t2 zeta) - exp(-t2 d))

h muka air (m dpl), zeta = h - permukaan (negatif di bawah), d tebal gambut di atas dasar kedap, R = hujan - ET.
Euler implisit per hari dengan iterasi Picard; sel kanal adalah head tetap, batas KHG tanpa aliran, genangan dibuang.

Tiga skenario dari awal kemarau yang basah:
  sebelum  kanal dengan sekat existing (muka air kanal dari simulasi_model.muka_air_kanal)
  sesudah  + sekat final / rencana
  pompa    + bagi air: kanal di jalur pompa (peta.jalur_pompa, keluaran repeat-pump) atau semua kanal dijaga pompa
           pada permukaan - dA, setinggi kolam sekat. Air yang harus dipompa = aliran dari kanal itu ke gambut
           + penguapan muka air kanal, dibandingkan dengan kapasitas pompa terdata.
Hasil bersifat indikatif: satu ET seragam, tebal gambut seragam, batas KHG tertutup.
"""
import inspect
import os
from functools import lru_cache

import numpy as np
import scipy.sparse as sp
import scipy.sparse.linalg as spla

import simulasi_model as sm

SEL_M = 100.0
PARAM = {  # nama: (bawaan, min, maks, keterangan)
    'hari_kering': (30.0, 5.0, 120.0, 'Lama kemarau yang disimulasikan, dari awal yang basah'),
    'et_mm_hari': (3.7, 0.5, 8.0, 'Evapotranspirasi harian (MOD16 Jun-Sep, Sugihan-Lumpur 4,1, Kampar 3,7)'),
    'hujan_mm_hari': (0.0, 0.0, 30.0, 'Hujan rata-rata harian selama kemarau'),
    'muka_air_awal_m': (0.1, 0.0, 1.0, 'Kedalaman muka air tanah di awal kemarau'),
    'tebal_gambut_m': (4.0, 0.5, 15.0, 'Tebal gambut di atas dasar kedap (seragam)'),
    'kedalaman_kanal_m': sm.PARAM['kedalaman_kanal_m'],
    'jagaan_sekat_m': sm.PARAM['jagaan_sekat_m'],
    'efektivitas': sm.PARAM['efektivitas'],
    'muka_air_pompa_m': (0.4, 0.0, 1.5, 'Muka air kanal yang dijaga pompa di bawah permukaan (dA, PP 57/2016)'),
    'jam_operasi': (12.0, 1.0, 24.0, 'Jam operasi pompa per hari'),
    'ambang_tmat_m': sm.PARAM['ambang_tmat_m'],
}
GAMBUT = {  # (s1, s2, t1, t2), Urzainki dkk. 2023 Tabel 2
    'kecil': ((0.6, 0.5, 50.0, 2.5), 'Konduktivitas kecil (skenario 1, Urzainki dkk. 2023)'),
    'besar': ((0.6, 0.5, 500.0, 2.5), 'Konduktivitas besar (skenario 2, Urzainki dkk. 2023)'),
}
SUMBER_POMPA = {'jalur': 'Kanal di jalur pompa (repeat-pump)', 'semua': 'Semua kanal (bagi air penuh)'}
SKENARIO = sm.SKENARIO
SY_MIN, T_MIN = 0.02, 1e-6
N_BINGKAI = 7
CG_TOL = {'rtol' if 'rtol' in inspect.signature(spla.cg).parameters else 'tol': 1e-8}


def parameter(masukan):
    p = {}
    for nama, (bawaan, lo, hi, _) in PARAM.items():
        v = masukan.get(nama, bawaan)
        if not isinstance(v, (int, float)) or isinstance(v, bool) or not lo <= v <= hi:
            raise ValueError(f'{nama} harus angka antara {lo} dan {hi}.')
        p[nama] = float(v)
    return p


def kasar(khg_id, varian=None):
    g = sm.muat(khg_id, varian)
    return g, _kasar(g['stem'], g['meta']['dibuat'])


@lru_cache(maxsize=4)
def _kasar(stem, _versi):
    """Grid 100 m dari grid simulasi (±25 m): rata-rata elevasi, sel kanal, dan matriks rata-rata kedalaman kanal."""
    g = sm._muat(stem, _versi_berkas(stem))
    d = np.load(f'{sm.DATA}/{stem}.npz')
    res = g['meta']['res']
    k = max(1, round(SEL_M / res))
    r0, r1, c0, c1 = g['meta']['jendela']
    h0, w0 = r1 - r0, c1 - c0
    H, W = -(-h0 // k) * k, -(-w0 // k) * k

    def jendela(a, isi):
        out = np.full((H, W), isi, a.dtype)
        sub = a[r0:r0 + H, c0:c0 + W]
        out[:sub.shape[0], :sub.shape[1]] = sub
        return out

    def blok(a):
        return a.reshape(H // k, k, W // k, k)

    dalam = jendela(g['dalam'], False)
    elev = jendela(d['elev'].astype('float32'), np.float32(0))
    kanal = jendela(np.asarray(g['jarak']) == 0, False)
    n_dalam = blok(dalam).sum((1, 3))
    domain = n_dalam >= 0.5 * k * k
    z = blok(np.where(dalam, elev, 0)).sum((1, 3)) / np.maximum(n_dalam, 1)
    terbakar = blok(jendela(g['frek'], np.uint8(0)) > 0).mean((1, 3)) >= 0.5

    # kedalaman kanal sel kasar = rata-rata kedalaman sel kanal halus di dalamnya
    rr, cc = np.nonzero(kanal)
    kid = (rr // k) * (W // k) + cc // k
    nomor = g['dekat'][rr + r0, cc + c0].astype('int64')
    ok = domain.ravel()[kid]
    kid, nomor = kid[ok], nomor[ok]
    sel_kanal, inv, jumlah = np.unique(kid, return_inverse=True, return_counts=True)
    rata = sp.csr_matrix((1.0 / jumlah[inv], (inv, nomor)), shape=(len(sel_kanal), len(g['zc'])))

    # sudut citra jendela yang diperbesar ke kelipatan k
    s = np.asarray(g['meta']['sudut'], 'float64')
    kanan, bawah = s[0] + (s[1] - s[0]) * W / w0, s[0] + (s[3] - s[0]) * H / h0
    sudut = [s[0], kanan, kanan + bawah - s[0], bawah]
    return {
        'k': k, 'dx': res * k, 'bentuk': domain.shape, 'domain': domain, 'z': z.astype('float64'),
        'terbakar': terbakar, 'sel_kanal': sel_kanal, 'rata_kanal': rata,
        'asal': (r0, c0), 'sudut': [[round(float(x), 6), round(float(y), 6)] for x, y in sudut],
    }


def _versi_berkas(stem):
    try:
        return os.path.getmtime(f'{sm.DATA}/{stem}.npz')
    except FileNotFoundError:
        return None


def sel_titik(g, kg, xy):
    """Nomor sel kasar (datar, baris x kolom) untuk titik pada CRS grid; -1 bila di luar domain."""
    a, _, c, _, e, f = g['meta']['transform']
    x, y = np.asarray(xy, 'float64').reshape(-1, 2).T
    col = np.floor((x - c) / a).astype('int64') - kg['asal'][1]
    row = np.floor((y - f) / e).astype('int64') - kg['asal'][0]
    Hk, Wk = kg['bentuk']
    row, col = row // kg['k'], col // kg['k']
    ok = (row >= 0) & (row < Hk) & (col >= 0) & (col < Wk)
    out = np.full(len(x), -1, 'int64')
    out[ok] = row[ok] * Wk + col[ok]
    out[out >= 0] = np.where(kg['domain'].ravel()[out[out >= 0]], out[out >= 0], -1)
    return out


class Solver:
    """Boussinesq 2D pada sel domain saja; struktur matriks dibangun sekali per skenario."""

    def __init__(self, kg, tetap, peat, tebal):
        self.dx = kg['dx']
        dom = kg['domain'].ravel()
        self.sel = np.flatnonzero(dom)                     # sel domain -> nomor datar
        n = len(self.sel)
        no = np.full(dom.size, -1, 'int64')
        no[self.sel] = np.arange(n)
        Hk, Wk = kg['bentuk']
        idx = np.arange(dom.size).reshape(Hk, Wk)
        fa = np.concatenate([idx[:, :-1].ravel(), idx[:-1, :].ravel()])
        fb = np.concatenate([idx[:, 1:].ravel(), idx[1:, :].ravel()])
        ok = dom[fa] & dom[fb]
        self.fa, self.fb = no[fa[ok]], no[fb[ok]]
        self.z = kg['z'].ravel()[self.sel]
        self.tetap = tetap
        self.bebas = np.flatnonzero(~tetap)
        pos = np.full(n, -1, 'int64')
        pos[self.bebas] = np.arange(len(self.bebas))
        pa, pb = pos[self.fa], pos[self.fb]
        self.ff = (pa >= 0) & (pb >= 0)
        self.fx_a = (pa >= 0) & (pb < 0)                   # a bebas, b tetap
        self.fx_b = (pa < 0) & (pb >= 0)
        self.pa, self.pb = pa, pb
        m = len(self.bebas)
        baris = np.concatenate([pa[self.ff], pb[self.ff], np.arange(m)])
        kolom = np.concatenate([pb[self.ff], pa[self.ff], np.arange(m)])
        self.A = sp.csr_matrix((np.ones(len(baris)), (baris, kolom)), shape=(m, m))
        # posisi data CSR tiap entri (urutan baris, kolom di atas) supaya cukup isi ulang .data
        A = sp.csr_matrix((np.arange(1, len(baris) + 1, dtype='float64'), (baris, kolom)), shape=(m, m))
        self.urut = A.data.astype('int64') - 1
        self.s1, self.s2, self.t1, self.t2 = peat
        self.ekor = np.exp(-self.t2 * tebal)
        self.tebal = tebal

    def sy(self, zeta):
        return np.maximum(self.s1 * np.exp(self.s2 * np.minimum(zeta, 0)), SY_MIN)

    def tr(self, zeta):
        return np.maximum(self.t1 * (np.exp(self.t2 * np.minimum(zeta, 0)) - self.ekor), T_MIN)

    def simpan(self, zeta):
        """Air tersimpan dalam profil gambut (m), relatif: integral Sy dari -inf."""
        return self.s1 / self.s2 * np.exp(self.s2 * np.minimum(zeta, 0))

    def langkah(self, h, r, dt=1.0, picard=4, tol=1e-3):
        dx2 = self.dx * self.dx
        b = self.bebas
        h_lama = h[b]
        h_it = h.copy()
        for _ in range(picard):
            zeta = h_it - self.z
            g = 0.5 * (self.tr(zeta[self.fa]) + self.tr(zeta[self.fb]))
            s = self.sy(zeta[b]) * dx2 / dt
            diag = s.copy()
            np.add.at(diag, self.pa[self.pa >= 0], g[self.pa >= 0])
            np.add.at(diag, self.pb[self.pb >= 0], g[self.pb >= 0])
            rhs = s * h_lama + r * dx2
            np.add.at(rhs, self.pa[self.fx_a], g[self.fx_a] * h_it[self.fb[self.fx_a]])
            np.add.at(rhs, self.pb[self.fx_b], g[self.fx_b] * h_it[self.fa[self.fx_b]])
            gff = g[self.ff]
            self.A.data[:] = np.concatenate([-gff, -gff, diag])[self.urut]
            M = sp.diags(1.0 / diag)
            baru, _ = spla.cg(self.A, rhs, x0=h_it[b], atol=1e-6, M=M, maxiter=400, **CG_TOL)
            beda = np.max(np.abs(baru - h_it[b])) if len(b) else 0.0
            h_it[b] = baru
            if beda < tol:
                break
        h_it[b] = np.clip(h_it[b], self.z[b] - self.tebal, self.z[b])
        return h_it

    def aliran_dari(self, h, tanda):
        """Aliran (m3/hari) dari sel tetap bertanda ke sel bebas tetangganya; positif = kanal mengisi gambut."""
        zeta = h - self.z
        g = 0.5 * (self.tr(zeta[self.fa]) + self.tr(zeta[self.fb]))
        a = self.fx_a & tanda[self.fb]
        b = self.fx_b & tanda[self.fa]
        return float((g[a] * (h[self.fb[a]] - h[self.fa[a]])).sum() + (g[b] * (h[self.fa[b]] - h[self.fb[b]])).sum())


def jalankan(khg_id, sekat, skenario='final', masukan=None, gambut='kecil', sumber_pompa='jalur', jalur=(),
             pompa=(), varian=None):
    """sekat: seperti simulasi_model.jalankan. jalur: titik (x, y) rapat di sepanjang peta.jalur_pompa (CRS grid).
    pompa: list dict {kode, x, y, kapasitas_m3_menit}."""
    if skenario not in SKENARIO:
        raise ValueError(f"skenario harus salah satu dari: {', '.join(SKENARIO)}.")
    if gambut not in GAMBUT:
        raise ValueError(f"gambut harus salah satu dari: {', '.join(GAMBUT)}.")
    if sumber_pompa not in SUMBER_POMPA:
        raise ValueError(f"sumber_pompa harus salah satu dari: {', '.join(SUMBER_POMPA)}.")
    g, kg = kasar(khg_id, varian)
    p = parameter(masukan or {})
    ps = {k: p[k] for k in ('kedalaman_kanal_m', 'jagaan_sekat_m', 'efektivitas')}

    # muka air kanal (kedalaman dari permukaan) tiap skenario, dari aturan sekat simulasi pembasahan
    sel = sm.sel_sekat(g, [(s['x'], s['y']) for s in sekat]) if sekat else np.zeros(0, 'int64')
    existing = np.array([s['status'] == 'existing' for s in sekat], bool)
    tambahan = np.array([s['status'] == 'rencana' and (skenario == 'rencana' or s['final']) for s in sekat], bool)
    nomor = np.arange(len(sekat))
    pakai = existing | tambahan
    dk1, _ = sm.muka_air_kanal(g, ps, sel[existing], nomor[existing])
    dk2, _ = sm.muka_air_kanal(g, ps, sel[pakai], nomor[pakai])

    dom = kg['domain'].ravel()
    nsel = np.flatnonzero(dom)
    no = np.full(dom.size, -1, 'int64')
    no[nsel] = np.arange(len(nsel))
    z = kg['z'].ravel()[nsel]
    kanal = no[kg['sel_kanal']]
    tetap = np.zeros(len(nsel), bool)
    tetap[kanal] = True

    if sumber_pompa == 'semua':
        dipompa = tetap.copy()
    else:
        dipompa = np.zeros(len(nsel), bool)
        tj = sel_titik(g, kg, jalur) if len(jalur) else np.zeros(0, 'int64')
        dipompa[no[tj[tj >= 0]]] = True
        tp = sel_titik(g, kg, [(q['x'], q['y']) for q in pompa]) if pompa else np.zeros(0, 'int64')
        dipompa[no[tp[tp >= 0]]] = True
    tetap_p = tetap | dipompa

    def head_kanal(dk):
        h = np.full(len(nsel), np.nan)
        h[kanal] = z[kanal] - kg['rata_kanal'] @ dk.astype('float64')
        return h

    hk1, hk2 = head_kanal(dk1), head_kanal(dk2)
    hk3 = hk2.copy()
    hk3[dipompa] = np.fmax(hk3[dipompa], z[dipompa] - p['muka_air_pompa_m'])

    peat = GAMBUT[gambut][0]
    hari = int(p['hari_kering'])
    r = (p['hujan_mm_hari'] - p['et_mm_hari']) / 1000.0
    simpan_bingkai = sorted({round(i * hari / (N_BINGKAI - 1)) for i in range(N_BINGKAI)})
    ambang = p['ambang_tmat_m']
    ha = kg['dx'] ** 2 / 1e4
    terbakar = kg['terbakar'].ravel()[nsel]

    lahan_m = ~tetap_p   # statistik semua skenario pada sel lahan yang sama

    def skenario_jalan(tt, hk, tanda=None):
        s = Solver(kg, tt, peat, p['tebal_gambut_m'])
        h = z - p['muka_air_awal_m']
        h[tt] = hk[tt]
        bingkai, seri, aliran = {}, [], []
        for d in range(hari + 1):
            if d:
                h = s.langkah(h, r)
            dalam = z - h
            lahan = dalam[lahan_m]
            seri.append({'hari': d, 'muka_air_rata_m': round(float(lahan.mean()), 3),
                         'kering_persen': round(100 * float((lahan > ambang).mean()), 1)})
            if tanda is not None and d:
                aliran.append(s.aliran_dari(h, tanda))
            if d in simpan_bingkai:
                bingkai[d] = dalam.astype('float32')
        return h, bingkai, seri, aliran, s

    h1, b1, seri1, _, _ = skenario_jalan(tetap, hk1)
    h2, b2, seri2, _, _ = skenario_jalan(tetap, hk2)
    h3, b3, seri3, aliran, s3 = skenario_jalan(tetap_p, hk3, dipompa)

    # air yang harus dipompa: aliran kanal -> gambut + penguapan muka air kanal yang dijaga
    luas_kanal_m2 = float(dipompa.sum()) * kg['dx'] ** 2 * min(1.0, 10.0 / kg['dx'])   # lebar kanal ±10 m per sel
    uap = p['et_mm_hari'] / 1000.0 * luas_kanal_m2
    kebutuhan = [max(0.0, a) + uap for a in aliran]
    kapasitas_hari = sum(float(q['kapasitas_m3_menit'] or 0) for q in pompa) * 60 * p['jam_operasi']
    tambah_simpan = float((s3.simpan(h3 - z) - s3.simpan(h2 - z))[~tetap_p].sum() * kg['dx'] ** 2)

    def ringkas(h):
        dalam = (z - h)[lahan_m]
        kering = dalam > ambang
        return {'kering_ha': round(float(kering.sum() * ha)), 'kering_persen': round(100 * float(kering.mean()), 1),
                'muka_air_rata_m': round(float(dalam.mean()), 2),
                'bekas_terbakar_kering_ha': round(float((kering & terbakar[lahan_m]).sum() * ha))}

    Hk, Wk = kg['bentuk']

    def gambar(nilai, batas, palet, kosongkan_di_bawah=None):
        kelas = sm.digitize1(nilai, batas)
        if kosongkan_di_bawah is not None:
            kelas[nilai < kosongkan_di_bawah] = 0
            kelas[kelas > 0] -= 1
        penuh = np.zeros(Hk * Wk, 'uint8')
        penuh[nsel] = kelas
        return sm.png(penuh.reshape(Hk, Wk), palet)

    def dalam_png(b):
        return {str(d): gambar(v, sm.BATAS_DALAM, sm.WARNA_DALAM) for d, v in b.items()}

    def naik_png(atas, bawah):
        return {str(d): gambar(bawah[d] - atas[d], sm.BATAS_NAIK, sm.WARNA_NAIK, kosongkan_di_bawah=sm.BATAS_NAIK[0])
                for d in atas}

    basah_pompa = ((z - h2) > ambang) & ((z - h3) <= ambang) & ~tetap_p
    basah_total = ((z - h1) > ambang) & ((z - h3) <= ambang) & ~tetap_p
    v_pompa = float(sum(kebutuhan) * 1.0)
    return {
        'khg_id': khg_id, 'nama': g['meta']['nama'], 'varian': g['meta'].get('varian'), 'skenario': skenario,
        'gambut': gambut, 'sumber_pompa': sumber_pompa, 'parameter': p,
        'grid': {'sel_m': round(kg['dx'], 1), 'sel': int(len(nsel)), 'sel_kanal': int(tetap.sum()),
                 'sel_dipompa': int(dipompa.sum()), 'dem': g['meta'].get('dem'), 'dibuat': g['meta'].get('dibuat')},
        'luas_ha': round(len(nsel) * ha),
        'sebelum': ringkas(h1), 'sesudah': ringkas(h2), 'pompa': ringkas(h3),
        'seri': {'sebelum': seri1, 'sesudah': seri2, 'pompa': seri3},
        'bagi_air': {
            'jalur': len(jalur) > 0, 'pompa_terdata': len(pompa),
            'kebutuhan_m3_hari': [round(v) for v in kebutuhan],
            'kebutuhan_total_m3': round(v_pompa),
            'kebutuhan_puncak_l_s': round(max(kebutuhan, default=0) / 86.4, 1),
            'kapasitas_m3_hari': round(kapasitas_hari) if pompa else None,
            'tambahan_simpanan_m3': round(tambah_simpan),
            'terbasahi_pompa_ha': round(float(basah_pompa.sum() * ha)),
            'terbasahi_total_ha': round(float(basah_total.sum() * ha)),
        },
        'peta': {
            'sudut': kg['sudut'],
            'hari': simpan_bingkai,
            'sebelum': dalam_png(b1), 'sesudah': dalam_png(b2), 'pompa': dalam_png(b3),
            'naik_pompa': naik_png(b3, b2), 'naik_total': naik_png(b3, b1),
            'legenda': {'kedalaman': {'batas': sm.BATAS_DALAM, 'warna': sm.WARNA_DALAM},
                        'kenaikan': {'batas': sm.BATAS_NAIK, 'warna': sm.WARNA_NAIK}},
        },
    }
