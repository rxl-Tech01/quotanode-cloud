# QuotaNode Cloud

Flask API dan dashboard untuk menerima telemetri QuotaNode dan menyimpan riwayat di PostgreSQL Neon. Target hostingnya Vercel.

## Konfigurasi

- Atur QUOTANODE_DB_BACKEND=postgresql pada environment backend.
- Atur DATABASE_URL ke URL pooled Neon.
- Atur NODE_API_TOKEN untuk autentikasi pengirim telemetri.
- Siapkan skema migrations/V001.sql pada database yang dituju sebelum menjalankan uji integrasi.

Untuk pengembangan lokal, pasang dependency dari requirements.txt dan jalankan app.py dari folder ini. Firmware, simulator mandiri, dan data SQLite terdahulu berada di proyek QuotaNode lokal.

## Struktur repo

- app.py memuat Flask dan route API.
- migrations/ memuat skema PostgreSQL.
- templates/ dan static/ memuat tampilan dashboard.
- tests/ memuat pengujian Python dan dashboard.

## Menjalankan tes

Dari root repo, jalankan:

    python -m unittest discover
    node --test tests/test_dashboard.cjs
