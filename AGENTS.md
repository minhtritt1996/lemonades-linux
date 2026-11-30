# Quy tắc bắt buộc — `lemonades-linux`

Áp dụng cho mọi thay đổi trong repository này (kernel mainline Linux + Denial Mobile cho
OnePlus 9R / `lemonades` / SM8250, boot qua XBL -> ABL gốc của OnePlus bằng `boot.img` v2 + `dtbo.img` trống).

## 1. Bất biến

1. **Bảo vệ UFS (chỉ flash `boot` / `dtbo` khi được yêu cầu).** Cấm `fastboot erase`, `fastboot flash` hay `dd` vào bất kỳ phân vùng UFS quan trọng nào (`xbl`, `abl`, `modem`, `persist`, `super`, ...) nếu người dùng chưa yêu cầu rõ. Thử nghiệm mặc định dùng `fastboot boot` hoặc `scripts/flash-boot-ab.sh --yes`.
2. **Quy trình flash A/B (KHÔNG chuyển slot bằng `qbootctl -s`).**
   - Flash `boot.img` thử nghiệm trực tiếp vào **slot đang chạy hiện hữu** (`boot_a` nếu đang chạy `_a`, `boot_b` nếu đang chạy `_b`) bằng `scripts/flash-boot-ab.sh --yes` (ghi `conv=fsync`, `sync`, đọc lại sha256, kiểm `dtbo_*` sạch) rồi `reboot` — **không** đổi active slot, để ABL tự fallback sang slot dự phòng nếu boot lỗi.
   - Sau khi xác nhận kernel mới chạy ổn trên slot hiện tại, flash đồng bộ sang **slot dự phòng** bằng `scripts/flash-boot-ab.sh --sync-backup --yes`.
   - **Cấm chạy `qbootctl -s <slot>`**: tránh hoàn toàn bug đảo ngược TypeGUID với cờ `Active` trên LUN 4 khiến ABL báo `Failed to load/authenticate boot image: Device Error`. Chỉ chuyển slot khi thật sự cần bằng `fastboot --set-active=<a|b>`. `slot-success.service` (`units=denial.service sshd.service`, `settle=60`) tự đánh dấu slot thành công.
3. **`upstream/` read-only.** `upstream/linux` phải luôn sạch và đúng commit trong `patches/linux/UPSTREAM`. Không sửa, không tạo file trong `upstream/`.
4. **Patch-first.** Mọi thay đổi kernel chỉ tồn tại dưới dạng patch trong `patches/linux/lemonades/` và được liệt kê trong `patches/linux/series`. Thử nghiệm trong `build/linux/`, xác nhận xong mới `./build.sh export-patches` để giữ repo nhẹ.
5. **Không hardcode đường dẫn tuyệt đối** trong script/tài liệu; suy dẫn từ gốc repository.

## 2. Nguồn giá trị phần cứng

- DTS nền chính: `patches/linux/lemonades/0001-arm64-dts-qcom-add-oneplus-lemonades.patch` (`sm8250-oneplus-common.dtsi` + `sm8250-oneplus-lemonades.dts` theo kiến trúc Nura OS 7.2: hỗ trợ DisplayPort + HDMI Audio + USB 3.0 + OTG + dual `nxp,tfa9874` + `samsung,amb655x` + `syna,s3908` + `bq27541` + `qca6390` + USB-PD 9V).
- Tham số `boot.img` v2 chuẩn ABL OnePlus 9R: `pagesize=4096`, `header_version=2`, `--kernel_offset 0x8000`, `--ramdisk_offset 0x1000000`, `--tags_offset 0x100`, `--dtb_offset 0x1f00000`, `dtbo.img` trống.

## 3. Kiểm chứng

- `./build.sh check` trước khi commit: apply `series` lên cây sạch + build kernel & `sm8250-oneplus-lemonades.dtb`.
- Không tuyên bố "chạy được" khi chưa có log/ảnh chụp từ máy.

## 4. Cấu trúc

```text
patches/linux/series        thứ tự patch
patches/linux/lemonades/    patch delta cho OnePlus 9R (lemonades)
configs/linux/              fragment Kconfig
scripts/                    build, đóng gói boot.img v2 + dtbo.img trống, mkinitramfs
initramfs/                  init (PID 1) và helper nằm trong ramdisk
build/                      cây build cô lập + build/out
```
