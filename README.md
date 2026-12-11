# QuotaNode Cloud

Repositori backend dan dashboard untuk tugas akhir **Rancang Bangun Gateway IoT dan Dashboard Monitoring Menggunakan Modul A7670E Berbasis AT Command dan USSD**.

ESP32 WROVER mengendalikan modem A7670E untuk membaca sisa kuota SIM by.U dan mengirim telemetri ke API Flask. Dashboard menampilkan status gateway, operator, sinyal, kuota, masa aktif paket, dan riwayat. Tahap pengembangan berikutnya menambahkan fungsi gateway untuk meneruskan pengukuran dari NodeMCU ke server milik node.

## Daftar isi

- [Status pengembangan](#status-pengembangan)
- [Arsitektur sistem](#arsitektur-sistem)
- [Alur kerja sistem](#alur-kerja-sistem)
- [Quick start](#quick-start)
- [Konfigurasi](#konfigurasi)
- [Referensi API](#referensi-api)
- [Database dan hosting](#database-dan-hosting)
- [Struktur repositori](#struktur-repositori)
- [Pengujian](#pengujian)

## Status pengembangan

| Bagian | Status |
| --- | --- |
| Komunikasi WROVER dan A7670E | Log perangkat menunjukkan modem merespons perintah AT melalui UART1 pada 115200 baud. RX WROVER memakai GPIO25 dan TX memakai GPIO26. |
| Pembacaan kuota dan pengiriman telemetri | Pada uji perangkat, modem menerima balasan USSD by.U. Firmware berhasil mengambil sisa kuota dan masa aktif, lalu menerima HTTP `201` saat mengirim hasilnya ke API QuotaNode. |
| Dashboard monitoring | Kode menyediakan status perangkat dari heartbeat terakhir, tampilan sinyal dan kuota, serta riwayat. Data perangkat dan simulasi dapat dilihat berdasarkan sumbernya. |
| Integrasi node sensor | Rancangan. Uji Wi-Fi lokal dilakukan sebelum uji penerusan data lewat LTE ke server milik node. |

## Arsitektur sistem

```mermaid
flowchart TB
    dht["Sensor DHT"] -.->|"GPIO"| sensorNode["NodeMCU · NODE-001"]
    sensorNode -.->|"HTTP melalui Wi-Fi lokal"| gateway["Gateway · ESP32 WROVER"]
    gateway <-->|"UART · perintah AT dan respons"| modem["A7670E · SIM by.U"]
    modem <-->|"USSD · sisa kuota dan masa aktif"| operator["Layanan USSD by.U"]
    modem -->|"HTTPS melalui LTE by.U"| cloudApi["API QuotaNode · Flask di Vercel"]
    cloudApi <-->|"Simpan dan baca telemetri"| storage[("PostgreSQL Neon")]
    web["Dashboard di browser"] <-->|"HTTPS · status, data terbaru, riwayat"| cloudApi
    modem -.->|"HTTPS melalui LTE by.U"| sensorApi["API server milik NODE-001"]
```

- **Monitoring gateway.** WROVER menjalankan perintah AT melalui A7670E. Modem memakai USSD untuk meminta informasi kuota dan koneksi data seluler untuk mengirim telemetri. Browser mengambil data melalui Flask. Flask yang mengakses database.
- **Penerusan data sensor.** Garis putus-putus menandai rancangan. Sensor DHT terpasang pada NodeMCU yang terhubung ke Wi-Fi lokal `QuotaNode-Gateway` buatan WROVER. WROVER menerima data pengukuran dan meminta A7670E mengirimkannya ke API milik `NODE-001`. Tujuan HTTPS ditentukan dalam konfigurasi gateway. Jalur ini menggunakan kuota SIM by.U di A7670E.

## Alur kerja sistem

```mermaid
flowchart TB
    subgraph G["Gateway IoT"]
        direction TB
        START([Mulai]) --> INIT["Inisialisasi WROVER dan A7670E"]
        INIT --> TICK["Siklus heartbeat"]
        TICK --> READY{"Modem merespons?"}
        READY -->|Tidak| RETRY["Catat gagal, coba pada siklus berikutnya"]
        RETRY --> TICK
        READY -->|Ya| STATUS["Cek registrasi jaringan, baca sinyal dan operator sesuai jadwal"]
        STATUS --> SEND["Kirim heartbeat dan status kuota terbaru"]
        SEND --> RESULT["Catat kode HTTP atau timeout"]
        RESULT -->|Belum waktunya USSD| TICK
        RESULT -->|Jadwal USSD tiba dan waktu cukup| CHECK["Kirim AT+CUSD dan tunggu balasan"]
        CHECK --> READ{"Kuota berhasil dibaca?"}
        READ -->|Ya| QUOTA["Ambil sisa kuota dan masa aktif"]
        READ -->|Tidak| FAIL["Catat gagal atau timeout"]
        QUOTA --> TICK
        FAIL --> TICK
    end
    subgraph B["Backend Flask"]
        direction TB
        RECEIVE["Terima POST /api/data"] --> VALID{"Permintaan valid?"}
        VALID -->|Tidak| ERROR["Kirim respons kesalahan"]
        VALID -->|Ya| SAVE["Simpan telemetri"]
        SAVE --> DB[("Database")]
        DB -->|Penyimpanan berhasil| CREATED["Balas HTTP 201"]
        GET["Layani permintaan baca dari dashboard"]
        GET <-->|Baca telemetri| DB
    end
    subgraph W["Website monitoring"]
        direction TB
        POLL["Minta status, data terbaru, dan riwayat"] --> SHOW["Tampilkan hasil dan status kuota"]
        SHOW --> WAIT["Tunggu jadwal penyegaran"]
        WAIT --> POLL
    end
    G -->|Heartbeat melalui HTTPS| B
    B <-->|Status, data terbaru, dan riwayat| W
```

1. **Gateway.** WROVER memeriksa apakah modem merespons. Jika siap, WROVER mengecek registrasi jaringan lalu mengirim heartbeat setiap 30 detik. Jika modem tidak merespons atau pengiriman gagal, firmware mencatat kegagalan dan mencoba lagi sesuai jadwal. Cek USSD dijadwalkan setiap 30 menit pada mode pengembangan atau 2 jam pada mode normal. Hasil cek ikut pada heartbeat berikutnya.
2. **Backend.** Flask memvalidasi permintaan masuk. Pelaporan yang valid disimpan dan mendapat balasan HTTP `201` setelah penyimpanan berhasil. Jika permintaan ditolak, Flask mengirim kode kesalahan ke gateway.
3. **Dashboard.** Browser meminta status, data terbaru, dan riwayat dari Flask. Halaman menyegarkan data setiap 10 detik selama terbuka.

Dashboard menampilkan **Aman** di atas 2 GB, **Peringatan** pada 1–2 GB, dan **Kritis** di bawah 1 GB. Nilai kosong tampil sebagai **Belum diketahui**. Status pemeriksaan kuota menunjukkan jika pembaruan gagal, terpisah dari status berdasarkan nilai kuota.

## Quick start

Siapkan Git, Python 3.11 atau yang lebih baru, dan PowerShell. Jalankan dari direktori tempat proyek akan disimpan.

```powershell
git clone https://github.com/rxl-Tech01/quotanode-cloud.git
Set-Location quotanode-cloud
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
$env:QUOTANODE_DB_BACKEND = "sqlite"
.\.venv\Scripts\python.exe app.py
```

Buka [dashboard lokal](http://127.0.0.1:5000). Flask menyiapkan database lokal `monitoring.sqlite3` saat diperlukan. Pada awalnya riwayat dapat kosong. Untuk mengisi satu pembacaan contoh, kirim payload simulasi pada bagian [Referensi API](#referensi-api) ke server lokal. Gunakan `Ctrl+C` untuk menghentikan Flask.

## Konfigurasi

Aplikasi membaca variabel dari environment proses. Isi konfigurasi lokal melalui PowerShell dan konfigurasi layanan cloud melalui pengaturan Vercel.

| Variabel | Nilai atau fungsi |
| --- | --- |
| `QUOTANODE_DB_BACKEND` | `sqlite` untuk lokal dan `postgresql` untuk PostgreSQL. Default `sqlite`. |
| `DATABASE_URL` | URL koneksi PostgreSQL saat mode `postgresql` dipilih. Gunakan URL pooled Neon untuk aplikasi cloud. |
| `NODE_API_TOKEN` | Token pengirim telemetri. Isi pada backend cloud dan pada konfigurasi lokal perangkat pengirim dengan nilai yang sesuai. |
| `NODE_ID` | ID bawaan perangkat untuk status ketika belum ada data. Default `NODE-001`. |
| `HEARTBEAT_TIMEOUT` | Batas waktu heartbeat untuk penilaian status perangkat, dalam detik. Default `180`. |
| `DEMO_MODE` | Mode demo. Default `false`. |
| `FLASK_HOST`, `FLASK_PORT` | Alamat dan port saat menjalankan `app.py` langsung. Default `127.0.0.1` dan `5000`. |

Simpan nilai kredensial di environment deployment atau konfigurasi lokal perangkat.

## Referensi API

| Metode dan path | Fungsi |
| --- | --- |
| `POST /api/data` | Terima satu pembacaan telemetri dalam JSON. |
| `GET /api/status` | Baca status backend dan perangkat berdasarkan heartbeat, serta ringkasan simulasi. |
| `GET /api/data/latest?source=hardware` | Baca pembacaan terbaru dari sumber yang dipilih. |
| `GET /api/data/history?source=hardware&limit=10` | Baca riwayat. Nilai `limit` antara 1 dan 100. |

Data perangkat memakai `source: "hardware"`. Contoh atau simulator memakai `source: "simulation"`. Endpoint data terbaru dan riwayat juga menerima filter `source=all`.

### Contoh pembacaan simulasi

```json
{
  "device_id": "DEMO-001",
  "source": "simulation",
  "operator": "by.U",
  "signal": 25,
  "quota_status": "success",
  "quota": 3.5
}
```

Kirim JSON di atas melalui `POST /api/data` dengan `Content-Type: application/json`. Jika backend mengatur `NODE_API_TOKEN`, tambahkan header `Authorization: Bearer <TOKEN>` atau `X-API-Key: <TOKEN>`.

Untuk mencoba dari terminal PowerShell kedua, kirim contoh yang sama ke server lokal.

```powershell
$base = 'http://127.0.0.1:5000'
$headers = @{}
if ($env:NODE_API_TOKEN) {
    $headers['X-API-Key'] = $env:NODE_API_TOKEN
}
$payload = '{"device_id":"DEMO-001","source":"simulation","operator":"by.U","signal":25,"quota_status":"success","quota":3.5}'
Invoke-RestMethod -Method Post -Uri "$base/api/data" -Headers $headers -ContentType 'application/json' -Body $payload
Invoke-RestMethod -Uri "$base/api/data/latest?source=simulation"
```

Buka tab **Simulasi** di dashboard untuk melihat data contoh. Jika server lokal memakai token, samakan nilai `NODE_API_TOKEN` di kedua terminal.

| Respons POST | Arti |
| --- | --- |
| `201 Created` | Telemetri berhasil disimpan. |
| `400 Bad Request` | JSON atau nilai field tidak valid. |
| `401 Unauthorized` | Token tidak ada atau tidak cocok saat autentikasi dikonfigurasi. |
| `415 Unsupported Media Type` | Permintaan tidak dikirim sebagai JSON. |

## Database dan hosting

| Komponen | Peran |
| --- | --- |
| Flask | Menerima telemetri, memvalidasi payload, dan melayani permintaan dashboard. |
| Vercel | Menjalankan backend Flask dan menyajikan dashboard untuk lingkungan cloud. |
| PostgreSQL Neon | Menyimpan telemetri cloud ketika backend dikonfigurasi untuk PostgreSQL. |
| SQLite | Menyimpan telemetri dalam file lokal untuk pengembangan. |

Skema PostgreSQL ada di [migrations/V001.sql](migrations/V001.sql). Tabel `readings` menyimpan pembacaan dan waktu penerimaan. Tabel `schema_migrations` mencatat versi skema. Siapkan skema di database lingkungan yang dituju sebelum menguji koneksi PostgreSQL. Skrip `migrate_postgres.py` saat ini menolak koneksi sampai target migrasi disetujui. Quick start dengan SQLite tidak memerlukan skrip tersebut.

## Struktur repositori

```text
quotanode-cloud/
├── app.py                     Aplikasi Flask dan REST API
├── hardware_status.py         Penilaian status perangkat dari heartbeat
├── database_boundary.py       Kontrak akses telemetri
├── sqlite_repository.py       Implementasi penyimpanan SQLite
├── postgresql_repository.py   Implementasi penyimpanan PostgreSQL
├── in_memory_repository.py    Penyimpanan dalam memori untuk pengujian
├── migrations/                Skema PostgreSQL
├── templates/                 Template dashboard
├── static/                    CSS dan JavaScript dashboard
├── tests/                     Tes backend dan dashboard
└── requirements.txt           Dependensi runtime Python
```

Firmware gateway dan sketch uji hotspot disimpan di workspace perangkat. Repositori ini menyediakan backend dan dashboard.

## Pengujian

### Tes backend dan dashboard

Dari root repositori, gunakan virtual environment dari [Quick start](#quick-start). Siapkan Node.js untuk tes dashboard.

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m unittest discover
node --test tests/test_dashboard.cjs
```

### Uji perangkat

| Tahap | Langkah | Kriteria lulus |
| --- | --- | --- |
| Monitoring gateway | Amati log WROVER saat mengecek kuota by.U dan mengirim heartbeat. Cocokkan hasil dengan pembacaan terbaru di dashboard mode perangkat. | Serial menunjukkan hasil kuota dan masa aktif yang berhasil diambil serta HTTP `201`. Pembacaan yang sesuai terlihat di dashboard. |
| Sensor melalui Wi-Fi lokal | Kirim 10 paket dari NodeMCU ke gateway dengan sequence 1–10, suhu contoh 27,4 °C, dan kelembapan 65%. | Node menerima 10 respons HTTP `200` dan log gateway mencatat semua sequence. |
| Penerusan ke server node | Setelah uji lokal lulus, kirim paket melalui gateway dan A7670E ke API milik node. | Sequence, suhu, dan kelembapan yang dikirim cocok dengan data baru yang tercatat di server milik node. |

Dua tahap sensor masih berupa rencana uji. Simpan log pengirim dan penerima untuk membuktikan hasil setiap tahap.
