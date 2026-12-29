# คาราโอเกะ

โปรแกรม Windows ค้นเพลงจาก YouTube ตัดเสียงร้องด้วย AI (Demucs) และขึ้นเนื้อเพลงตามจังหวะ
ใช้ร้องส่วนตัวเท่านั้น เพลงเป็นลิขสิทธิ์ของเจ้าของ ห้ามนำไฟล์ที่ได้ไปเผยแพร่

## ติดตั้ง

ดาวน์โหลด `KaraokeSetup.exe` จากหน้า Releases แล้วเปิด ไม่ต้องใช้สิทธิ์แอดมิน

- Windows 10/11 64-bit พื้นที่ว่างในไดรฟ์ C อย่างน้อย 12 GB
- ครั้งแรกจะดาวน์โหลด AI ประมาณ 3 GB ถ้ามีการ์ดจอ NVIDIA (ไม่มีก็ใช้ได้ แต่ช้ากว่า)
- เพลงเก็บที่ `Music\Karaoke` ย้ายได้ในหน้าตั้งค่า

## ออกเวอร์ชันใหม่

1. สร้างไฟล์ติดตั้ง โดยเพิ่มเลขเวอร์ชันทุกครั้ง (ใส่ `-Repo` แค่ครั้งแรก)

   ```powershell
   powershell -ExecutionPolicy Bypass -File build.ps1 -Version 1.0.1 -Repo ชื่อผู้ใช้/ชื่อรีโป
   ```

2. ใน GitHub เลือก Releases → Draft a new release
3. ตั้ง tag ให้ตรงกับเวอร์ชัน เช่น `v1.0.1`
4. แนบ `dist\KaraokeSetup.exe` โดยไม่เปลี่ยนชื่อไฟล์ แล้วกด Publish release

โปรแกรมที่ติดตั้งแล้วจะเห็นเวอร์ชันใหม่ตอนเปิดครั้งถัดไป รีโปต้องเป็น public
ก่อนติดตั้งอัปเดต โปรแกรมจะเทียบไฟล์กับรหัส SHA-256 ที่ GitHub คำนวณไว้

ต้องมี [Inno Setup 7](https://jrsoftware.org/isdl.php) ที่ `%USERPROFILE%\.innosetup`

## ไฟล์

| ไฟล์ | หน้าที่ |
|---|---|
| `desktop.py` | หน้าต่างโปรแกรม |
| `server.py` | ค้นหา โหลด ตัดเสียงร้อง คิว เนื้อเพลง |
| `library.py` | โฟลเดอร์เก็บเพลงและการย้าย |
| `updater.py` | อัปเดตโปรแกรมและตัวโหลด YouTube |
| `web/` | หน้าจอ |
| `installer/Karaoke.iss` | ตัวติดตั้ง |

## ฟอนต์

TH Sarabun New © 2010–2011 SIPA ออกแบบโดย Suppakit Chalermlarp ใช้ตามสัญญาอนุญาต [GNU GPL v2 ขึ้นไป พร้อมข้อยกเว้นสำหรับฟอนต์](https://www.gnu.org/licenses/old-licenses/gpl-2.0.html)
