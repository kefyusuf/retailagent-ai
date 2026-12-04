# Sentetik transfer politikası (Türkçe)

> RetailAgent AI testleri ve ileride yapılacak geri getirme (retrieval) değerlendirmesi için sentetik referans içeriktir. Gerçek bir perakendecinin politikası değildir ve herhangi bir markayla ilişkisi yoktur. ERP simülatöründeki yapılandırılmış politika kaydı (`erp_transfer_policy`) esastır; bu belge yalnızca onu açıklar.

<!-- policy:begin -->
policy_id: synthetic-transfer
version: 1
minimum_stock_units: 0
coverage_days: 8
currency: TRY
allowed_cross_region_pairs: none
max_lead_days: 6
<!-- policy:end -->

## Kurallar
1. Önümüzdeki 7 gün içinde stoksuz kalma riski olan bir mağaza, aynı bölgedeki diğer lokasyonlardan ürün alabilir.
2. Gönderen lokasyon `max(minimum_stock_units, ceil(14 günlük satış x coverage_days / 14))` adetlik bir taban stok tutar. Yalnızca bu tabanın üstündeki kullanılabilir stok (eldeki eksi rezerve) transfer edilebilir.
3. Politika yönlü bölge çiftini (gönderen bölge, alan bölge) listelemedikçe bölgeler arası transfer reddedilir. Sürüm 1 hiçbir çift listelemez.
4. Bir rota yalnızca teslim süresi en fazla 6 gün olduğunda ve kalan kapasitesi varsa kullanılır. Maliyetler TRY cinsinden tam sayı kuruş birimidir.
5. Önce daha ucuz rotalar kullanılır; eşitlikte gönderen lokasyon kimliğine göre sıralanır.
