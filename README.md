# QuotaNode Cloud

Flask API dan dashboard untuk menerima telemetri QuotaNode dan menyimpan riwayat di PostgreSQL Neon. Target hostingnya Vercel.

## Alur kerja sistem

```text
Monitoring kuota (sudah diuji)     Penerusan sensor (rancangan)
┌──────────────────────────────┐   ┌────────────────────────────────┐
│ Jaringan seluler by.U        │   │ Sensor DHT + NodeMCU NODE-001  │
│ Sinyal dan kuota SIM         │   │ Suhu, kelembapan, nomor urut   │
└─────┬────────────────────────┘   └─────┬──────────────────────────┘
      │ USSD dan status modem            │ HTTP lewat Wi-Fi lokal
      ▼                                  ▼
┌─────┴──────────────────────────────────┴──────────────────────────┐
│ Gateway QuotaNode                                                 │
│ ESP32 WROVER mengendalikan A7670E lewat UART dan AT Command       │
└─────┬──────────────────────────────────┬──────────────────────────┘
      │ HTTPS via by.U                   │ HTTPS via by.U
      ▼                                  ▼
┌──────────────────────────────┐   ┌────────────────────────────────┐
│ API Flask di Vercel          │   │ API server milik NODE-001      │
│ POST /api/data               │   │ Menerima data sensor           │
│ Simpan ke PostgreSQL Neon    │   │ dengan ID dan nomor urut       │
└─────┬────────────────────────┘   └────────────────────────────────┘
      │ Telemetri melalui API Flask
      ▼
┌──────────────────────────────┐
│ Dashboard QuotaNode          │
└──────────────────────────────┘
```

Pada rancangan penerusan data, NodeMCU terhubung langsung ke Wi-Fi `QuotaNode-Gateway` yang dibuat ESP32 WROVER. Gateway mengirim data sensor ke server milik `NODE-001` lewat jaringan seluler by.U. Dashboard QuotaNode menampilkan telemetri gateway melalui API Flask di Vercel.

## Progres perangkat

- ESP32 WROVER mengendalikan modem A7670E untuk membaca sisa kuota SIM by.U lewat USSD. Pada uji perangkat, gateway mengirim hasil pembacaan lewat HTTPS dan API QuotaNode merespons HTTP `201`.
- Dashboard QuotaNode menampilkan status gateway, kekuatan sinyal, sisa kuota, dan masa berlaku kuota.

## Integrasi node sensor

Gateway dirancang untuk meneruskan data sensor. NodeMCU `NODE-001` membaca suhu dan kelembapan dari sensor DHT, lalu mengirim data lewat Wi-Fi lokal ke WROVER. WROVER meneruskan data via A7670E ke API milik node. Dashboard QuotaNode tetap menerima telemetri monitoring gateway.

Tahap berikutnya adalah uji lokal 10 paket bernomor 1–10 dengan suhu contoh 27,4 °C dan kelembapan 65%. Uji lokal lulus jika semua paket mendapat HTTP `200` dan nomor urutnya tercatat di gateway. Pengiriman ke server sensor diuji setelah jalur lokal lulus.

## Konfigurasi

- Atur QUOTANODE_DB_BACKEND=postgresql pada environment backend.
- Atur DATABASE_URL ke URL pooled Neon.
- Atur NODE_API_TOKEN untuk autentikasi pengirim telemetri.
- Siapkan skema migrations/V001.sql pada database yang dituju sebelum menjalankan uji integrasi.

Untuk pengembangan lokal, pasang dependency dari requirements.txt dan jalankan app.py dari folder ini. Sketch firmware disimpan di workspace lokal. Simulator mandiri dan data SQLite terdahulu berada di proyek QuotaNode lokal.

## Struktur repo

- app.py memuat Flask dan route API.
- migrations/ memuat skema PostgreSQL.
- templates/ dan static/ memuat tampilan dashboard.
- tests/ memuat pengujian Python dan dashboard.

## Menjalankan tes

Dari root repo, jalankan:

    python -m unittest discover
    node --test tests/test_dashboard.cjs
