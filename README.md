# Text-to-speach

Tool Colab đọc phụ đề SRT thành file MP3. Mặc định dùng Edge TTS để tránh lỗi Google TTS 429 Too Many Requests, có thể dùng OpenAI GPT API để nhận diện câu/cụm đọc tự nhiên hơn, tự gom các block bị ngắt giữa câu, tạo từng câu bằng nhiều luồng rồi ghép đúng thứ tự với khoảng nghỉ tự nhiên và tự tinh chỉnh tốc độ để MP3 không lố thời lượng SRT quá nhiều.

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
6. Chạy cell cấu hình.
7. Nếu muốn GPT nhận diện câu tự nhiên, điền API key vào `OPENAI_API_KEY` hoặc lưu secret tên `OPENAI_API_KEY` trong Colab.
8. Upload file `.srt`.
9. Chạy cell tải/nạp script mới nhất từ GitHub.
10. Chạy cell tạo giọng và ghép MP3.
11. Tải file `output.mp3` về máy.

Notebook không căn từng câu theo timestamp. Nó đọc toàn bộ nội dung SRT ở tốc độ bình thường, dùng GPT để gom/tách câu tự nhiên nếu bật `AI_SEGMENT`, tự thêm khoảng nghỉ sau từng câu/cụm đọc, rồi tăng tốc nhẹ bằng ffmpeg nếu MP3 dài hơn thời lượng SRT quá nhiều. Mặc định dùng Edge TTS nên tránh được lỗi `429 Too Many Requests` thường gặp của gTTS.

## Cấu hình quan trọng

- `LANGUAGE = "vi"`: mã ngôn ngữ. Ví dụ: `vi`, `en`, `ja`, `ko`, `zh-CN`.
- `PROVIDER = "edge"`: dùng Edge TTS mặc định để tránh lỗi 429. Có thể đổi thành `gtts` nếu muốn dùng Google TTS cũ.
- `EDGE_VOICE = None`: tự chọn giọng Edge theo ngôn ngữ; tiếng Việt mặc định là `vi-VN-HoaiMyNeural`.
- `EDGE_RATE = "+0%"`: tốc độ đọc Edge TTS, ví dụ `+10%`, `-10%`.
- `AI_SEGMENT = True`: dùng AI để nhận diện câu/cụm đọc tự nhiên, giúp tránh đọc quá liền khi SRT bị chia dòng khó hiểu.
- `AI_SEGMENT_PROVIDER = "gpt"`: dùng OpenAI GPT mặc định. Có thể đổi thành `gemini` nếu muốn dùng Gemini API.
- `OPENAI_API_KEY = ""`: OpenAI API key. Nếu để trống, tool tự đọc biến môi trường hoặc Colab secret `OPENAI_API_KEY`.
- `OPENAI_MODEL = "gpt-4o-mini"`: model GPT dùng để tách câu.
- `WORKERS = 8`: số luồng tạo audio song song. Với Edge TTS, tool tự giới hạn tối đa 3 luồng để ổn định.
- `MAX_CHARS_PER_PART = 700`: câu quá dài mới bị chia nhỏ để TTS ổn định hơn.
- `MAX_SENTENCE_CHARS = 700`: nếu phụ đề không có dấu kết câu, tool sẽ tự cắt ở ngưỡng này để tránh request quá dài.
- `MERGE_SENTENCES = True`: gom các block SRT bị ngắt giữa câu rồi đọc liền mạch khi không dùng AI hoặc khi AI lỗi.
- `PAUSE_MS = "natural"`: khoảng nghỉ tự nhiên theo dấu câu và độ dài câu. Có thể đổi thành số ms cố định như `250`.
- `FIT_TO_SRT_DURATION = True`: tự tăng tốc nếu MP3 dài hơn thời lượng SRT quá nhiều.
- `TARGET_EXTRA_SECONDS = 2.0`: cố gắng chỉ để MP3 dài hơn SRT khoảng 2 giây.
- `MAX_SPEED_FACTOR = 1.5`: tăng tốc tối đa 50% để tránh giọng quá gấp.
- `SLOW = False`: chỉ dùng khi `PROVIDER = "gtts"`.
- `RETRIES = 5`, `RETRY_DELAY = 3.0`: retry backoff tăng dần khi lỗi mạng/TTS.

## Chạy bằng CLI

Cài thư viện:

```bash
pip install -r requirements.txt
```

Cài `ffmpeg` nếu máy chưa có. Trên Colab có thể chạy:

```bash
apt-get update && apt-get install -y ffmpeg
```

Chạy chuyển SRT sang MP3, mặc định dùng Edge TTS, có gom câu và tự fit thời lượng:

```bash
python srt_to_mp3_fast.py input.srt -o output.mp3 --lang vi --workers 8
```

Chạy với GPT để nhận diện/tách câu tự nhiên hơn:

```bash
python srt_to_mp3_fast.py input.srt -o output.mp3 --ai-segment --openai-api-key sk-...
```

Hoặc đặt biến môi trường `OPENAI_API_KEY` rồi chạy:

```bash
python srt_to_mp3_fast.py input.srt -o output.mp3 --ai-segment
```

Ví dụ đổi model GPT:

```bash
python srt_to_mp3_fast.py input.srt -o output.mp3 --ai-segment --openai-model gpt-4o-mini
```

Ví dụ dùng Gemini thay GPT:

```bash
python srt_to_mp3_fast.py input.srt -o output.mp3 --ai-segment --ai-segment-provider gemini --gemini-api-key AIza...
```

Mặc định tool dùng khoảng nghỉ tự nhiên. Ví dụ đặt khoảng nghỉ cố định 250ms giữa câu:

```bash
python srt_to_mp3_fast.py input.srt -o output.mp3 --pause-ms 250
```

Ví dụ ép lại chế độ nghỉ tự nhiên:

```bash
python srt_to_mp3_fast.py input.srt -o output.mp3 --pause-ms natural
```

Ví dụ cho phép MP3 dài hơn SRT tối đa khoảng 1 giây:

```bash
python srt_to_mp3_fast.py input.srt -o output.mp3 --target-extra-seconds 1
```

Ví dụ tắt tự fit thời lượng:

```bash
python srt_to_mp3_fast.py input.srt -o output.mp3 --no-fit-duration
```

Ví dụ dùng Google TTS cũ nếu vẫn muốn:

```bash
python srt_to_mp3_fast.py input.srt -o output.mp3 --provider gtts --workers 2
```

Ví dụ đổi giọng Edge TTS tiếng Việt nam:

```bash
python srt_to_mp3_fast.py input.srt -o output.mp3 --edge-voice vi-VN-NamMinhNeural
```

## Ghi chú

- Tool mặc định dùng `edge-tts`, cần internet và ít bị lỗi 429 hơn `gTTS`.
- Nếu bật `--ai-segment`, GPT/Gemini chỉ dùng để tách câu/cụm đọc; phần tạo giọng vẫn dùng Edge TTS hoặc gTTS.
- Nếu không có API key hoặc AI lỗi, tool tự fallback về bộ gom câu thường để không làm hỏng job TTS.
- File SRT được đọc thử nhiều encoding phổ biến: UTF-8, UTF-16, CP1258, Latin-1.
- Các đoạn audio được tạo song song nhưng luôn ghép lại đúng thứ tự subtitle.
- Các block SRT bị cắt giữa câu sẽ được gom lại thành câu hoàn chỉnh trước khi đọc.
- Nếu một câu quá dài buộc phải chia nhỏ vì giới hạn TTS, tool không chèn nghỉ giữa các mảnh đó.
- Khoảng nghỉ tự nhiên mặc định dao động khoảng 220-900ms tùy dấu câu và độ dài câu.
- Tự fit thời lượng dùng ffmpeg `atempo`, giữ cao độ giọng ổn định hơn so với đổi tốc độ thô.
- Nếu vẫn dùng `--provider gtts` và gặp lỗi 429/rate limit, hãy đổi lại `--provider edge` hoặc giảm `WORKERS` xuống 1-2.
