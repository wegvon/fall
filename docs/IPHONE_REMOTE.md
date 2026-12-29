# iPhone'dan Freefall: Uzaktan Kontrol (Track C)

Mac'indeki Freefall beynine iPhone'dan komut ver: yaz veya bas-konuş, Mac'in
ekranını gör, riskli komutları **Onayla / Reddet** ile geçir, gerekince **ACİL
STOP**. Her komut Mac uygulamasının kullandığı aynı `Session` yolundan geçer:
SafetyGate, `redact.py` ve mod kontrolleri birebir aynı çalışır. Uzaktan
kontrol için ayrı bir "kısayol" yol yoktur.

## 1. Beyni uzak portla başlat

```bash
freefall serve --remote-port 8766
```

- Varsayılan olarak yalnızca `127.0.0.1:8766` dinlenir (`--remote-host`).
- Jeton `FREEFALL_REMOTE_TOKEN` ortam değişkeninden okunur (en az 32 yazdırılabilir
  ASCII karakter, boşluksuz). Tanımlı değilse 64 karakterlik bir jeton üretilir ve
  `~/.freefall/remote.token` dosyasına `0600` izniyle yazılır. Jetonun kendisi
  hiçbir zaman ekrana veya günlüğe basılmaz; yalnızca dosya yolu yazılır.
- `0.0.0.0` gibi bir adres **reddedilir**. Bilerek loopback dışına açmak istersen
  `FREEFALL_ALLOW_REMOTE_HTTP=1` ve geçerli bir `FREEFALL_REMOTE_TOKEN` gerekir —
  güvendiğin bir ağda yap.

## 2. Tailscale ile iPhone'a ulaştır

Tailscale kurulu ve iPhone aynı tailnet'te olsun.

**Önerilen: kendi HTTPS portun (443 zaten başka bir serviste olabilir).**
Tailscale'in `443` portunun kökü (`/`) başka bir uygulamaya, örneğin Irgatos'a
aitse, `tailscale serve --bg http://127.0.0.1:8766` o servisin `/` yolunu
**ezer**. Freefall'a kendi portunu ver:

```bash
tailscale serve --bg --https=8766 http://127.0.0.1:8766
tailscale serve status            # https://<makine>.<tailnet>.ts.net:8766
```

Adres: `https://<makine>.<tailnet>.ts.net:8766/`. Kök `/` el değmeden kalır,
Irgatos (ya da 443'ü kullanan her ne ise) çalışmaya devam eder.

**Standart yol (443 boştaysa):** 443 portunda başka bir servis yoksa kısa adres
için bunu kullan:

```bash
tailscale serve --bg http://127.0.0.1:8766
tailscale serve status            # sana https://<makine>.<tailnet>.ts.net adresini verir
```

Hangi yolu seçersen seç, beyin yalnızca loopback'te kalır; HTTPS'i Tailscale
sonlandırır. Uzak portu doğrudan internete açma. İki kural bir arada durabilir
(`tailscale serve status` ikisini de listeler). Yalnızca Freefall'ınkini kaldırmak
için `tailscale serve --https=8766 off` kullan. `tailscale serve reset` **bütün**
serve ayarını siler, Irgatos'unki dahil.

## 3. Jetonu telefona bir kez taşı

```bash
cat ~/.freefall/remote.token
```

Sonra iPhone'da Safari'de şu adresi aç (jeton **URL parametresi değil**, `#`
parçası olarak verilir ve sayfa açılınca adres çubuğundan hemen silinir):

```
https://<makine>.<tailnet>.ts.net/#token=<jeton>
```

Kendi portunu kullandıysan (`--https=8766`) adres şöyle:

```
https://<makine>.<tailnet>.ts.net:8766/#token=<jeton>
```

Jeton `localStorage`'a yazılır; bir daha gerekmez. `?token=...` biçimi bilerek
**kabul edilmez**: sorgu parametreleri tarayıcı geçmişine ve sunucu günlüklerine
düşer.

## 4. Ana Ekrana ekle

Safari → Paylaş → **Ana Ekrana Ekle**. Uygulama tam ekran (standalone) açılır,
koyu tema, tek elle kullanılacak düğmeler:

- Üstte canlı durum rozeti (Dinliyor / Düşünüyor / Uyguluyor / Onay bekliyor /
  Bitti / Hata) ve sabit kırmızı **ACİL STOP**.
- **Mac Ekran Önizleme**: katlanabilir; ekran görüntüsü jetonlu `fetch()` ile
  alınır, önbelleğe yazılmaz.
- Yanıt akışı + Türkçe ses (AirPods'a otomatik okuma) açma/kapama.
- SafetyGate onay kartı: yalnızca **Onayla** ve **Reddet** düğmeleri — sesle
  onay yoktur.
- Büyük **Bas-Konuş** düğmesi (`MediaRecorder` → `POST /v1/remote/command`),
  hazır Türkçe komut çipleri ve metin çubuğu.

## 5. Apple Shortcuts / Action Button

Jeton başlık olarak gider, `Origin` başlığı gerekmez (Shortcuts ve `curl` gibi
istemciler için boş `Origin` kabul edilir). Kendi portunu kullandıysan aşağıdaki
adrese `:8766` ekle; eklemezsen jeton 443'teki diğer servise gider.

`curl` ile:

```bash
curl -sS https://<makine>.<tailnet>.ts.net/v1/remote/command \
  -H "Authorization: Bearer $(cat ~/.freefall/remote.token)" \
  -H "Content-Type: application/json" \
  -d '{"text":"Safari'"'"'de yeni sekme aç","wait":true}'
```

Shortcuts'ta: **Get Contents of URL** → yöntem `POST`, başlık
`Authorization: Bearer <jeton>`, gövde JSON `{"text": "…"}`. Bunu "Hey Siri,
Mac'e söyle" sesli kısayoluna ya da Action Button'a bağla.

## API özeti

| Yol | Yöntem | Ne yapar |
|---|---|---|
| `/` | GET | PWA sayfası (jeton gerekmez) |
| `/static/…` | GET | PWA dosyaları |
| `/v1/remote/health` | GET | `{"ok": true}` |
| `/v1/remote/status` | GET | durum, mod, görev, açık onay kartı, son yanıt |
| `/v1/remote/preview.jpg` | GET | son karenin küçültülmüş JPEG'i (yoksa 404) |
| `/v1/remote/command` | POST | JSON `{"text", "wait", "tts"}` veya `audio` dosyalı multipart (en çok 15 MB) |
| `/v1/remote/audio/{id}` | GET | sentezlenen yanıt (`audio/wav`, 5 dk, en çok 20 kayıt) |
| `/v1/remote/confirm` | POST | `{"confirm_id", "approved": true\|false}` |
| `/v1/remote/stop` | POST | acil durdurma |
| `/v1/remote/ws` | WS | `status`, `reply`, `confirm_required`, `confirm_resolved`, `error` akışı |

Kurallar:

- `/v1/remote/health` dışındaki her HTTP yolu `Authorization: Bearer <jeton>`
  ister; karşılaştırma sabit zamanlıdır (`hmac.compare_digest`).
- WebSocket ya başlıkla ya da ilk mesajda `{"type":"auth","token":"…"}` ile
  doğrulanır (iOS Safari `new WebSocket()` üzerinde başlık gönderemez). 5 saniye
  içinde doğrulanmayan soket `4401` ile kapanır.
- WebSocket ve değişiklik yapan POST'lar için `Origin` denetimi: boş `Origin`,
  loopback (`127.0.0.1`, `localhost`, `::1`) ve `https://*.ts.net` kabul; diğerleri
  `403` (WS'te `4403`).
- Onay yalnızca açık kartın `confirm_id`'siyle ve yalnızca HTTP/WS uç noktasından
  verilir. Sesli "evet" bir onay değildir; açık bir Drive sorusu da telefondan
  sesle onaylanamaz, Mac'te yanıtlanır.
- `tts` istemek yanıtı bekler (en çok 45 sn). WebSocket komutları hiç beklemez:
  yanıt akıştan gelir, arkasından gönderilen `stop` hemen işlenir.
- 15 MB'ı aşan kayıt ve 64 KB'ı aşan JSON okunurken kesilir: `413`.

## Sorun giderme

| Belirti | Sebep / çözüm |
|---|---|
| Rozet "Jeton reddedildi" | Jeton `~/.freefall/remote.token` ile uyuşmuyor; `#token=…` ile yeniden aç. |
| `error: refusing to serve the iPhone remote on …` | `--remote-host` loopback değil. `tailscale serve` kullan ya da `FREEFALL_ALLOW_REMOTE_HTTP=1` + jeton ayarla. |
| Kayıt gönderilemiyor (503) | Bu derlemede yerel konuşma tanıma yok (Track A). Metin çubuğunu kullan. |
| `403 origin not allowed` | İstek başka bir siteden geliyor; Shortcuts/`curl` kullan ya da tailnet adresini aç. |
