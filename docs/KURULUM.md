# Auto-Orchestrator: ne işe yarar, nasıl kurulur (Türkçe)

Bu belge üç şeyi anlatır: projenin ne yaptığı, neye ulaşmaya çalıştığı ve Windows, macOS ya da Linux üzerinde adım adım nasıl kurulacağı. Kurulum için kurulum sihirbazı (`setup.cmd`, `setup.ps1`, `setup.sh`) kullanılır. Sihirbaz her adımda ne yapacağını söyler ve sormadan hiçbir şeyi değiştirmez.

İngilizce kısa karşılığı: [SETUP.md](SETUP.md).

---

## 1. Bu proje nedir?

Auto-Orchestrator, Codex, OpenCode, Antigravity (`agy`), Cursor ve Claude Code gibi kodlama ajanlarını **tek bir yerden** yönetmeyi sağlayan bir araç setidir. Bir projeye kurulur ve şunları ekler:

- **İki rollü iş akışı:** her IDE'de aynı kurallar. Yönetici (orchestrator) işi proje belgelerinden okuyup böler ve sonucu denetler; İşçi (subagent) her görevi kendi testleri ve uçtan uca (E2E) senaryosuyla yapar ve kanıtını bildirir. Ayrıntı için aşağıdaki "İş akışı: iki rol" bölümüne bakın.
- **Platform başına model seçimi:** her IDE için orkestratör ve alt ajan modeli ayrı ayrı seçilir. Seçilen modeller ilgili CLI'nin kendi model listesine karşı doğrulanır; hiçbir model çağrılmadan, token harcanmadan kontrol edilir.
- **Proje hafızası (vault):** proje içinde `.vault/` klasörü, Obsidian ile uyumlu Markdown notlar. Kararlar (`decision`), görevler (`task`) ve ajanların bıraktığı notlar (`inbox`) burada tutulur. İstenirse bu klasör merkezi bir Obsidian klasörüne bağlanır.
- **Küçük bağlam:** alt ajanlara tüm proje geçmişi yerine 2 KB'lık **görev kartı** (task card) verilir. Ajan sonuçları inbox'a yazılır, siz gözden geçirip hafızaya alırsınız.
- **ACP ile CLI sürme:** ajanlar ve modeller, CLI'lerin kendi protokolüyle (ACP, Agent Client Protocol) çalıştırılır.
- **Yerel A2A geçidi ve MCP köprüsü:** bir IDE'deki ajan, aynı makinedeki başka bir ajana iş devredebilir. Bu, bilgisayarınızın dışına çıkmayan, yalnızca `127.0.0.1` üzerinde çalışan bir yapıdır.

### A2A nedir, ne işe yarar?

A2A (Agent2Agent), ajanların birbirine görev verip sonuç alması için bir HTTP/JSON-RPC protokolüdür. Her ajan bir "kartı" (agent card) ile kendini tanıtır, görevler `submitted`, `working`, `completed` gibi durumlarla ilerler. Bu projede A2A ağ üzerinde değil, **aynı makinede** çalışır: CLI'ler ve IDE'ler arasında bir köprü kurar.

Pratik kazanç: Codex'teki bir ajan, Cursor'da kurulu bir ajana "şu test kümesini tara" diyebilir. Görev yetkili model rolüne yönlendirilir, sonuç görev durumuyla birlikte geri döner. Her IDE'nin kendi alt ajan sistemi olmasa bile ortak bir devir noktası oluşur. Hız kazancı iddia etmiyoruz; bunu ölçmedik. Projenin kendi çıktısı da canlı devri ya da kıyaslamalı hız artışını kanıtlamadığını söyler.

### Hedef ve yol haritası

Hedef: bir projede bir kez kurulum yapıp, hangi IDE'den çalışırsanız çalışın aynı kuralları, aynı modelleri, aynı proje hafızasını ve IDE'ler arası devri kullanabilmek.

Bugün çalışan parçalar: proje içi/global kurulum, model kaydı ve doğrulama, vault ve Obsidian bağlantısı, ACP tabanlı çalıştırıcı, yerel A2A geçidi, MCP köprüsü, kurulum sihirbazı.

Henüz tam kanıtlanmamış (Windows dahil): canlı IDE uçtan uca testi, OpenCode'un Windows'taki global config yolu, Windows'ta geçidin arka planda başlatılması. Bölüm 10'daki Windows test listesi bunları kontrol etmek içindir.

### Mimari

```
  IDE ajanı (Codex / OpenCode / Antigravity / Cursor / Claude Code)
        |  MCP (stdio)
        v
  tools/mcp_bridge.py serve            <- MCP köprüsü (auto-orchestrator sunucusu)
        |  HTTP, yalnızca 127.0.0.1, bearer token
        v
  tools/a2a_gateway.py serve           <- yerel A2A geçidi
        |  yalnızca doğrulanmış model rolleri yayınlanır (models.toml + kilit dosyası)
        v
  tools/agent_runner.py / acp_client   <- ACP ile CLI sürme
        |
        v
  codex | opencode | agy | agent (Cursor) | claude

  Proje:  .vault/  (Obsidian uyumlu notlar: decision, task, inbox, MEMORY.md)
          .auto-orchestrator/  (models.toml, kilit dosyası, install manifest)
          görev kartları (2 KB) alt ajanlara giden küçük bağlam
```

---

### İş akışı: iki rol

Varsayılan iş akışında iki rol vardır:

- **Yönetici** (Lead, registry rolü `orchestrator`): ana oturumdur. Proje Markdown dosyalarını önce okur: `.vault/` içindeki kararlar ve görevler ile isteğe ilgili belgeler. Keşfi ve araştırmayı kendisi yapar; işin küçük mü yoksa bölünmesi mi gerektiğine karar verir. Her İşçiye tek bir görev verir, dönen sonucu ve kanıtını kendisi denetler ve son kararı verir. Devrettiği işin kodunu kendisi yazmaz.
- **İşçi** (Worker, registry rolü `subagent`): tek bir görevi yapar. Kendisine verilen Markdown dosyalarını önce okur, yalnızca o görevi yapar, testlerini ve E2E senaryosunu çalıştırır ve kanıtı bildirir. Başka ajan başlatmaz; engellenirse nedenini söyleyip durur.

Her İşçi görevinde şunlar bulunur: ilgili Markdown dosyaları, kabul kriterleri, çalıştırılacak testler ve o göreve özel bir E2E senaryosu; Yönetici senaryoyu adım adım ve somut beklenen sonuçla (örneğin "X'i çalıştır, `108.00 TL` bekle") yazar, Markdown'daki belirsiz bir kuralı devretmeden önce netleştirir (gerekirse kullanıcıya sorar) ve İşçinin her `Assumption:` satırını sonucu kabul etmeden denetler. Yalnızca belge ya da salt okunur işler için `none: <neden>` yazılır. İşçinin cevabının son satırı `E2E: passed`, `E2E: failed - <neden>` veya `E2E: not run - <neden>` olur. Başarısız bir sonuç, somut hatasıyla birlikte aynı İşçi görevine geri gönderilir; en fazla iki kez tekrarlanır, ardından karar kullanıcıya bırakılır. Birbirinden bağımsız İşçiler yalnızca farklı dosyalar üzerinde çalışıyorsa paralel çalışır.

**Plan ve sorular (grill-me):** İşçi başlamadan önce Yönetici kısa bir plan yazar ve belirsiz noktaları kullanıcıya sorar. Sorular tek tek sorulur; her soruda önerilen seçenek ilk sırada ve işaretli olur, ama öneri cevap sayılmaz. Cevaplar `.vault/` içinde kabul edilmiş birer karar olarak kaydedilir; İşçiler bu kararları okur. Kabul edilmemiş bir karar İşçiye verilmek istenirse görev açılmaz. Davranışı, veriyi, güvenliği, maliyeti, kamuya açık arayüzü ya da E2E beklenen sonucunu değiştiren bir soru açıkken hiçbir İşçi başlamaz. Yönetici küçük bir işi kendisi yaparken de aynı kural geçerlidir: belirsiz nokta varsa önce sorar. Açık işlerde soru sorulmaz. Ayrıntı: `.agents/skills/auto-orchestrator/SKILL.md`, "Plan and questions (grill-me)" bölümü.

Örnek:

```text
Yönetici: Kullanıcı girişinde oturum nasıl tutulsun?
  1. JWT erişim ve yenileme belirteçleri (önerilen): sunucuda oturum durumu tutulmaz.
  2. Sunucu tarafı oturum (cookie): oturumu iptal etmek kolaydır, ama sunucuda durum tutulur.
  3. Harici sağlayıcı (OAuth): kendi şifre tablonuz olmaz, ama sağlayıcıya bağımlı olursunuz.
Siz: 2
Yönetici: Karar ADR-0004 olarak kaydedildi (kabul edildi). Plan: oturum modülü ve çerez ayarları, iki İşçi görevi, testler ve E2E senaryosu. Güvenlik açısından önemli bir iş olduğu için onayınızı bekliyorum.
```

Varsayılan olarak ayrı bir denetçi (reviewer) ya da kaşif (explorer) ajanı yoktur. Yönetilen `/teamwork` modları ve diğer ajan profilleri yalnızca siz açıkça istediğinizde çalışır. Ayrıntılı metin: `.agents/skills/auto-orchestrator/SKILL.md`, "Default workflow: two roles" bölümü.

## 2. Önce hangi programlar gerekli?

| Gereksinim | Windows | macOS | Not |
|---|---|---|---|
| Python 3.11 veya üstü | `py -3.11` (python.org) | `python3.11` veya `python3` (python.org ya da `brew install python@3.11`) | Zorunlu. Sihirbaz sürümü kontrol eder. |
| git | git-scm.com | `xcode-select --install` ya da brew | Önerilir; sihirbaz eksikse uyarır. |
| En az bir IDE CLI'si | Codex, OpenCode, Antigravity (`agy`), Cursor (`agent`) | aynısı | Sihirbaz hangisinin kurulu olduğunu gösterir. Claude Code bu satırda değil, aşağıdaki satırdadır. |
| Claude Code (`claude`) | isteğe bağlı | isteğe bağlı | Model listesi komutu yok; takma adlar (alias) kullanılır. CLI kurulu değilse takma adlar seçilebilir ama doğrulanmış sayılmaz ve kurulana kadar kullanılmaz. |

Her CLI'nin kurulum komutunu sihirbaz sizin işletim sisteminize göre yazdırır. **Sihirbaz hiçbir şeyi kendisi indirmez veya kurmaz.** Komutları siz çalıştırırsınız.

Resmî kurulum sayfaları (sihirbaz da bunları gösterir):

- Codex: https://developers.openai.com/codex/cli
- OpenCode: https://opencode.ai/docs
- Cursor CLI: https://cursor.com/docs/cli/installation
- Antigravity CLI: https://antigravity.google/docs/cli/install
- Claude Code: https://code.claude.com/docs/en/setup

Kurulum sonrası oturum açma:

- Codex: `codex login`
- OpenCode: `opencode auth login`
- Cursor: `agent login` (Cursor CLI oturum açmadan modelleri listelemez)
- Antigravity: Google hesabınızla oturum açın (ayrıntı için kurulum sayfası)
- Claude Code: `claude`, sonra `/login`

---

## 3. Sihirbazla kurulum (önerilen)

Kurulumu yapay zekâ ajanınıza bıraksanız da olur. IDE sohbetine şunu yazın; `<auto-orchestrator klasörü>` yerine bu deponun klonlandığı ya da zip'ten açıldığı klasörü yazın: `<auto-orchestrator klasörü>/docs/AI_INSTALL.md dosyasını oku ve Auto-Orchestrator'ı bu projeye kur.` Ajan size tek tek soru sorar ve adımları [AI_INSTALL.md](AI_INSTALL.md) içindeki komutlarla çalıştırır.

Projeyi bilgisayarınıza indirdikten (veya zip'i açtıktan) sonra proje klasöründe çalıştırın.

### Windows

Çift tıklayın ya da Komut İstemi / PowerShell'de:

```
setup.cmd
```

Ya da doğrudan PowerShell ile:

```
powershell -ExecutionPolicy Bypass -File setup.ps1
```

`setup.cmd` yalnızca bu çalıştırma için execution policy'yi `Bypass` yapar; sistem ayarınızı değiştirmez. `setup.ps1` önce `py -3.11`, sonra `python` komutunu dener. Python bulunamazsa python.org adresini gösterir ve çıkar.

### macOS (ve Linux)

```
./setup.sh
```

"Permission denied" alırsanız: `chmod +x setup.sh` veya `sh setup.sh`.

### Sihirbazın adımları

Sihirbaz beş adımdan oluşur. Her adım önce ne yapacağını yazar, sonra sorar. `Enter` varsayılanı kabul eder (köşeli parantez içinde gösterilir).

1. **Ortam kontrolü (salt okunur):** Python sürümü, git, her CLI'nin sürümü ve oturum durumu (hazır / oturum açılmalı / kurulu değil). Eksik CLI için resmî komutu yazar.
2. **Proje kurulumu:** hangi IDE'lere kurulacağını sorar (varsayılan: bulunan CLI'ler). `tools/install.py` çalıştırır, `--skip-models` ile. Vault klasörünü oluşturmak ister misiniz, merkezi bir Obsidian klasörüne bağlansın mı diye sorar.
3. **Modeller:** platform başına Yönetici (orchestrator) ve İşçi (subagent) modelini ve efor düzeyini seçtirir; kapsam olarak genel (global) ya da yalnızca bu proje. Sonunda mevcut ayarların tablosunu gösterir.
4. **MCP köprüsü:** önce kuru çalıştırma (dry run) çıktısını gösterir. Yalnızca "evet" derseniz IDE yapılandırmalarına yazar (`--apply`).
5. **Geçit (gateway):** nasıl çalıştığını anlatır ve başlatma komutunu gösterir. Yalnızca "evet" derseniz arka planda başlatır.

Sonunda işletim sisteminize göre "sonraki adımlar" listesi gelir.

İlerleme `~/.auto-orchestrator/setup-state.json` dosyasına kaydedilir. Sihirbazı yarıda kesip tekrar çalıştırırsanız biten adımlar atlanır. Her şeyi baştan yapmak için `--restart` kullanın.

### Sihirbazın seçenekleri

| Seçenek | Ne yapar |
|---|---|
| `--dry-run` | Planı yazar. Hiçbir dosya yazmaz, hiçbir şey başlatmaz (install.py de sadece `--dry-run` ile çalışır). |
| `--yes` | Tüm varsayılanları kabul eder, soru sormaz. MCP uygulanmaz, geçit başlatılmaz, model seçimi atlanır. |
| `--root DIZIN` | Hedef proje klasörü (varsayılan: bulunduğunuz klasör). |
| `--home DIZIN` | Genel model ayarları, durum dosyası ve geçit dosyaları için ev dizini (varsayılan: kullanıcı klasörünüz). |
| `--platforms codex,cursor` veya `all` | Kurulacak IDE'ler: `codex`, `opencode`, `antigravity`, `cursor`, `claude`. |
| `--no-vault` | `.vault/` oluşturma. |
| `--vault-central DIZIN` | Vault'u bu klasöre bağla (vault'u otomatik açar). |
| `--register-mcp` | `--yes` ile birlikte MCP kaydını uygular. |
| `--start-gateway` | `--yes` ile birlikte geçidi başlatır. |
| `--restart` | Kayıtlı ilerlemeyi yok sayar. |
| `--verbose` | install.py'nin her dosya satırını gösterir (varsayılanda sayılar gösterilir). |

Kuru çalıştırma örneği (hiçbir şey yazılmaz):

```
setup.cmd --dry-run --yes
./setup.sh --dry-run --yes
```

---

## 4. Elle kurulum (sihirbaz kullanmadan)

Sihirbazın yaptığını tek tek yapabilirsiniz. Komutları Windows'ta `py -3.11`, macOS/Linux'ta `python3` ile çalıştırın.

```
# 1. Proje kurulumu (model sorusu olmadan)
python3 tools/install.py --target /yol/proje --platform codex --skip-models --vault

# 2. Modeller (terminal gerekir); yalnızca bu proje için istiyorsanız --scope project
python3 tools/model_setup.py --platform codex
python3 tools/model_setup.py --show --root /yol/proje

# 3. Doğrulama (model listesini CLI'den okur, model çağırmaz)
python3 tools/model_registry.py check --root /yol/proje
python3 tools/doctor.py --models --root /yol/proje

# 4. MCP kaydı: önce kuru çalıştırma, sonra --apply
python3 tools/mcp_bridge.py register --platform all --root /yol/proje
python3 tools/mcp_bridge.py register --platform codex --root /yol/proje --apply
```

`doctor.py --root` ile verilen klasörde `.auto-orchestrator/install-manifest.json` varsa doctor proje kurulumunu kontrol eder (manifestteki her dosya proje içinde bulunmalı); yoksa ana (home) kurulumu kontrol eder. `--platform` verilirse ana kurulum kontrol edilir. Tek istisna `claude`: Claude Code yalnızca proje bazında kurulur, bu yüzden `doctor.py --platform claude --root <proje>` proje kurulumunu kontrol eder ve orada Claude yoksa hata verir.

`--platform` install.py'de tek değer alır: `codex`, `opencode`, `antigravity`, `cursor`, `claude` veya `all`. İki IDE için iki ayrı çağrı yapın. Claude Code yalnızca proje bazında kurulur. Kontrolü `doctor.py --root <proje>` ile yapın; bu komut manifestteki tüm dosyaları, Claude dahil, kontrol eder. `doctor.py --platform claude --root <proje>` de çalışır ve proje kurulumunda Claude olmadığında hata verir.

---

## 5. Modelleri sonradan değiştirmek

Model seçimi her zaman değiştirilebilir. Yeni bir model seçtiğinizde kilit dosyası eski kaydı işaretler; bir sonraki görevde yeni model otomatik kontrol edilir.

```
python3 tools/model_setup.py                       # etkileşimli; kapsam sorulur
python3 tools/model_setup.py --platform cursor     # yalnızca Cursor
python3 tools/model_setup.py --show --root /yol/proje
python3 tools/model_setup.py --set codex.subagent=<model>[:effort] --scope project --root /yol/proje
```

Dashboard'daki **Modeller** ekranından da aynı değişiklikler yapılabilir (bkz. aşağıdaki dashboard notu). Her platform için iki seçim vardır: Yönetici (`orchestrator`) ve İşçi (`subagent`).

Codex alt ajan modeli değişince `.codex/config.toml` yeniden üretilmelidir. Sihirbaz bunu model değişikliğinden sonra kendisi yapar; elle yaptıysanız `tools/install.py --target ... --platform codex --skip-models` komutunu tekrar çalıştırın.

---

## 6. Vault ve Obsidian bağlantısı

Vault proje içinde `.vault/` klasörüdür. Obsidian'da açmak için bu klasörü ya da merkezi bağlantıyı Obsidian'da "Open folder as vault" ile seçin.

Birden fazla projenin notlarını tek Obsidian klasöründe görmek için:

```
python3 tools/vault.py link-central ~/ObsidianVault --root /yol/proje
```

(Sihirbazdaki "merkezi Obsidian klasörü" sorusu aynı işi yapar.)

**Symlink mi, junction mı?**

- macOS ve Linux: symlink kullanılır.
- Windows: önce symlink denenir. Symlink için Geliştirici Modu ya da yönetici hakkı gerekir. Bunlar yoksa **dizin bağlantısı (junction)** kullanılır; junction yönetici hakkı gerektirmez ama yalnızca yerel klasörlerde çalışır (ağ paylaşımında çalışmaz). Hangi yöntemin kullanıldığı `tools/vault.py` çıktısında ve kayıt dosyasında (`vaults.json`) yazılıdır.

Vault içeriğiniz sizindir: `uninstall` vault'u silmez.

Tüm projelerin notlarını tek Obsidian klasöründe görmek için (isteğe bağlı), AI ajanınıza şunu yazın:

> Read <auto-orchestrator klasörü>/docs/AI_OBSIDIAN.md and set up Obsidian for this project.

Ajan Obsidian'ı yalnızca onayınızla kurar, kişisel Obsidian kasalarınıza dokunmaz ve sizden Obsidian'ı kapatmanızı ister; kendisi kapatmaz. Adımlar: [AI_OBSIDIAN.md](AI_OBSIDIAN.md).

---

## 7. Geçidi (A2A gateway) başlatmak

Geçit, yalnızca `127.0.0.1` üzerinde dinler ve her istek bir bearer token ister. Token dosyası `~/.auto-orchestrator/a2a/token` yolundadır (macOS/Linux'ta yalnızca sahibi okuyabilir). Token'ı ekranda göstermek için dosyayı açmanız gerekir; komut yalnızca yolu yazar.

```
python3 tools/a2a_gateway.py serve --root /yol/proje              # ön planda (Ctrl+C ile durdurun)
python3 tools/a2a_gateway.py status                                # çalışıyor mu, hangi ajanlar yayında
python3 tools/a2a_gateway.py stop
python3 tools/a2a_gateway.py token                                 # token dosyasının yolu
```

Windows'ta sihirbaz "şimdi başlat" derseniz geçidi ayrı bir süreç olarak arka planda açar; günlük dosyası `~/.auto-orchestrator/a2a/gateway.log` olur. Bilgisayar yeniden başlayınca geçit kendiliğinden açılmaz; sihirbazdaki komutla yeniden başlatın.

#### İzin modları ve onaylar (ACP)

ACP ajanı bir araç çağrısı için izin sorduğunda geçit cevabı, başlatırken verilen izin modundan seçer. Mod `serve --permissions read|edit|full` ile ayarlanır; varsayılan `edit`'tir. İstek (`metadata`) bu ayarı yükseltemez.

| Mod | Sormadan izinli | İnsana sorulur | Reddedilir |
|---|---|---|---|
| `read` | okuma, arama, getirme, düşünme | hiçbiri | geri kalan her şey (düzenleme, taşıma, silme, çalıştırma, bilinmeyen veya türü belirtilmemiş istekler) |
| `edit` (varsayılan) | okuma; düzenleme ve taşıma yalnızca bütün yollar proje dizininin içindeyse | çalıştırma; silme; proje dışındaki ya da kullanılabilir yolu olmayan düzenleme/taşıma; bilinmeyen veya türü belirtilmemiş istekler | başka bir şey yok |
| `full` | okuma; çalıştırma ve diğer türler; proje içinde düzenleme, taşıma, silme | proje dışındaki ya da yolsuz düzenleme, taşıma, silme | türü belirtilmemiş istek |

**Korumalı yerler hiçbir zaman onaya sunulmaz.** `.git`, `.vault/decisions`, `.vault/tasks` ve `.auto-orchestrator` her derinlikte korumalıdır (yol bileşenleri büyük/küçük harf duyarsız, sembolik bağlar çözülerek). Ajan bu yerleri okuyabilir; ama bunlardan birini adlandıran başka her istek her modda reddedilir ve insana sorulmaz. Ajanın bu yerlere dosya yazması da reddedilir.

**Onay ekranı:** geçit açıkken dashboard'u başlatın ve sağ üstteki kalkan düğmesine ("İzin istekleri") basın. Windows'ta `python3` yerine `py -3` yazın:

```bash
python3 tools/dashboard.py --root <proje> --open
```

Dashboard'u bu depodan çalıştırın. Global kurulumdaki kopya tek başına geçide ulaşamaz ve "ulaşılamıyor" gösterir.

**Modeller ekranı:** Dashboard'un Modeller ekranında her platform için Yönetici ve İşçi modelini ve efor düzeyini seçebilir, ayarı tüm projeler için ya da yalnızca bu proje için kaydedebilirsiniz. Kaydetme, `tools/model_setup.py` ile aynı `models.toml` dosyasını yazar. `--demo` modunda ekran düzenlenemez. Dashboard'un yazdığı tek şeyler izin kararları ve model seçimidir; görev başlatmaz, durdurmaz ya da ajanlara mesaj göndermez.

Onay akışı: sorulması gereken bir istek görevi "onay bekleniyor" durumuna (`TASK_STATE_INPUT_REQUIRED`) alır; durum metni örneğin `waiting for approval: execute (python3 -m unittest)` olur. Görev bu sırada çalışıyor sayılır ve iptal edilebilir. Onay, `GET /admin/approvals` ile listelenir; insan `POST /admin/approvals/<id>` ile `allow` ya da `deny` yanıtlar. Yalnızca `allow` işlemi çalıştırır; diğer her sonuç red sayılır. Bekleyen onay kalmayınca görev yeniden "çalışıyor" olur.

- Varsayılan onay süresi 300 saniyedir (`serve --approval-timeout SANIYE`). Süre dolan onay reddedilir ve görevin son durumu "approval timed out" bildirir. `0` yazılırsa onaylar kapalıdır; sorulacak her istek hemen reddedilir.
- Görev iptal edilirse, tamamlanırsa ya da geçit kapanırsa bekleyen onaylar reddedilir; ajan iş parçacığı takılı kalmaz.
- Her karar (allow, deny, timeout) vault günlüğüne ajan, tür, başlık ve sonuçla yazılır.
- Geçit onay isteklerini `POST` ile yanıtlanana kadar bellekte tutar; geçit yeniden başlarsa bekleyen onaylar reddedilir.
- Onay ekranı komutu (4000 karaktere kadar), yolları, nedeni ve farkı (her metin 20000 karakterle sınırlı, en fazla 20 fark) gösterir.

Bunun sınırlarını açıkça bilin:

- Bu bir sandbox değildir; izin isteklerine verilen cevabı denetler ve insan onayı ekler. İzin sormayan ajanlar bundan etkilenmez; Codex ise kendi sandbox'ı ile ayrıca sınırlanır (aşağıdaki Codex maddelerine bakın). OpenCode'un varsayılan yalıtılmış ayarı `edit`, `bash` ve `external_directory` için "ask" yazar, böylece düzenlemeler ve komutlar bu geçitten geçer. Yalıtma kapalıysa kullanıcının kendi OpenCode ayarı geçerli olur.
- ACP `fs/write_text_file` ile proje dışına yazma onaydan sonra da reddedilir.
- Codex, `npx` kuruluysa varsayılan `auto` taşıma ile ACP üzerinden çalışır. `npx -y`, `@agentclientprotocol/codex-acp` adaptörünü ilk kullanımda npm'den indirir. Adaptör `edit` için `workspace-write`, `read` için `read-only` modunda başlar ve session/new sonrası bu modu bildirmelidir; bildirmezse görev prompt gönderilmeden başarısız olur. `edit` modunda Codex proje klasörüne ve özel bir geçici klasöre serbestçe yazar; proje dışındaki yazmalar ve ağ erişimi onay ekranına düşer. `read` modunda Codex salt okunurdur. `full` modunda Codex'in kendi ayarları geçerlidir. `npx` yoksa CLI üzerinden aynı okuma ve yazma sınırları uygulanır, ama soru sorulmaz; engellenen bir işlem Codex için doğrudan başarısız olur. Diğer CLI'lerde mod uygulanmaz; varsayılan dışında bir mod verilirse uyarı eklenir.
- `workspace-write` modunda Codex `.git` dizinine yazamaz, yani commit yapamaz. Ancak proje içindeki dosyalar, örneğin `.vault/` notları, bu sınırdan korunmaz. Bu sınır Windows'ta henüz denenmedi. Eski bir Codex sürümünde `workspace-write` modunun Windows'ta proje içine de yazamadığı bildirilmişti ([openai/codex#34958](https://github.com/openai/codex/issues/34958), kapalı). Kendi makinenizde [WINDOWS.md](WINDOWS.md) Bölüm 5 ile deneyin.
- Adaptör bir izin reddinden sonra, kimse iptal etmediği hâlde turu `cancelled` ile bitirirse görev iptal sayılmaz; `agent was denied permission for: ...` hatasıyla başarısız olur.
- Claude, `npx` kuruluysa ACP üzerinden çalışır. Adaptör `auto` modunda başlar ve bu modda Claude kendi araç çağrılarını onaylar, izin geçidine hiç sormaz. Model ve efor ayarlandıktan sonra görev oturumu manuel (`default`) moda alır ve adaptörün bunu bildirdiğini denetler; geçiş başarısız olur veya bildirilmezse prompt gönderilmeden görev başarısız olur. Manuel modda bile Claude Code salt okunur komutları sormadan çalıştırır ve kullanıcının ya da projenin Claude ayarlarındaki `permissions.allow` kurallarına uyar. Bu bir izin geçididir, sandbox değildir. Claude CLI taşıması (`claude -p`) düzenleme ve komutları reddeder, çünkü cevap verecek kimse yoktur; kodlama görevleri için pek kullanışlı değildir.
- Reddedilen izinler sonuçta `permission_denials` olarak listelenir. Ajan hiç metin üretmediyse görev "başarısız" olur ve hata mesajı reddedilen izni söyler; metin ürettiyse görev tamamlanır ve uyarı durum mesajında görünür.
- Geçit belirteci (token) aynı işletim sistemi kullanıcısıyla çalışan herhangi bir süreç tarafından okunabilir; bu süreç yönetim uçlarını da çağırabilir. Belirteç yalnızca başka kullanıcıları ve uzak makineleri engeller.
- MCP'de onaylayan bir araç yoktur; ajan kendi isteğini onaylayamaz. `delegate` ile `wait=true` kullanılırsa bekleme, görev bitene ya da `wait_seconds` dolana kadar sürer; onay bekleyen görev bu durumda "insan dashboard'dan onaylamalı" notuyla bildirilir.

Geçit yalnızca **doğrulanmış** model rollerini yayınlar. CLI kurulu değilse ya da oturum açılmamışsa ilgili ajan `status` çıktısında `unverified` ya da `invalid` görünür ve yayınlanmaz.

---

## 8. MCP köprüsünü kaydetmek

MCP köprüsü, IDE'lerin ajanlarının "auto-orchestrator" adlı sunucuya bağlanmasını sağlar. Sunucu şu araçları sunar: `list_agents`, `delegate`, `task_status`, `cancel_task`, `vault_search`, `vault_note`, `inbox_add`, `models_status`, `code_grep`, `code_graph`. `code_grep` grep benzeri metin araması yapar ve graf gerektirmez. `code_graph` (`find`, `callers`, `callees`, `impact`, `advise`) graf onayı ister; onay alınmadan graf kurmaz, onaydan sonra her sorgudan önce grafı kendisi yeniler.

```
python3 tools/mcp_bridge.py register --platform all --root /yol/proje          # yalnızca gösterir
python3 tools/mcp_bridge.py register --platform codex --root /yol/proje --apply
python3 tools/mcp_bridge.py unregister --platform cursor --root /yol/proje --apply
```

`--apply` olmadan hiçbir yapılandırma değişmez. Kayıt edilen IDE'ler: Codex (`codex mcp add`), OpenCode (`opencode mcp add`), Antigravity (`agy mcp add`), Cursor (`.cursor/mcp.json`), Claude Code (`claude mcp add`, ya da CLI yoksa `.mcp.json`). OpenCode için kaldırma otomatik değildir; "mcp remove" alt komutu yok, yapılandırmadan elle silinir.

---

## 9. Windows'a özel notlar ve bilinen sınırlar

- **Python:** `python` komutu Microsoft Store'un boş bir takma adı olabilir. `py -3.11` kullanın; sihirbaz ve `setup.ps1` bunu otomatik dener.
- **Konsol kodlaması:** `setup.cmd` konsolu UTF-8'e (`chcp 65001`) alır, sihirbaz çıktıyı UTF-8 yazar. Yine de Türkçe karakterler bozuk görünürse Windows Terminal kullanın.
- **Vault bağlantısı:** symlink yerine junction kullanılabilir; yalnızca yerel klasörlerde çalışır (bkz. Bölüm 6).
- **`.cmd` ve `.bat` sarmalayıcılar:** Cursor/OpenCode gibi CLI'ler Windows'ta `.cmd` olarak kurulabilir. İptal edildiğinde bu sarmalayıcının alt süreçleri her zaman öldürülmeyebilir. İşlem arka planda takılı kalırsa Görev Yöneticisi'nden elle sonlandırın.
- **OpenCode global config:** dokümanlarda yalnızca `~/.config/opencode` yazar. Windows'ta `%APPDATA%\opencode` yolu **doğrulanmadı**. Global kurulum sonucu bu klasöre yazılmadıysa `opencode` ile yapılandırma yolunu kontrol edin.
- **Cursor:** `agent login` olmadan model listesi alınamaz.
- **Antigravity (`agy`) Windows kurulumu:** sihirbazdaki PowerShell komutu Google'ın resmî sayfasında yazılı olan komuttur; yine de kurmadan önce sayfadan doğrulayın.
- **Claude Code hook'ları:** `--platform claude` kurulumu `.claude/settings.local.json` dosyasına dört gözlem hook'u ekler: `SessionStart`, `SubagentStart`, `SubagentStop`, `SessionEnd`. Hook'lar yalnızca kimlik (opak), zaman ve platform kaydeder; istem, mesaj ya da ajan türü kaydetmez. Diğer ayarlarınız korunur, kaldırma yalnızca bizim hook'larımızı siler. Windows'ta 2026-12-22 tarihli tek bir canlı oturumda alt ajan başlangıcı, bitişi ve oturum sonu kaydedildi. Bitişi görülen bir alt ajan, oturum bitene kadar Office ekranında "bilinmiyor" görünür; bitiş başarı kanıtı değildir.
- **Claude CLI:** isteğe bağlıdır. Kurulu değilse `claude` takma adları listelenir ve kaydedilebilir, ancak CLI kurulana kadar "unverified" kalır ve kullanılmaz. CLI kuruluyken takma adlar doğrulanır; oturum açıklığı kontrol edilmez.
- **Geçit:** Windows'ta arka plan başlatma kodu yazıldı ama tam olarak test edilmedi. Bölüm 10'daki listeyle doğrulayın.

### Troubleshooting

- **OpenCode MCP'de "npx not found":** OpenCode, sizin terminalinizdeki PATH'i görmeyebilir. Node'u nvm ile kurduysanız Node klasörünü sistem PATH'ine ekleyin ya da OpenCode'u Node'un PATH'te olduğu bir terminalden açın. Sonra OpenCode'u yeniden başlatın.
- **OpenCode ACP `session/new` takılıyor:** varsayılan olarak yalıtılmış (izole) config kullanılır. Yine de takılırsa `python3 tools/a2a_gateway.py stop` ile geçidi durdurup tekrar deneyin.
- **`agy` terminal dışında takılıyor (non-TTY):** `agy models` bir terminal bekleyebilir. Sihirbaz model listesi sorgusunu 10 saniyede zaman aşımına uğratır ve bu CLI "hata" olarak işaretlenir. Sorun devam ederse `agy` komutunu bir terminalde çalıştırıp oturumunu kontrol edin.
- **"Python 3.11 bulunamadı":** `py -3.11 --version` ya da `python3 --version` çıktısını kontrol edin; 3.11'den eski sürümler reddedilir.
- **Sihirbaz yarım kaldı:** aynı komutu tekrar çalıştırın. Biten adımlar atlanır.

Daha fazla ayrıntı için: [A2A_AND_MCP.md](A2A_AND_MCP.md), [MEMORY_AND_MODELS.md](MEMORY_AND_MODELS.md), [TROUBLESHOOTING.md](TROUBLESHOOTING.md).

### Doğrulanmamış noktalar (dürüst liste)

Bunları kurulumdan önce kendiniz kontrol edin:

- Codex'in Windows için `install.ps1` komutu: sihirbaz bunu yazar, ama resmî sayfa ile üçüncü taraf rehberler arasında tutarsızlık gördük.
- OpenCode'un Windows yapılandırma yolu (`%APPDATA%\opencode`).
- Cursor'un macOS/Linux `curl ... | bash` kurulum adresi.
- Antigravity'nin Windows kurulumu (sayfasında doğrulayın).
- Windows'ta geçidin arka planda başlatılması ve kapatılması.
- Chocolatey'deki OpenCode paketi topluluk paketidir; resmî değildir.

---

## 10. Windows test listesi

Adım adım komutlar, beklenen sonuçlar ve Codex sınırı testi: [WINDOWS.md](WINDOWS.md).

Windows makinede kurulumu denerken bu kutuları işaretleyin:

- [ ] `py -3.11 --version` 3.11 veya üstünü gösteriyor.
- [ ] `setup.cmd --dry-run --yes` plan yazdırıyor ve hiçbir dosya yazmıyor.
- [ ] `setup.cmd` (çift tıklama) sihirbazı açıyor; boşluklu bir klasör yolunu (`C:\Users\Ad Soyad\...`) kabul ediyor.
- [ ] Eksik bir CLI için sihirbaz doğru Windows komutunu yazıyor.
- [ ] Ortam tablosunda CLI'lerin sürümü ve oturum durumu doğru görünüyor.
- [ ] Kurulum (`install.py`) hedef projeye dosya yazıyor; ikinci çalıştırmada "unchanged" görünüyor.
- [ ] Model seçimi çalışıyor; `model_setup.py --show` tabloyu gösteriyor.
- [ ] Vault oluşuyor; merkezi klasöre bağlama symlink ya da junction ile yapılıyor ve `vaults.json` kaydediliyor.
- [ ] MCP kuru çalıştırması doğru komutları gösteriyor; `--apply` yalnızca onayınızla çalışıyor.
- [ ] Geçit "şimdi başlat" ile açılıyor; `a2a_gateway.py status` çalışıyor; `stop` ile kapanıyor.
- [ ] Sihirbazı yarıda kesip tekrar çalıştırmak biten adımları atlıyor.
- [ ] Hata mesajları ve Türkçe karakterler konsolda okunabiliyor.
- [ ] Sonuçları (sürüm, hata metni, hangi adımda durduğu) proje sahibine bildirdiniz.
