# <Proje adı>

<Projenin ne olduğu: 2-3 cümle. Dil/çerçeve/sürüm.>

## Komutlar
- Test: `<örn. .venv/bin/python -m pytest -q>`
- Çalıştırma: `<örn. .venv/bin/python main.py>`
- Lint/tip kontrolü: `<varsa>`

## İş bölümü: Claude planlar ve doğrular, agy kodu yazar

Bu projede kod üretimi `agy-delegate` skill'i ile Antigravity'ye (agy) devredilir. Amaç Claude kotasını planlama ve doğrulamaya saklamak.

- **Devret:** test yazımı, kalıp kod, mekanik refactor/taşıma, belge, iskelet. Yani net tanımlanabilen ve test komutuyla doğrulanabilen işler. İzin verilecek komutlar: `<örn. -a .venv/bin/python>`.
- **Claude kendisi yapsın:** tasarım kararları, nedeni belirsiz hata ayıklama, güvenlikle ilgili kod, birkaç satırlık küçük düzeltmeler.
- **İkinci görüş:** önemli değişikliklerden sonra `-R -d HEAD` ile agy'ye salt okunur inceleme yaptır. Bulguları koda bakarak doğrula.
- **Commit:** her kabul edilen görevden sonra, kullanıcı onaylarsa atılır.

## Dokunulmaması gerekenler
- `<örn. veri/, gerçek ayar dosyaları, .env>`: agy görev tanımlarında bunları açıkça yasakla.

## Kurallar
- `<kod stili, isimlendirme, dil (Türkçe/İngilizce tanımlayıcılar), vb.>`
