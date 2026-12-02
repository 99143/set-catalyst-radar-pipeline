# SET Catalyst Radar (Personal) — Automated Pipeline

ไปป์ไลน์อัตโนมัติ (Python + GitHub Actions) สำหรับดึงข่าวประกาศตลาดหลักทรัพย์แห่งประเทศไทย (SET / mai) และราคาปิด/วอลุ่ม (`yfinance` `.BK`) วิเคราะห์ด้วย **Google Gemini API** (Structured JSON Output) แล้วสร้างไฟล์ `docs/latest.json` และ `docs/briefs/YYYY-MM-DD_{AM|PM}.json` ให้แอป Android **SET Catalyst Radar (Personal)** ดึงไปแสดงผลฟรีผ่าน GitHub Pages

- **รอบทำงานอัตโนมัติ (จันทร์–ศุกร์):**
  - **AM (`09:00 ICT` / `02:00 UTC`):** ข่าวหลังตลาดปิดเมื่อวานถึงเช้าก่อนเปิดตลาด
  - **PM (`17:30 ICT` / `10:30 UTC`):** ข่าวระหว่างวัน งบหลังตลาดปิด และราคาปิดวัน (EOD)
- **ความปลอดภัย (DevSecOps):** ไม่ฝัง API Key ในโค้ด ใช้ GitHub Secrets เท่านั้น, ครอบข้อความข่าวด้วย `<source_data>...</source_data>` เพื่อป้องกัน Prompt Injection, และตรวจ JSON Schema เข้มงวดก่อนเขียนไฟล์

---

## วิธีติดตั้งและใช้งานฟรีบน GitHub (5 ขั้นตอน)

### ขั้นตอนที่ 1: สร้าง GitHub Repository ใหม่
1. เข้า [github.com/new](https://github.com/new) และสร้าง Repository ใหม่ (เช่น `set-catalyst-radar-pipeline`)
   - หากใช้ GitHub Free และต้องการเปิด GitHub Pages ฟรี ให้เลือกเป็น **Public** (ข้อมูลใน `docs/latest.json` เป็นสรุปข่าวตลาดสาธารณะ ไม่มีรหัสลับหรือข้อมูลส่วนตัว)
2. อัปโหลดไฟล์ทั้งหมดในโฟลเดอร์นี้ขึ้นสาขา `main`:
   ```bash
   git init
   git add .
   git commit -m "init: SET Catalyst Radar automated pipeline"
   git branch -M main
   git remote add origin https://github.com/<USERNAME>/set-catalyst-radar-pipeline.git
   git push -u origin main
   ```

### ขั้นตอนที่ 2: เพิ่ม `GEMINI_API_KEY` ใน GitHub Secrets
1. สร้าง API Key ฟรีจาก [Google AI Studio](https://aistudio.google.com/apikey)
2. ใน GitHub Repo ไปที่ **Settings → Secrets and variables → Actions → New repository secret**
3. ใส่ชื่อ `GEMINI_API_KEY` และวางค่า API Key แล้วกด **Add secret**
4. *(ตัวเลือก)* หากต้องการเปลี่ยนโมเดลจากค่าเริ่มต้น `gemini-3.8-flash` (เช่น ใช้ `gemini-4-hydrogen`) ให้เพิ่ม **Variable** ชื่อ `GEMINI_MODEL` ในแท็บ **Variables**

### ขั้นตอนที่ 3: เปิดใช้งาน GitHub Pages ที่โฟลเดอร์ `/docs`
1. ไปที่ **Settings → Pages**
2. ตรง **Build and deployment → Source** เลือก **Deploy from a branch**
3. เลือก Branch: `main` และ Folder: `/docs` แล้วกด **Save**
4. รอประมาณ 1–2 นาที GitHub จะสร้างลิงก์ให้ในรูปแบบ:
   ```text
   https://<USERNAME>.github.io/set-catalyst-radar-pipeline/latest.json
   ```

### ขั้นตอนที่ 4: ทดสอบรัน Workflow ด้วยมือครั้งแรก
1. ไปที่แท็บ **Actions → SET Catalyst Radar Pipeline → Run workflow**
2. เลือก `session` (`AM` หรือ `PM`) และตั้ง `dry_run` เป็น `false` (หรือ `true` เพื่อทดสอบด้วยข้อมูลตัวอย่างก่อนใส่ API Key) แล้วกด **Run workflow**
3. เมื่อรันเสร็จ ตรวจสอบว่าเปิดลิงก์ `https://<USERNAME>.github.io/set-catalyst-radar-pipeline/latest.json` แล้วเห็นข้อมูล JSON

### ขั้นตอนที่ 5: นำลิงก์ไปวางในแอป Android
- คัดลอก URL `https://<USERNAME>.github.io/set-catalyst-radar-pipeline/latest.json` ไปวางในหน้า **Settings → Feed URL** ของแอป Android **SET Catalyst Radar (Personal)**

---

## การทดสอบบนเครื่อง (Local Dry-Run & Tests)

ทดสอบรันแบบ Offline โดยไม่ต้องใช้ API Key:
```bash
python -m src.main --session AM --dry-run --output-dir docs
```

รันชุดทดสอบอัตโนมัติ:
```bash
pytest -v
```

---

## โครงสร้างโค้ดแบบ Pluggable Adapters
- `src/adapters/news_source.py` — `NewsSourceAdapter` (ABC), `SetNewsAdapter` (ดึงข่าวสาธารณะ SET พร้อม fallback เมื่อโดนบล็อก/เปลี่ยนโครงสร้าง), `SettradeRssAdapter` (ตัวเลือกเสริมสำหรับบทวิเคราะห์โบรกเกอร์), `FixtureNewsAdapter`
- `src/adapters/market_price.py` — `MarketPriceAdapter` (ABC), `YFinancePriceAdapter` (ดึง `.BK` พร้อม throttling + retry/backoff กัน HTTP 429), `FixturePriceAdapter`
- `src/scorer/gemini_scorer.py` — `GeminiScorer` (`google-genai` SDK + Prompt 1 + Strict `response_schema` + `<source_data>` XML isolation) และ `DryRunScorer`
- `src/prefilter.py` — กรองข่าวธุรการ/ข่าวซ้ำก่อนส่งเข้า AI
- `src/models.py` — โมเดลข้อมูลและตัวตรวจ JSON Schema ตามสัญญา Section 3.1

## ข้อควรทราบ (Caveats)
- **ใช้งานส่วนตัวเท่านั้น:** `SetNewsAdapter` และ `yfinance` ดึงข้อมูลสาธารณะเพื่อใช้งานส่วนบุคคลแบบไม่แสวงหากำไร (ไม่เหมาะสำหรับแจกจ่ายเชิงพาณิชย์) และอาจได้รับผลกระทบหากปลายทางเปลี่ยนรูปแบบหน้าเว็บหรือจำกัดอัตราการเรียก (`HTTP 429`)
- **Gemini Free Tier:** ข้อความที่ส่งผ่าน Free Tier อาจถูกนำไปใช้ปรับปรุงบริการของ Google (หากไม่ต้องการให้เก็บ log แนะนำใช้ Paid Tier 1)
