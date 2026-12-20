# MEXC Spot RSI Bot — Ücretsiz GitHub + Cloudflare kurulumu

Bu paket ücretli VPS veya kredi kartı gerektirmez. GitHub Public repo yalnızca kapanmış mumlardan sinyal tarar; Cloudflare Worker ise sinyalleri saklar, Telegram'a bildirir ve (yetki verilip canlı kilidi açıldıktan sonra) tek açık Spot pozisyonunun emirlerini/koruma kontrollerini yönetir.

## Strateji

- MEXC Spot USDT pariteleri; 24 saatlik `quoteVolume` en az 500.000 USDT.
- Yalnızca RSI(14); MACD yok.
- 5m, 15m, 30m, 1h; 15m/30m kapanmış 5m mumlardan birleştirilir.
- Spot olduğu için yalnızca LONG alış yapılır; bearish divergence SHORT açmaz, eldeki bot pozisyonunu çıkış için değerlendirir.
- LONG: bullish RSI divergence + kapanmış Hammer + hemen sonraki mumda Hammer tepesinin kırılması + en az 2 zaman dilimi onayı.
- Aynı anda en fazla bir bot pozisyonu.
- İlk alış 2 USDT; ilk dolum fiyatından %5 aşağıda bir defalık 2 USDT DCA.
- DCA sonrası ağırlıklı ortalama maliyetten yaklaşık net -%7 stop; net +%10 take profit (Worker dosyasındaki CFG değeri %15 yapılabilir).
- Günlük Telegram raporu Türkiye saatiyle 19:00 saatinden sonraki ilk Cron çalışmasında.

## Önemli canlı işlem güvenliği

- `LIVE_TRADING_ENABLED` Cloudflare değişkeni varsayılan olarak `false` kalmalıdır.
- MEXC'den kişisel otomatik Spot bot kullanımına açık yazılı onay alınmadan canlı kilidi açmayın.
- API anahtarı sadece Spot Account Read, Spot Trade Read, Spot Trade izinlerine sahip olmalı. Withdraw, Transfer, Futures ve P2P kapalı olmalı.
- Bu ücretsiz mimaride Cloudflare Worker için sabit çıkış IP'si yoktur. MEXC API anahtarını IP'ye bağlamadan oluşturursanız, paylaştığınız MEXC ekranındaki kurala göre 90 gün geçerli olur ve yenilemeniz gerekir. Bu, IP beyaz listesinden daha düşük güvenlik sağlar.
- Kodda para çekme/transfer API çağrısı bulunmaz.
- Stop-loss Cloudflare Cron ile dakikada yaklaşık bir kontrol edilir; borsa tarafında garantili bir stop değildir. Ağ/Cloudflare/MEXC kesintisi, cron gecikmesi veya ani fiyat boşluğu nedeniyle zarar %7'yi aşabilir. Bu nedenle mutlak zarar limiti garantisi verilemez.
- 2 USDT emir her paritede minimum tutar ve miktar adımına uymayabilir. Kod tutarı otomatik büyütmez; uygun değilse işlemi atlar.
- API komisyonu işlem anında sorgulanamayan durumlarda rapordaki ücret/K-Z tahmini olabilir.

## Ücretsiz kota etkisi

- GitHub dokümanına göre standart GitHub-hosted runner'lar Public depolarda ücretsiz ve sınırsızdır. MEXC için ayrı Public depo kullanıldığı için private depo aylık dakika kotası tüketilmez. Hesap genelindeki eşzamanlı iş sınırı yine ortaktır; bu workflow tek eşzamanlı iş kullanır.
- GitHub taraması 5 dakikada bir çalışır; zamanlanmış işler gecikebilir. Bu nedenle sinyal girişi tam zaman garantili değildir.
- Cloudflare Workers Free: 100.000 istek/gün, 10 ms CPU/istek, 50 alt istek/çalıştırma ve hesap başına 5 Cron Trigger. Yeni Worker'ın dakikalık Cron'u yaklaşık 1.440 çalıştırma/gün eder; bu Cloudflare hesabındaki diğer Worker'larla paylaşılan kotanın içindedir.
- Workers KV Free: 100.000 okuma/gün ve 1.000 yazma/gün. Worker pozisyon ve sinyal durumunu az sayıda yazmayla saklar; dakikalık kontrollerde ağırlıklı olarak okuma yapar. Bu KV kotası aynı hesapta başka KV kullanan Workers ile paylaşılır.
- Kota dolarsa Cloudflare istekleri/KV işlemleri hata verebilir. Bu yüzden ücretli plana geçiş veya otomatik ödeme açmayın; kullanım panelinden kontrol edin.

## Dosyalar

- `mexc_scan_once.py`: API anahtarı istemeyen, halka açık MEXC Spot verilerini tarayan Python scanner.
- `cloudflare/mexc_worker.js`: Cloudflare kontrol/işlem Worker'ı.
- `cloudflare/wrangler.jsonc`: Worker ve dakikalık Cron örnek yapılandırması.
- `.github/workflows/mexc-scan.yml`: GitHub Actions zamanlayıcısı.
- `config.json`: tarama ve strateji ayarları.

## Kurulum sırası

1. Dosyaları yeni Public `mexc-spot-rsi-bot` deposunun köküne yükleyin. Eski `mexc_spot_live_bot_v1.zip` VPS/Docker sürümüdür; bu ücretsiz mimaride kullanılmamalıdır.
2. Cloudflare'da yeni bir Worker oluşturun: `mexc-spot-rsi-controller`. `cloudflare/mexc_worker.js` içeriğini Worker editörüne yapıştırın.
3. Workers KV içinde yeni namespace oluşturun. Worker > Settings > Bindings > KV Namespace binding ekleyin: variable name `BOT_STATE`, namespace olarak yeni namespace'i seçin.
4. Worker Settings > Variables and Secrets alanında:
   - Secret `INGRESS_SECRET`: uzun, rastgele bir parola.
   - Secret `TELEGRAM_BOT_TOKEN`: mevcut Telegram bot token'ı.
   - Secret `TELEGRAM_CHAT_ID`: mevcut hedef chat ID.
   - Secret `MEXC_API_KEY` ve `MEXC_API_SECRET`: yalnızca MEXC yazılı izni geldikten ve API key oluşturulduktan sonra ekleyin.
   - Plaintext variable `LIVE_TRADING_ENABLED`: `false`.
5. Worker > Settings > Triggers > Cron Triggers içine `* * * * *` ekleyin. Saatler UTC'dir; kod 19:00 raporunu Europe/Istanbul saatine göre hesaplar.
6. Worker URL'sini açıp `/health` yanıtında `ok: true` gördüğünüzü doğrulayın.
7. GitHub deposu > Settings > Secrets and variables > Actions > New repository secret:
   - `CLOUDFLARE_SIGNAL_URL`: `https://WORKER-ADRESINIZ/signals`
   - `CLOUDFLARE_INGRESS_SECRET`: Cloudflare'daki `INGRESS_SECRET` ile aynı değer.
8. GitHub Actions sekmesinden `MEXC Spot RSI Scanner` workflow'unu manuel çalıştırın. Bu aşama sadece public piyasa verisi tarar ve sinyalleri Cloudflare'a iletir; MEXC emri göndermez.
9. MEXC yazılı onayı, API izinleri ve API secret'ları tamamlanana kadar `LIVE_TRADING_ENABLED=false` kalır. Canlı mod açılırsa emirler gerçek MEXC Spot emirleridir.

## Güvenlik

- Hiçbir API key, secret veya Telegram token'ını GitHub dosyasına, commit'e veya sohbet mesajına yazmayın.
- GitHub Actions secrets içine MEXC API key koymayın; MEXC sırları sadece Cloudflare Worker Secrets içinde tutulmalı.
- Yeni API key'de Withdraw/Transfer kesinlikle kapalı olsun; mümkünse izin verilecek işlem çiftlerini sınırlandırın.
- Başlangıçta MEXC Spot hesabında yalnızca botun yöneteceği varlıkların bulunması önerilir. Bot sadece kendi kayıt ettiği sembol ve miktarı satmalıdır.
