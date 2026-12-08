---
judul: Arus perdagangan antar provinsi
kata_kunci: [perdagangan, dagang, arus barang, arus perdagangan, transaksi antar provinsi, ekspor antar provinsi, komoditas antar provinsi]
---
- HANYA ada sebagai layer peta: map_layers provinsi='ARUS PERDAGANGAN ANTAR PROVINSI' (nama TEMA, bukan provinsi). Provinsi sebenarnya ada di kolom `kabupaten`: 'DKI Jakarta', 'Sumatera Utara', 'Kep. Riau', ... dan 'Seluruh Indonesia' (semua 1.122 pasangan). Tidak ada tabel `perdagangan`.
- Dua layer per wilayah: layer='ARUS PERDAGANGAN RUPIAH' (ketebalan garis = nilai Rp) dan 'ARUS PERDAGANGAN TON' (ketebalan = volume). Geometri garis asal -> tujuan; wilayah X memuat pasangan yang asal ATAU tujuannya X.
- attrs: 'Provinsi Asal', 'Provinsi Tujuan', 'Pulau Asal', 'Pulau Tujuan', 'Transaksi' (teks "Rp ... juta"), _nilai (angka, juta Rp), 'Volume' (teks "... ton"), 'Peringkat Rupiah', 'Peringkat Ton', 'Top 5 industri (Rp)', 'Rupiah barang / jasa'.
- MENAMPILKAN jalurnya di peta: tampilkan_layer_peta(provinsi='ARUS PERDAGANGAN ANTAR PROVINSI', kabupaten='DKI Jakarta', layer='ARUS PERDAGANGAN RUPIAH'). ANGKA/tabel: jalankan_query_sql ke map_layers dgn filter provinsi & kabupaten di atas, urutkan (attrs->>'_nilai')::numeric DESC.
