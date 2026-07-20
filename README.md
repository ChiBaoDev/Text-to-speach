# Text-to-speach

Tool Colab đọc phụ đề SRT thành file MP3, tạo từng câu bằng nhiều luồng rồi ghép đúng thứ tự với khoảng nghỉ tự nhiên giữa các câu.

## File chính

- `SRT_to_MP3_FAST_lien_mach.ipynb`: notebook chạy trực tiếp trên Google Colab.
- `srt_to_mp3_fast.py`: script CLI chạy được trên Colab, Windows, Linux hoặc macOS.
- `requirements.txt`: thư viện Python cần cài.

## Cách dùng nhanh trên Google Colab

1. Vào Google Colab.
2. Chọn `File` → `Open notebook` → tab `GitHub`.
3. Dán URL repo: `https://github.com/ChiBaoDev/Text-to-speach`.
4. Mở `SRT_to_MP3_FAST_lien_mach.ipynb`.
5. Chạy cell cài thư viện.
6. Chạy cell cấu hình, giữ mặc định nếu muốn giọng Việt Nam tốc độ bình thường và nghỉ tự nhiên.
7. Upload file `.srt`.
8. Chạy cell tạo giọng và ghép MP3.
9. Tải file `output.mp3` về máy.

Notebook không căn thời gian theo subtitle. Nó đọc toàn bộ nội dung SRT ở tốc độ bình thường, tự thêm khoảng nghỉ tự nhiên giữa các câu, nên MP3 xuất ra có thể dài hơn thời lượng video gốc.

## Cấu hình quan trọng

- `LANGUAGE = "vi"`: mã ngôn ngữ cho gTTS. Ví dụ: `vi`, `en`, `ja`, `ko`, `zh-CN`.
- `WORKERS = 8`: số luồng tạo audio song song. Nếu bị lỗi mạng hoặc giới hạn request, giảm còn `3` hoặc `4`.
- `MAX_CHARS_PER_PART = 350`: câu quá dài sẽ được chia nhỏ để TTS ổn định hơn.
- `PAUSE_MS = "natural"`: khoảng nghỉ tự nhiên theo dấu câu và độ dài câu. Có thể đổi thành số ms cố định như `350`.
- `SLOW = False`: tốc độ bình thường.

## Chạy bằng CLI

Cài thư viện:

```bash
pip install -r requirements.txt
```

Cài `ffmpeg` nếu máy chưa có. Trên Colab có thể chạy:

```bash
apt-get update && apt-get install -y ffmpeg
```

Chạy chuyển SRT sang MP3:

```bash
python srt_to_mp3_fast.py input.srt -o output.mp3 --lang vi --workers 8
```

Mặc định tool dùng khoảng nghỉ tự nhiên. Ví dụ đặt khoảng nghỉ cố định 350ms giữa câu:

```bash
python srt_to_mp3_fast.py input.srt -o output.mp3 --pause-ms 350
```

Ví dụ ép lại chế độ nghỉ tự nhiên:

```bash
python srt_to_mp3_fast.py input.srt -o output.mp3 --pause-ms natural
```

## Ghi chú

- Tool dùng `gTTS`, nên cần internet.
- File SRT được đọc thử nhiều encoding phổ biến: UTF-8, UTF-16, CP1258, Latin-1.
- Các đoạn audio được tạo song song nhưng luôn ghép lại đúng thứ tự subtitle.
- Khoảng nghỉ tự nhiên mặc định dao động khoảng 220-900ms tùy dấu câu và độ dài câu.
- Nếu SRT rất dài và gTTS báo lỗi/rate limit, hãy giảm `WORKERS` và chạy lại.
