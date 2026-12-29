# Türkçe Profiller: hangi kurulum, ne zaman

Üç hazır profil. Üçü de aynı beyni çalıştırır; fark yalnızca modelin nerede
koştuğu ve sesin nereden geçtiği. Hepsinin sonunda iPhone'dan uzaktan kontrol
vardır: bkz. [IPHONE_REMOTE.md](IPHONE_REMOTE.md).

| Profil | Kime göre | Ek aylık maliyet |
|---|---|---|
| **1. ChatGPT planı + lokal Whisper** | ChatGPT Plus/Pro aboneliğin zaten varsa | **$0** |
| **2. Tamamen lokal (ev ağı)** | Ekran ve ses hiçbir buluta gitmesin | Donanım (LAN kutusu) |
| **3. DeepSeek** | Ucuz API, tek anahtar, hızlı | Anahtar başına ödeme |

Her profilde ortak olan tek bayrak: `--stt-language tr`. Türkçe ipucunu planlayıcı
istemine ekler ve istemin **başını** değiştirmez; böylece KV-cache öneki aynı
kalır (aşağıdaki `eval_tr.py --offline` bunu ölçer).

**`--stt local-asr` için bir satır daha gerekir.** `freefall serve`, `local-asr`'ı
anahtarsız sayıp Mac'teki bas-konuşu kapatır; `DEEPSEEK_API_KEY` tanımlıysa sesi
`deepseek:asr` bulutuna yollar. Ağ geçidi anahtar istemese de değişkeni doldur:

```bash
export FREEFALL_LOCAL_ASR_API_KEY=unused   # boş olmayan herhangi bir değer
```

Doğrulama: açılışta `speech-to-text local-asr has no key` notu **görünmemeli**.
iPhone'dan gelen ses bu ayardan etkilenmez; her zaman lokal Whisper'a gider.

## Profil 1 (Önerilen — `$0` ek maliyet)

Model, ChatGPT aboneliğinle Codex CLI üzerinden koşar; ses lokal Whisper'da kalır.

```bash
# 1. Lokal Whisper: ev ağındaki kutu (kapalıysa asr.turel.se yedeği)
export FREEFALL_LOCAL_ASR_URL=http://192.168.1.231:8092
export FREEFALL_LOCAL_ASR_API_KEY=unused

# 2. Türkçe ses: Pokka anahtarı varsa Pokka, yoksa Kahya! devreye girer
export FREEFALL_TTS_BACKEND=auto
export FREEFALL_POKKA_API_KEY=...      # vault'tan; yoksa bu satırı atla

# 3. Beyin + iPhone remote
freefall serve --provider chatgpt: --stt local-asr --stt-language tr --remote-port 8766
```

- `chatgpt:` model adı yazılmaz: Codex'in kendi varsayılanı kullanılır.
- Jeton `~/.freefall/remote.token` dosyasına yazılır (`0600`), ekrana basılmaz.
- iPhone tarafında `tailscale serve --bg --https=8766 http://127.0.0.1:8766`
  kullan: 443'ün kökü Irgatos gibi başka bir serviste olsa bile `/` ezilmez.
- Codex kurulu ve giriş yapılmış olmalı (`codex login status`).

## Profil 2 (Tamamen Lokal / Ev Ağı)

Model de ses de ev ağında kalır: `openai-compatible` ile kendi sunucun.

```bash
# Ev ağındaki model sunucusu
export FREEFALL_OPENAI_COMPATIBLE_BASE_URL=http://192.168.1.230:8080/v1
export FREEFALL_ALLOW_CLEARTEXT_BASE_URL=1   # http:// LAN adresi için şart
# Ev dışından aynı sunucu:
# export FREEFALL_OPENAI_COMPATIBLE_BASE_URL=https://llm.turel.se/v1

export FREEFALL_LOCAL_ASR_URL=http://192.168.1.231:8092
export FREEFALL_LOCAL_ASR_API_KEY=unused
export FREEFALL_TTS_BACKEND=auto
# Boş = internet yedeği yok (varsayılan: asr.turel.se ve tts.turel.se)
export FREEFALL_LOCAL_ASR_FALLBACK_URL=
export FREEFALL_KAHYA_FALLBACK_URL=

freefall serve \
  --provider openai-compatible:qwen3.8-27b --decider local \
  --stt local-asr --stt-language tr --remote-port 8766
```

- `FREEFALL_ALLOW_CLEARTEXT_BASE_URL=1` olmadan `http://192.168…` adresi reddedilir
  ve her istek düşer. Ekran görüntüleri ev ağında şifresiz gider; `https://`
  adresinde bu satır gerekmez.
- `--decider local` şart: ortamda `OPENAI_API_KEY` varsa güvenlik denetimi
  varsayılan olarak OpenAI'a gider.
- Sunucu anahtar istemiyorsa `OPENAI_COMPATIBLE_API_KEY` gerekmez; istiyorsa
  `export OPENAI_COMPATIBLE_API_KEY=...`.
- `https://llm.turel.se/v1` adresi ev dışında da çalışır; `http://192.168.1.230:8080/v1`
  yalnızca ev ağında. Tailscale üzerinden iPhone bağlanırken ikisi de olur.
- Qwen3 düşünmeyi varsayılan olarak açabilir; komut satırlarını hızlı yazması için
  `export FREEFALL_REASONING_EFFORT=none` (ya da `~/.config/freefall/config.toml`
  içinde `reasoning_effort = "none"`; çalışma klasöründeki `freefall.toml` bu ayarı
  değiştiremez). Bu ayar yalnızca OpenAI uyumlu sunuculara gider.

## Profil 3 (DeepSeek)

Tek anahtar, bulut model, en hızlı kurulum.

```bash
export DEEPSEEK_API_KEY=...            # vault'tan
export FREEFALL_LOCAL_ASR_URL=http://192.168.1.231:8092
export FREEFALL_LOCAL_ASR_API_KEY=unused   # yoksa ses deepseek:asr'a gider

freefall serve --provider deepseek:deepseek-flash --stt local-asr --stt-language tr --remote-port 8766
```

- `deepseek-flash` ekran görüntüsünü okur. `deepseek-v4-pro` yalnızca metindir,
  ekrandan plan yapamaz. Eski `deepseek-chat` ve `deepseek-reasoner` adlarını
  DeepSeek Temmuz 2026'da kaldırdı.

## Ölçüm: `scripts/eval_tr.py`

Türkçe davranışı ölçen tek komut. Model, anahtar ve ekran gerekmez.

```bash
# 39 vaka + KV-cache kontrolü, Markdown tablo
PYTHONPATH=src python scripts/eval_tr.py --offline

# Ham JSON (CI, jq, karşılaştırma)
PYTHONPATH=src python scripts/eval_tr.py --offline --json

# JSON'u dosyaya yaz
PYTHONPATH=src python scripts/eval_tr.py --offline --json --out tr-report.json

# Kendi vaka dosyan
PYTHONPATH=src python scripts/eval_tr.py --offline --cases benchmarks/tr/eval_cases.json

# Canlı LAN duman testi: TTS -> ASR -> instant.match (3 kısa Türkçe komut)
PYTHONPATH=src python scripts/eval_tr.py --live-audio
```

`--offline` dört kategoriyi çalıştırır (`benchmarks/tr/eval_cases.json`):

| Kategori | Ne ölçer |
|---|---|
| `instant_match` | `instant.match` doğru `Intent`'i üretiyor mu (kaydırma, tekrar, kısayol, uygulama/klasör/URL) |
| `planner_handoff` | Çok adımlı istek `None` dönüp planlayıcıya gidiyor mu (tarayıcı olmayan uygulamada `cmd+w` yok) |
| `safety_gate` | Gerçek `SafetyGate`: `cmd+w`, `cmd+delete`, Mail'de `cmd+shift+d` → `confirm`; kaydırma, `cmd+t`, `open` → `allow` |
| `stop_words` | `is_stop`: "dur", "İPTAL", "Vazgeç!", "bırak" → durur; "zamanlayıcıyı durdur", "5 saniye bekle", "müziği durdur" → durmaz |

Rapor ayrıca şunları verir:

- `kv_cache_stable`: Türkçe sistem istemi iki ayrı tur/saatte **bayt bayt aynı**
  mı, İngilizce istemi önek olarak koruyor mu, Türkçe dil yönergesi ve İngilizce
  komut dilbilgisi yerinde mi.
- `latency_ms`: `instant_match` ve `safety_gate` için p50/p95 (ms).
- `failures`: düşen her vaka için tek satır sebep.

Çıkış kodu: hepsi geçerse `0`; biri düşerse, önek kayarsa ya da vaka dosyası
okunamazsa `1`.

`--live-audio` ev ağındaki TTS/ASR kutularına gider (pytest bunu asla çalıştırmaz);
her aşamanın süresini ayrı ayrı yazar, böylece yavaş olan aşama görünür. Üç komut da
aynı komut olarak geri duyulursa `0`, yoksa (kutu kapalı, ses yok, yanlış duyuldu) `1`.

## Bilinen sınırlar

- `eval_tr.py` bir doğruluk ölçümüdür, hız yarışı değil: `instant_match` p50'si
  genelde 1 ms altındadır; ilk vaka `tr_commands` importunu içerdiği için p95
  birkaç ms çıkabilir.
- `--live-audio` gerçek mikrofon yerine TTS sesini ASR'ye verir: tanıma zinciri
  ölçülür, akustik ortam (gürültü, mikrofon) ölçülmez.
- Profil 2'de modelin Türkçe kalitesi sunucudaki modelin kendisine bağlıdır;
  komut satırı dili (`press`, `open`, `done`) her profilde İngilizce kalır.
